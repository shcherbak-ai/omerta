"""``omerta check``: the index content of the staged changes, of PATHs, or of every entry."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

from conftest import Repo, link_folder
from omerta.check import select
from omerta.git import Entry, Git
from omerta.search import LITERAL_LIMIT

_KEY = "sk-test-0123456789abcdef"
_URL = "https://res.example.com/"
_PEM = "-----BEGIN KEY-----\nMIIEvQIBADANBg\n-----END KEY-----"
# Bytes whose base64 has `+` and `/` in the standard alphabet, `-` and `_` in the URL-safe one.
_TOKEN = ">>>???>>>???>>>???"
# A space, which a query writes `+`; a quote, which JSON escapes; and a letter beyond ASCII.
_PASSPHRASE = 'pa"ss wörd/1234'


@pytest.fixture
def project(repo: Repo) -> Repo:
    """A repository with an ignored .env: a key, a URL, a multi-line value, a token, a phrase."""
    repo.write(".gitignore", ".env\n.env.local\n")
    repo.write(
        ".env",
        f'API_KEY={_KEY}\nBASE_URL={_URL}\nPEM="{_PEM}"\nTOKEN="{_TOKEN}"\nDEBUG=true\n'
        f"PASSPHRASE='{_PASSPHRASE}'\n",
    )
    repo.add(".gitignore")
    return repo


def test_a_staged_value_is_found_at_its_line_and_never_shown(project: Repo, omerta):
    project.write("app.py", f"import os\n\nKEY = '{_KEY}'\n")
    project.add("app.py")
    result = omerta("check", cwd=project.path)
    assert result.code == 1
    assert result.lines == ["app.py:3: API_KEY (from .env)"]
    assert result.err == ""
    result.assert_silent_about(_KEY, _URL, _PEM)


def test_nothing_staged_with_a_value_passes(project: Repo, omerta):
    project.write("app.py", "print('hello')\n")
    project.add("app.py")
    result = omerta("check", cwd=project.path)
    assert (result.code, result.out, result.err) == (0, "", "")


def test_the_index_content_is_searched_not_the_working_tree(project: Repo, omerta):
    project.write("staged.py", f"KEY = '{_KEY}'\n")
    project.add("staged.py")
    project.write("staged.py", "KEY = os.environ['API_KEY']\n")
    project.write("unstaged.py", f"KEY = '{_KEY}'\n")
    result = omerta("check", cwd=project.path)
    assert result.lines == ["staged.py:1: API_KEY (from .env)"]


def test_only_the_staged_changes_are_searched_after_the_first_commit(project: Repo, omerta):
    project.write("old.py", f"KEY = '{_KEY}'\n")
    project.add("old.py")
    project.commit("old")
    project.write("new.py", "x = 1\n")
    project.add("new.py")
    assert omerta("check", cwd=project.path).code == 0
    assert omerta("check", "--all", cwd=project.path).lines == ["old.py:1: API_KEY (from .env)"]
    assert omerta("check", "old.py", cwd=project.path).lines == ["old.py:1: API_KEY (from .env)"]


def test_a_staged_deletion_is_not_searched(project: Repo, omerta):
    project.write("old.py", f"KEY = '{_KEY}'\n")
    project.add("old.py")
    project.commit("old")
    project.git("rm", "-q", "--cached", "old.py")
    assert omerta("check", cwd=project.path).code == 0


def test_paths_are_relative_to_the_folder_and_select_index_entries(project: Repo, omerta):
    for name in ("src/a.py", "src/b/c.py", "docs/d.md"):
        project.write(name, f"{_KEY}\n")
        project.add(name)
    project.write("src/untracked.py", f"{_KEY}\n")
    project.commit("files")
    result = omerta("check", "b", "untracked.py", "missing.py", cwd=project.path / "src")
    assert result.lines == ["src/b/c.py:1: API_KEY (from .env)"]
    result = omerta("check", ".", cwd=project.path / "src")
    assert result.lines == [
        "src/a.py:1: API_KEY (from .env)",
        "src/b/c.py:1: API_KEY (from .env)",
    ]
    # Literal pathspecs: a star is a character of a name.
    assert omerta("check", "src/*.py", cwd=project.path).code == 0
    assert omerta("-C", "src", "check", "a.py", cwd=project.path).lines == [
        "src/a.py:1: API_KEY (from .env)"
    ]


def test_a_folder_selects_what_is_under_it_not_what_starts_with_its_name(repo: Repo):
    names = [b"lib", b"lib.py", b"lib2/a.py", b"libs/lib/a.py", b"src/lib/a/b.py", b"src/lib.py"]
    index = [Entry("100644", "1" * 40, 0, name) for name in names]
    git = Git("git", str(repo.path / "src"), {})
    git.top = str(repo.path)

    def selected(*paths: str) -> list[bytes]:
        return [entry.path for entry in select(git, index, list(paths), False)]

    assert selected("lib") == [b"src/lib/a/b.py"]
    assert selected("lib/a/", "../lib") == [b"lib", b"src/lib/a/b.py"]
    assert selected("lib.py", "missing", "../lib2") == [b"lib2/a.py", b"src/lib.py"]
    assert selected("lib/a/b.py/c") == []
    assert selected("..", "lib.py") == names


def test_an_entry_is_looked_up_among_the_paths_not_compared_with_each(repo: Repo):
    compared = []

    class Compared(bytes):
        """An index path that notes what it is compared with."""

        __hash__ = bytes.__hash__

        def __eq__(self, other: object) -> bool:
            compared.append(other)
            return super().__eq__(other)

        def startswith(self, *args) -> bool:
            compared.append(args)
            return super().startswith(*args)

    index = [Entry("100644", "1" * 40, 0, Compared(b"src/%d.py" % number)) for number in range(100)]
    git = Git("git", str(repo.path), {})
    paths = [f"src/{number}.py" for number in range(50, 150)]
    assert select(git, index, paths, False) == index[50:]
    assert len(compared) <= 200


def test_a_path_outside_the_repository_is_an_error(project: Repo, omerta):
    result = omerta("check", "../elsewhere.py", cwd=project.path)
    assert result.code == 2
    assert result.err == "omerta: ../elsewhere.py is outside the repository\n"


def test_gitlinks_are_skipped_and_links_searched_as_their_target_text(project: Repo, omerta):
    commit = project.commit("for the gitlink")
    target = project.blob(f"../secrets/{_KEY}")
    project.index_info(("160000", commit, 0, b"vendor/lib"), ("120000", target, 0, b"link"))
    result = omerta("check", "--all", cwd=project.path)
    assert result.lines == ["link:1: API_KEY (from .env)"]


def test_an_unmerged_entry_is_reported_once_at_the_lowest_stage_holding_the_value(
    project: Repo, omerta
):
    base = project.blob("x = 1\n")
    ours = project.blob(f"x = 1\ny = 2\nKEY = '{_KEY}'\n")
    theirs = project.blob(f"KEY = '{_KEY}'\n")
    project.index_info(
        ("100644", base, 1, b"conflict.py"),
        ("100644", ours, 2, b"conflict.py"),
        ("100644", theirs, 3, b"conflict.py"),
    )
    result = omerta("check", cwd=project.path)
    assert result.lines == ["conflict.py:3: API_KEY (from .env)"]


def test_a_tracked_env_file_is_a_leak_even_without_any_source(repo: Repo, omerta):
    repo.write(".env.production", "PUBLIC_URL=https://example.com\n")
    repo.write(".env.example", "API_KEY=\n")
    repo.write("config/.env", "X=1\n")
    repo.add(".env.production", ".env.example", "config/.env")
    result = omerta("check", cwd=repo.path)
    assert result.code == 1
    assert result.lines == [".env.production: tracked env file"]
    assert omerta("check", "--env-file", "config/.env", cwd=repo.path).lines == [
        "config/.env: tracked env file"
    ]


def test_a_tracked_env_file_is_no_source_of_values(repo: Repo, omerta):
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("app.py", f"{_KEY}\n")
    repo.add(".env", "app.py")
    assert omerta("check", "--json", cwd=repo.path).lines == [
        '{"path": ".env", "tracked_env_file": true}'
    ]


def _crlf(text: str) -> str:
    return text.replace("\n", "\r\n")


@pytest.mark.parametrize(
    ("content", "variable", "form"),
    [
        (f"a\nb\nKEY={_KEY}\n", "API_KEY", "plain"),
        ("a\nb\nhttps://res.example.com?api-version=1\n", "BASE_URL", "plain"),
        (f"a\nb\n{_crlf(_PEM)}\n", "PEM", "plain"),
        ("a\nb\nurl=https%3A%2F%2Fres.example.com%2F\n", "BASE_URL", "url"),
        ("a\nb\nq=https%3a%2f%2fres.example.com\n", "BASE_URL", "url"),
        (f"a\nb\nq={urllib.parse.quote_plus(_PASSPHRASE, safe='')}\n", "PASSPHRASE", "url"),
        ('a\nb\n{"url": "https:\\/\\/res.example.com\\/"}\n', "BASE_URL", "json"),
        (f"a\nb\n{json.dumps({'pem': _PEM})}\n", "PEM", "json"),
        (f"a\nb\n{json.dumps({'p': _PASSPHRASE}, ensure_ascii=False)}\n", "PASSPHRASE", "json"),
        (
            f"a\nb\nAuthorization: Basic {base64.b64encode(f'user:{_KEY}'.encode()).decode()}\n",
            "API_KEY",
            "base64",
        ),
        (
            f"a\nb\ntoken={base64.urlsafe_b64encode(f'?{_TOKEN}>>'.encode()).decode()}\n",
            "TOKEN",
            "base64",
        ),
        (f"a\nb\n{base64.b64encode(f'xy{_KEY}'.encode()).decode()}\n", "API_KEY", "base64"),
        (f"a\nb\n{base64.b64encode(f'x{_KEY}'.encode()).decode()}\n", "API_KEY", "base64"),
        (f"a\nb\n{base64.b64encode(f'xyz{_KEY}'.encode()).decode()}\n", "API_KEY", "base64"),
    ],
    ids=[
        "plain",
        "url without its slash",
        "multi-line with crlf",
        "url escaped",
        "url escaped lowercase",
        "url with a space as +",
        "json with escaped slashes",
        "json with escaped newlines",
        "json with non-ascii as it is",
        "base64",
        "base64 url-safe",
        "base64 after two bytes",
        "base64 after one byte",
        "base64 after three bytes",
    ],
)
def test_each_form_is_found_at_its_line_with_its_kind(
    project: Repo, omerta, content: str, variable: str, form: str
):
    project.write("found.txt", content)
    project.add("found.txt")
    result = omerta("check", "--json", cwd=project.path)
    assert [json.loads(line) for line in result.lines] == [
        {"path": "found.txt", "line": 3, "variable": variable, "env_file": ".env", "form": form}
    ]
    result.assert_silent_about(
        _KEY, _URL, _PEM, _TOKEN, _PASSPHRASE, urllib.parse.quote(_URL, safe="")
    )


def test_a_url_safe_base64_form_is_found_where_no_standard_one_is(project: Repo, omerta):
    encoded = base64.urlsafe_b64encode(f"?{_TOKEN}>>".encode()).decode()
    assert "+" not in encoded and "/" not in encoded and ("-" in encoded or "_" in encoded)
    project.write("token.txt", encoded)
    project.add("token.txt")
    assert omerta("check", cwd=project.path).lines == ["token.txt:1: TOKEN (from .env)"]
    assert omerta("check", "--no-encoded", cwd=project.path).code == 0


def test_no_encoded_searches_the_plain_forms_only(project: Repo, omerta):
    project.write("b64.txt", base64.b64encode(f"user:{_KEY}".encode()).decode())
    project.add("b64.txt")
    assert omerta("check", cwd=project.path).code == 1
    assert omerta("check", "--no-encoded", cwd=project.path).code == 0


def test_a_value_is_found_in_a_form_longer_than_hyperscan_takes(repo: Repo, omerta):
    # Some 13,000 characters of JSON: fewer than the 16,000 bytes of a literal
    # as written, more once percent-encoded.
    keys = [{"id": number, "secret": f"sk-{number:04}-made-up"} for number in range(320)]
    value = json.dumps({"keys": keys})
    encoded = urllib.parse.quote(value, safe="")
    assert len(value) < LITERAL_LIMIT < len(encoded)
    repo.write(".env", f"SERVICE_ACCOUNT='{value}'\n")
    repo.write("plain.json", f"a\nb\n{value}\n")
    repo.write("encoded.txt", f"a\nb\nq={encoded}\n")
    # The start of the form, which is all that Hyperscan has of it, is not the form.
    repo.write("cut.txt", f"a\nb\nq={encoded[: LITERAL_LIMIT + 1000]}\n")
    repo.add("plain.json", "encoded.txt", "cut.txt")
    result = omerta("check", "--json", cwd=repo.path)
    found = {"variable": "SERVICE_ACCOUNT", "env_file": ".env"}
    assert [json.loads(line) for line in result.lines] == [
        {"path": "encoded.txt", "line": 3, **found, "form": "url"},
        {"path": "plain.json", "line": 3, **found, "form": "plain"},
    ]
    assert (result.code, result.err) == (1, "")
    result.assert_silent_about(value, encoded)


def test_a_swap_file_beside_an_env_file_is_no_source_and_in_git_a_leak(project: Repo, omerta):
    # Vim keeps it while .env is open: binary, it would not decode.
    project.write(".env.swp", b"b0VIM 9.1\x00\x00\x10\x00\xff\xfe" + f"API_KEY={_KEY}".encode())
    project.write("app.py", f"{_KEY}\n")
    project.add("app.py")
    result = omerta("check", cwd=project.path)
    assert (result.lines, result.err) == (["app.py:1: API_KEY (from .env)"], "")
    project.add(".env.swp")
    assert omerta("check", cwd=project.path).lines == [
        ".env.swp: tracked env file",
        ".env.swp:1: API_KEY (from .env)",
        "app.py:1: API_KEY (from .env)",
    ]


def test_binary_content_is_searched(project: Repo, omerta):
    project.write("data.bin", b"\x00\xff\n\x00" + _KEY.encode() + b"\x00")
    project.add("data.bin")
    assert omerta("check", cwd=project.path).lines == ["data.bin:2: API_KEY (from .env)"]


def test_options_choose_the_env_files_the_values_and_the_output(project: Repo, omerta):
    project.write(".env.local", "SHORT=abc12\nAPI_KEY=sk-local-0123456789\n")
    project.write("app.py", f"{_KEY}\nsk-local-0123456789\nabc12\nhttps://res.example.com\n")
    project.add("app.py")
    assert omerta("check", cwd=project.path).lines == [
        "app.py:1: API_KEY (from .env)",
        "app.py:2: API_KEY (from .env.local)",
        "app.py:4: BASE_URL (from .env)",
    ]
    assert omerta("check", "--min-chars", "5", "--ignore", "BASE_URL", cwd=project.path).lines == [
        "app.py:1: API_KEY (from .env)",
        "app.py:2: API_KEY (from .env.local)",
        "app.py:3: SHORT (from .env.local)",
    ]
    assert omerta("check", "--env-file", ".env.local", cwd=project.path).lines == [
        "app.py:2: API_KEY (from .env.local)"
    ]
    quiet = omerta("check", "-q", cwd=project.path)
    assert (quiet.code, quiet.out) == (1, "")


def test_the_configuration_file_sets_what_options_do(project: Repo, omerta):
    project.write("app.py", f"{_KEY}\nhttps://res.example.com\n")
    project.add("app.py")
    project.write(".omerta.toml", 'ignore = ["API_KEY"]\n')
    assert omerta("check", cwd=project.path).lines == ["app.py:2: BASE_URL (from .env)"]
    project.write(".omerta.toml", "min-chars = 0\n")
    result = omerta("check", cwd=project.path)
    assert result.code == 2
    assert result.err == "omerta: .omerta.toml: min-chars must be an integer of at least 1\n"


def test_the_index_of_git_index_file_is_searched(
    project: Repo, omerta, monkeypatch: pytest.MonkeyPatch
):
    project.write("app.py", f"{_KEY}\n")
    alternate = project.path / ".git" / "alternate-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(alternate)}
    subprocess.run(["git", "add", "app.py"], cwd=project.path, env=env, check=True)
    (project.path / "sub").mkdir()
    assert omerta("check", cwd=project.path).code == 0
    # git reads a relative one from the root, wherever it is run.
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/alternate-index")
    for folder in (project.path, project.path / "sub"):
        assert omerta("check", cwd=folder).lines == ["app.py:1: API_KEY (from .env)"]
        assert omerta("check", "--all", cwd=folder).lines == ["app.py:1: API_KEY (from .env)"]
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/missing-index")
    result = omerta("check", cwd=project.path / "sub")
    assert result.code == 2
    assert "GIT_INDEX_FILE names .git/missing-index" in result.err


# What a hook runs: `omerta check` at the root, for a subfolder and in it, each
# with its exit code after what it printed.
_HOOK = """
import os
from omerta.cli import main

for folder, args in ((".", ["check"]), (".", ["-C", "frontend", "check"]), ("frontend", ["check"])):
    os.chdir(folder)
    print(main(args), flush=True)
"""


def _hook(repo: Repo, seen: Path, run: str = _HOOK) -> None:
    """A pre-commit hook that writes what omerta finds to ``seen``, and refuses the commit."""
    script = seen.with_suffix(".py")
    script.write_text(run, encoding="utf-8")
    hook = repo.path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    python, run, output = (Path(path).as_posix() for path in (sys.executable, script, seen))
    hook.write_bytes(f"#!/bin/sh\n'{python}' '{run}' > '{output}' 2>&1\nexit 1\n".encode())
    hook.chmod(0o755)


def _commit_refused(repo: Repo, folder: Path, *args: str) -> None:
    """Run ``git commit``, which the hook refuses."""
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("commit", "-q", "-m", "change", *args, cwd=folder)


@pytest.mark.parametrize("linked", [False, True], ids=["main worktree", "linked worktree"])
def test_a_hook_finds_the_env_files_of_the_root_wherever_it_runs(
    project: Repo, tmp_path: Path, linked: bool
):
    project.write("frontend/a.js", "x\n")
    project.add("frontend/a.js")
    project.commit("start")
    folder = project.path
    if linked:
        # There `git commit` gives its hooks GIT_DIR, and git takes the folder
        # it runs in for the root.
        folder = tmp_path / "linked"
        project.git("worktree", "add", "-q", str(folder), "-b", "linked")
        (folder / ".env").write_bytes((project.path / ".env").read_bytes())
    seen = tmp_path / "seen.txt"
    _hook(project, seen)
    (folder / "frontend" / "a.js").write_text(f"{_KEY}\n", encoding="utf-8")
    found = "frontend/a.js:1: API_KEY (from .env)\n1\n" * 3
    # Each writes an index of its own, which GIT_INDEX_FILE names, but the last.
    _commit_refused(project, folder, "-a")
    assert seen.read_text(encoding="utf-8") == found
    _commit_refused(project, folder / "frontend", "a.js")
    assert seen.read_text(encoding="utf-8") == found
    project.git("add", "frontend/a.js", cwd=folder)
    _commit_refused(project, folder / "frontend")
    assert seen.read_text(encoding="utf-8") == found


@pytest.mark.parametrize(
    ("linked", "problem"),
    [
        (False, "GIT_INDEX_FILE names the index of another repository than the one this"),
        (True, "GIT_DIR names another repository than the one this folder is in"),
    ],
    ids=["main worktree", "linked worktree"],
)
def test_a_hook_cannot_check_a_repository_inside_the_one_that_commits(
    project: Repo, tmp_path: Path, linked: bool, problem: str
):
    # As `omerta -C <submodule> check` in a hook of the repository that holds
    # it: git's variables there are those of the commit. In a linked worktree,
    # omerta would search the commit's index for the values of the submodule's
    # env files.
    project.commit("start")
    folder = project.path
    if linked:
        folder = tmp_path / "linked"
        project.git("worktree", "add", "-q", str(folder), "-b", "linked")
    inner = Repo(folder / "vendor")
    inner.write(".env", f"API_KEY={_KEY}\n")
    inner.write("app.py", f"{_KEY}\n")
    inner.add("app.py")
    (folder / "a.js").write_text(f"{_KEY}\n", encoding="utf-8")
    project.git("add", "a.js", cwd=folder)
    seen = tmp_path / "seen.txt"
    run = (
        "from omerta.cli import main\n\n"
        'print(main(["-C", "vendor", "check", "--all"]), flush=True)\n'
    )
    _hook(project, seen, run)
    # With `-a`, git names the index by its whole path; a plain commit's
    # `.git/index` is the inner repository's own, read from its root.
    _commit_refused(project, folder, "-a")
    output = seen.read_text(encoding="utf-8")
    assert output.startswith(f"omerta: {problem}")
    assert output.endswith("\n2\n")
    assert _KEY not in output


@pytest.mark.parametrize("args", [["check"], ["check", "--all"], ["history"], ["docker"]])
def test_inside_the_git_directory_every_command_is_an_error(project: Repo, omerta, args):
    project.write("app.py", f"{_KEY}\n")
    project.write("Dockerfile", "FROM scratch\n")
    project.add("app.py")
    project.commit("app")
    # Without a working tree, git has no root to give, and every check would pass.
    result = omerta("-C", ".git/refs", *args, cwd=project.path)
    assert (result.code, result.out) == (2, "")
    assert result.err == (
        "omerta: this folder is inside the repository's git directory, not in its working tree, "
        "where the env files are\n"
    )


def test_a_bare_repository_has_a_history_and_no_index(project: Repo, omerta, tmp_path: Path):
    project.write(".env.prod", "X=1\n")
    project.add(".env.prod")
    commit = project.commit("env")
    project.git("clone", "-q", "--bare", str(project.path), str(tmp_path / "bare"))
    assert omerta("history", cwd=tmp_path / "bare").lines == [
        f"{commit} .env.prod: tracked env file"
    ]
    assert omerta("check", "--all", cwd=tmp_path / "bare").code == 0
    # Its folder for a linked worktree has that worktree's index, and no env file.
    project.git(
        "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "linked", cwd=tmp_path / "bare"
    )
    (tmp_path / "linked" / "app.py").write_text(f"{_KEY}\n", encoding="utf-8")
    project.git("add", "app.py", cwd=tmp_path / "linked")
    result = omerta("check", "--all", cwd=tmp_path / "bare" / "worktrees" / "linked")
    assert (result.code, result.out) == (2, "")
    assert "inside the repository's git directory" in result.err


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_an_intent_to_add_an_env_file_leaves_it_a_source(
    tmp_path: Path, omerta, monkeypatch: pytest.MonkeyPatch, object_format: str
):
    monkeypatch.setenv("GIT_DEFAULT_HASH", object_format)
    repo = Repo(tmp_path / "repo")
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("app.py", f"{_KEY}\n")
    repo.write(".env.empty", "")
    repo.write("draft.py", f"{_KEY}\n")
    repo.write(f"{_KEY}.txt", "x\n")
    repo.add("app.py", ".env.empty")
    # An empty file that is staged has the content that the index gives the others.
    found = [".env.empty: tracked env file", "app.py:1: API_KEY (from .env)"]
    assert omerta("check", cwd=repo.path).lines == found
    repo.git("add", "-N", ".")
    for args in ([], ["--all"], [".env", ".env.empty", "app.py", "draft.py"]):
        assert omerta("check", *args, cwd=repo.path).lines == found
    commit = repo.commit("app")
    for args in ([], [".env", "draft.py"]):
        assert omerta("check", *args, cwd=repo.path).code == 0
    assert omerta("check", "--all", cwd=repo.path).lines == found
    assert omerta("history", cwd=repo.path).lines == [
        f"{commit} {line}"
        for line in (".env.empty: tracked env file", "app.py: API_KEY (from .env)")
    ]


def test_an_intent_to_add_is_known_whatever_became_of_the_file(repo: Repo, omerta):
    for name in (".env.a", ".env.b", ".env.c"):
        repo.write(name, "" if name == ".env.b" else "X=1\n")
    repo.add(".env.a", ".env.b")
    repo.commit("env files")
    # Over a file that the last commit has, with content and without, and a deleted one.
    repo.git("rm", "-q", "--cached", ".env.a", ".env.b")
    repo.git("add", "-N", ".")
    (repo.path / ".env.c").unlink()
    assert repo.git("ls-files").split() == [".env.a", ".env.b", ".env.c"]
    assert omerta("check", "--all", cwd=repo.path).code == 0


def test_an_env_file_that_commit_all_writes_after_an_intent_to_add_is_a_leak(
    project: Repo, tmp_path: Path
):
    (project.path / "frontend").mkdir()
    project.write(".gitignore", "")
    project.git("add", "-N", ".env")
    seen = tmp_path / "seen.txt"
    _hook(project, seen)
    # The index of `git commit` leaves the entry out, that of `git commit -a` has the file.
    _commit_refused(project, project.path)
    assert seen.read_text(encoding="utf-8") == "0\n" * 3
    _commit_refused(project, project.path, "-a")
    assert seen.read_text(encoding="utf-8") == ".env: tracked env file\n1\n" * 3


@pytest.mark.parametrize("setting", ["git", "gitmodules"])
def test_a_value_in_the_path_of_a_submodule_is_found_whatever_the_settings(
    project: Repo, omerta, setting: str
):
    project.write(".env.local", "BUCKET=acme-prod-data-7731\n")
    path = "vendor/acme-prod-data-7731"
    project.index_info(("160000", "1" * 40, 0, path.encode()))
    if setting == "git":
        project.git("config", "diff.ignoreSubmodules", "all")
    else:
        modules = f'[submodule "data"]\n\tpath = {path}\n\turl = ../data\n\tignore = all\n'
        project.write(".gitmodules", modules)
    found = "vendor/<BUCKET> (path): BUCKET (from .env.local)"
    assert omerta("check", cwd=project.path).lines == [found]
    commit = project.commit("submodule")
    assert omerta("history", cwd=project.path).lines == [f"{commit} {found}"]


def test_a_value_in_a_path_is_found_and_never_shown(project: Repo, omerta):
    project.write(".env.local", "BUCKET=acme-prod-data-7731\n")
    project.write("infra/acme-prod-data-7731.json", f'{{"key": "{_KEY}"}}\n')
    project.write("infra/acme-prod-data-7731/notes.md", "nothing\n")
    project.add("infra")
    result = omerta("check", cwd=project.path)
    assert result.lines == [
        "infra/<BUCKET>.json (path): BUCKET (from .env.local)",
        "infra/<BUCKET>.json:1: API_KEY (from .env)",
        "infra/<BUCKET>/notes.md (path): BUCKET (from .env.local)",
    ]
    assert json.loads(omerta("check", "--json", cwd=project.path).lines[0]) == {
        "path": "infra/<BUCKET>.json",
        "in_path": True,
        "variable": "BUCKET",
        "env_file": ".env.local",
        "form": "plain",
    }
    # A PATH that holds a value never reaches git's command line, and the
    # error that names it shows the variable instead.
    outside = omerta("check", "../acme-prod-data-7731.json", cwd=project.path)
    assert outside.err == "omerta: ../<BUCKET>.json is outside the repository\n"


def test_an_env_file_named_after_a_value_is_shown_with_its_variable(repo: Repo, omerta):
    repo.write(".env.acme-prod-data-7731", "BUCKET=acme-prod-data-7731\nKEY=sk-test-abcdef0123\n")
    repo.write("app.py", "sk-test-abcdef0123\n")
    repo.add("app.py")
    assert omerta("check", cwd=repo.path).lines == ["app.py:1: KEY (from .env.<BUCKET>)"]


def test_a_path_on_another_drive_is_outside_the_repository(
    project: Repo, omerta, monkeypatch: pytest.MonkeyPatch
):
    def relpath(path: str, start: str | None = None) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", relpath)
    result = omerta("check", "D:/elsewhere.py", cwd=project.path)
    assert (result.code, result.err) == (2, "omerta: D:/elsewhere.py is outside the repository\n")


def test_a_path_may_name_the_root_or_an_absolute_path(project: Repo, omerta):
    project.write("src/a.py", f"{_KEY}\n")
    project.write("b.py", f"{_KEY}\n")
    project.add("src/a.py", "b.py")
    expected = ["b.py:1: API_KEY (from .env)", "src/a.py:1: API_KEY (from .env)"]
    assert omerta("check", "..", cwd=project.path / "src").lines == expected
    assert omerta("check", str(project.path / "b.py"), cwd=project.path / "src").lines == [
        expected[0]
    ]


def test_a_path_under_another_name_of_the_repository_selects_its_entries(
    project: Repo, omerta, tmp_path
):
    project.write("src/a.py", f"{_KEY}\n")
    project.add("src/a.py")
    # A link to a folder that git tracks: an entry of its own, with the text of its target.
    project.index_info(("120000", project.blob("src"), 0, b"alias"))
    link_folder(project.path / "alias", project.path / "src")
    # The repository under another name: on Windows a junction, elsewhere a symbolic link.
    other = tmp_path / "other-name"
    link_folder(other, project.path)
    found = ["src/a.py:1: API_KEY (from .env)"]
    for path in (other / "src" / "a.py", other / "src", other):
        assert omerta("check", str(path), cwd=project.path).lines == found
    # A link that the path names itself is not followed: the path is its entry's.
    alias = omerta("check", str(other / "alias"), cwd=project.path)
    assert (alias.code, alias.out, alias.err) == (0, "", "")


def test_a_path_through_a_link_inside_the_repository_is_taken_as_it_is_written(
    project: Repo, omerta
):
    # Git for Windows takes a junction for a folder, and has the files under it
    # at their paths through it, which is what pre-commit passes.
    project.index_info(("100644", project.blob(f"{_KEY}\n"), 0, b"via/b.py"))
    (project.path / "src").mkdir()
    link_folder(project.path / "via", project.path / "src")
    result = omerta("check", "via/b.py", cwd=project.path)
    assert result.lines == ["via/b.py:1: API_KEY (from .env)"]


def test_paths_that_need_it_are_quoted(project: Repo, omerta):
    # Git for Windows refuses a control character in a path unless told not to.
    project.git("config", "core.protectNTFS", "false")
    blob = project.blob(f"{_KEY}\n")
    project.index_info(
        ("100644", blob, 0, b"tab\there.txt"),
        ("100644", blob, 0, b"caf\xc3\xa9.txt"),
        ("100644", blob, 0, b"latin\xe9.txt"),
    )
    assert omerta("check", "--all", cwd=project.path).lines == [
        "café.txt:1: API_KEY (from .env)",
        '"latin\\351.txt":1: API_KEY (from .env)',
        '"tab\\there.txt":1: API_KEY (from .env)',
    ]


def test_an_entry_that_cannot_be_read_is_an_error_after_the_findings_before_it(
    project: Repo, omerta
):
    found = project.blob(f"{_KEY}\n")
    missing = "1234567890" * 4
    project.index_info(("100644", found, 0, b"a.py"), ("100644", missing, 0, b"b.py"))
    result = omerta("check", "--all", cwd=project.path)
    assert result.code == 2
    assert result.lines == ["a.py:1: API_KEY (from .env)"]
    assert result.err == f"omerta: git object {missing} cannot be read\n"


def test_an_env_file_that_cannot_be_parsed_is_an_error_without_its_text(project: Repo, omerta):
    project.write(".env.local", f'OK=1\nBROKEN="{_KEY}\n')
    project.write("app.py", f"{_KEY}\n")
    project.add("app.py")
    result = omerta("check", cwd=project.path)
    assert result.code == 2
    assert result.out == ""
    assert result.err == "omerta: .env.local, line 2: python-dotenv cannot parse this statement\n"
    result.assert_silent_about(_KEY)


def test_an_env_file_that_cannot_be_parsed_is_named_with_the_values_of_the_others_hidden(
    repo: Repo, omerta
):
    # .env.local, which holds the value, is read after the file that fails.
    repo.write(".env.acme-prod-data-7731", 'BROKEN="sk-test-abcdef0123\n')
    repo.write(".env.local", "BUCKET=acme-prod-data-7731\n")
    result = omerta("check", "--all", cwd=repo.path)
    assert result.code == 2
    assert result.err == (
        "omerta: .env.<BUCKET>, line 1: python-dotenv cannot parse this statement\n"
    )


def test_gits_error_output_is_shown_with_each_value_replaced(
    project: Repo, omerta, monkeypatch: pytest.MonkeyPatch
):
    from omerta.git import Git, GitError

    def fail(self: Git) -> set[bytes]:
        raise GitError("diff", 128, f"fatal: cannot read {_KEY}\n".encode())

    monkeypatch.setattr(Git, "staged_paths", fail)
    result = omerta("check", cwd=project.path)
    assert result.code == 2
    assert result.err == (
        "omerta: git diff failed with exit status 128:\nfatal: cannot read <API_KEY>\n"
    )
