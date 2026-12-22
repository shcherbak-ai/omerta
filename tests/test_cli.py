"""The command line: usage, errors, and what reaches the terminal."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import tethered

from conftest import Repo, link_folder
from omerta import __version__, cli, config
from omerta.output import Finding

_KEY = "sk-test-0123456789abcdef"
_ROOT = Path(__file__).resolve().parent.parent


def test_version_and_help_exit_with_0(omerta, tmp_path: Path):
    version = omerta("--version", cwd=tmp_path)
    assert (version.code, version.out) == (0, f"omerta {__version__}\n")
    help_ = omerta("check", "-h", cwd=tmp_path)
    assert help_.code == 0
    assert "--min-chars N" in help_.out


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        ([], "the following arguments are required: COMMAND"),
        (["scan"], "invalid choice: 'scan'"),
        (["check", "--min-chars", "0"], "'0' is not an integer of at least 1"),
        (["check", "--min-chars", "eight"], "'eight' is not an integer of at least 1"),
        (["check", "--all", "a.py"], "PATH arguments cannot be given with --all"),
        (["history", "a.py"], "unrecognized arguments: a.py"),
        (["check", "-C", "x"], "unrecognized arguments: -C"),
        (["docker", "Dockerfile"], "unrecognized arguments: Dockerfile"),
        (["docker", "--min-chars", "3"], "unrecognized arguments: --min-chars 3"),
        # A `--` makes PATHs of the arguments after it, which these do not take.
        (["history", "--", "a.py", "-q"], "unrecognized arguments: a.py -q"),
        (["docker", "--json", "--", "Dockerfile"], "unrecognized arguments: Dockerfile"),
        (["check", "--all", "--", "a.py"], "PATH arguments cannot be given with --all"),
        (["check", "a.py", "--unknown", "b.py"], "unrecognized arguments: --unknown"),
        (["check", "--env-file", "--", "a.py"], "argument --env-file: expected one argument"),
        (["--", "check"], "the following arguments are required: COMMAND"),
    ],
)
def test_a_usage_error_exits_with_2(omerta, tmp_path: Path, args: list[str], problem: str):
    result = omerta(*args, cwd=tmp_path)
    assert result.code == 2
    assert result.out == ""
    assert problem in result.err


@pytest.mark.parametrize("configuration", ["", "min-chars = 0\n"])
def test_a_usage_error_names_an_argument_with_its_values_hidden(
    omerta, repo: Repo, configuration: str
):
    repo.write(".env", "BUCKET=acme-prod-data-7731\n")
    # A configuration that cannot be read leaves the default env files.
    repo.write(".omerta.toml", configuration)
    (repo.path / "sub").mkdir()
    # pre-commit passes the staged files after its args: one whose name starts
    # with "-" is read as an option.
    result = omerta("check", "-acme-prod-data-7731.json", cwd=repo.path / "sub")
    assert (result.code, result.out) == (2, "")
    assert result.err.startswith("usage: omerta [-h]")
    assert result.err.endswith("\nomerta: error: unrecognized arguments: -<BUCKET>.json\n")


def test_a_usage_error_hides_the_values_of_the_folder_given_with_c(
    omerta, repo: Repo, tmp_path: Path
):
    repo.write(".env", "BUCKET=acme-prod-data-7731\n")
    (repo.path / "sub").mkdir()
    # From outside the repository: its env files are those of the -C folders.
    run = ("-C", str(repo.path), "-C", "sub")
    unknown = omerta(*run, "check", "-acme-prod-data-7731.json", cwd=tmp_path)
    assert unknown.code == 2
    assert unknown.err.endswith("\nomerta: error: unrecognized arguments: -<BUCKET>.json\n")
    command = omerta(*run, "acme-prod-data-7731", cwd=tmp_path)
    assert command.code == 2
    assert "invalid choice: '<BUCKET>'" in command.err
    for result in (unknown, command):
        result.assert_silent_about("acme-prod-data-7731")


def test_after_two_dashes_a_file_named_as_an_option_is_a_path(omerta, repo: Repo):
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("app.py", f"{_KEY}\n")
    repo.write("src/a.py", "x = 1\n")
    for name in ("-h", "--env-file", "-q", "--no-encoded"):
        repo.write(name, "notes\n")
    repo.add("app.py", "src/a.py", "-h", "--env-file", "-q", "--no-encoded")
    found = ["app.py:1: API_KEY (from .env)"]
    # pre-commit puts the staged files after the hook's args, in any order:
    # without the `--`, these would be read as options.
    assert omerta("check", "-h", "app.py", cwd=repo.path).code == 0
    assert omerta("check", "--env-file", "src/a.py", "app.py", cwd=repo.path).code == 0
    files = ("-h", "--env-file", "src/a.py", "-q", "--no-encoded", "app.py")
    result = omerta("check", "--", *files, cwd=repo.path)
    assert (result.code, result.lines, result.err) == (1, found, "")
    # The options before it are still options.
    assert omerta("check", "--json", "--", *files, cwd=repo.path).lines == [
        '{"path": "app.py", "line": 1, "variable": "API_KEY", "env_file": ".env", "form": "plain"}'
    ]


@pytest.mark.parametrize(
    "args",
    [
        ("--json", "a.py", "b.py", "-q.py"),
        ("a.py", "--json", "b.py", "-q.py"),
        ("a.py", "b.py", "-q.py", "--json"),
        ("--json", "--", "a.py", "b.py", "-q.py"),
        ("a.py", "--json", "--", "b.py", "-q.py"),
        ("a.py", "b.py", "--json", "--", "-q.py"),
        ("a.py", "--env-file", ".env", "b.py", "--json", "--", "-q.py"),
        # A second `--` is a PATH.
        ("--json", "a.py", "--", "b.py", "--", "-q.py"),
    ],
)
def test_options_and_paths_are_taken_in_any_order(omerta, repo: Repo, args: tuple[str, ...]):
    repo.write(".env", f"API_KEY={_KEY}\n")
    for name in ("a.py", "b.py", "-q.py", "c.py"):
        repo.write(name, f"{_KEY}\n")
    repo.add("a.py", "b.py", "-q.py", "c.py")
    # Without a `--` before it, `-q.py` is `-q` and more.
    named = "--" in args
    result = omerta("check", *(arg for arg in args if named or arg != "-q.py"), cwd=repo.path)
    assert (result.code, result.err) == (1, "")
    found = [json.loads(line)["path"] for line in result.lines]
    assert found == (["-q.py", "a.py", "b.py"] if named else ["a.py", "b.py"])


def test_two_dashes_with_nothing_after_them_name_no_path(omerta, repo: Repo):
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("a.py", f"{_KEY}\n")
    repo.add("a.py")
    commit = repo.commit()
    assert omerta("check", "--", cwd=repo.path).code == 0
    assert omerta("check", "--all", "--", cwd=repo.path).lines == ["a.py:1: API_KEY (from .env)"]
    assert omerta("history", "--", cwd=repo.path).lines == [f"{commit} a.py: API_KEY (from .env)"]


@pytest.mark.parametrize("name", [".pre-commit-hooks.yaml", ".pre-commit-config.yaml", "README.md"])
def test_each_pre_commit_hook_ends_its_args_with_two_dashes(name: str):
    text = (_ROOT / name).read_text(encoding="utf-8")
    entries = re.findall(r"^ *entry: (?:uv run )?omerta check$", text, re.MULTILINE)
    args = re.findall(
        r"^ *entry: (?:uv run )?omerta check\n *args: \[(?:.*, )?--\]$", text, re.MULTILINE
    )
    assert entries
    assert len(args) == len(entries)


def test_an_error_before_the_env_files_are_read_names_their_values_hidden(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    repo.write(".env", "BUCKET=acme-prod-data-7731\n")
    (repo.path / "sub").mkdir()
    missing = omerta("-C", "acme-prod-data-7731", "check", cwd=repo.path / "sub")
    assert missing.err == "omerta: cannot change to <BUCKET>: no such folder\n"
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/acme-prod-data-7731")
    index = omerta("check", cwd=repo.path)
    assert index.err == "omerta: GIT_INDEX_FILE names .git/<BUCKET>, which is not a file\n"


def test_outside_a_repository_omerta_exits_with_2(
    omerta, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    result = omerta("check", cwd=tmp_path)
    assert result.code == 2
    assert result.err.startswith("omerta: git rev-parse failed with exit status 128:\n")
    assert "not a git repository" in result.err


def test_a_folder_given_with_c_must_exist(omerta, repo: Repo):
    result = omerta("-C", "missing", "check", cwd=repo.path)
    assert (result.code, result.err) == (2, "omerta: cannot change to missing: no such folder\n")


def test_a_folder_reached_through_a_link_is_where_the_link_leads(
    omerta, repo: Repo, tmp_path: Path
):
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("sub/app.py", f"{_KEY}\n")
    repo.add("sub/app.py")
    link = tmp_path / "link"
    link_folder(link, repo.path / "sub")
    found = ["sub/app.py:1: API_KEY (from .env)"]
    # git climbs from where the link leads, and so does omerta: not from its parent.
    assert omerta("-C", str(link), "check", "--all", cwd=repo.path).lines == found
    assert omerta("-C", str(link), "check", "app.py", cwd=repo.path).lines == found
    within = omerta("check", "--all", cwd=link)
    assert within.lines == found
    within.assert_silent_about(_KEY)


def test_git_must_be_on_path(omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", "")
    result = omerta("check", cwd=repo.path)
    assert (result.code, result.err) == (2, "omerta: git was not found on PATH\n")


def test_an_unexpected_error_is_reported_without_its_text(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    def fail(*args, **kwargs):
        raise ValueError(f"a bug that shows {_KEY}")

    monkeypatch.setattr(config, "load", fail)
    result = omerta("check", cwd=repo.path)
    assert result.code == 2
    assert result.err.startswith("omerta: unexpected ValueError at test_cli.py:")
    assert "please report it at https://github.com/shcherbak-ai/omerta/issues" in result.err
    result.assert_silent_about(_KEY)


def test_output_is_utf8_with_newlines_whatever_the_stream(monkeypatch: pytest.MonkeyPatch):
    stream = io.StringIO()
    cli._write(stream, "café\n")
    assert stream.getvalue() == "café\n"
    raw = io.BytesIO()
    wrapper = io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n")
    cli._write(wrapper, "café\n")
    assert raw.getvalue() == "café\n".encode()


class _GonePipe:
    """Standard output into a pipe whose reader has gone, failing with ``error``."""

    def __init__(self, fd: int, error: OSError) -> None:
        self.fd = fd
        self.error = error
        self.buffer = self

    def flush(self) -> None:
        pass

    def write(self, data: bytes) -> None:
        raise self.error

    def fileno(self) -> int:
        return self.fd


@pytest.mark.parametrize(
    ("error", "windows"),
    [
        (BrokenPipeError(errno.EPIPE, "Broken pipe"), False),
        (BrokenPipeError(errno.EPIPE, "Broken pipe"), True),
        # Windows, for a reader that went before the write.
        (OSError(errno.EINVAL, "Invalid argument"), True),
    ],
)
def test_a_stream_whose_reader_has_gone_takes_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError, windows: bool
):
    monkeypatch.setattr(cli, "WINDOWS", windows)
    target = tmp_path / "out.txt"
    with target.open("wb") as file:
        cli._write(_GonePipe(file.fileno(), error), "a.py:1: K (from .env)\n")
        # What Python would flush into the stream at exit goes nowhere.
        os.write(file.fileno(), b"a.py:1: K (from .env)\n")
    assert target.read_bytes() == b""


@pytest.mark.parametrize(
    ("error", "windows"),
    [(OSError(errno.EINVAL, "Invalid argument"), False), (OSError(errno.EIO, "I/O error"), True)],
)
def test_another_failure_to_write_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError, windows: bool
):
    monkeypatch.setattr(cli, "WINDOWS", windows)
    with (tmp_path / "out.txt").open("wb") as file, pytest.raises(OSError) as raised:
        cli._write(_GonePipe(file.fileno(), error), "a.py:1: K (from .env)\n")
    assert raised.value is error


def test_findings_to_a_reader_that_stops_early_end_the_run_quietly(repo: Repo):
    repo.write(".env", f"API_KEY={_KEY}\n")
    blob = repo.blob(f"{_KEY}\n")
    # More findings than a pipe holds, so that omerta writes while its reader has gone.
    repo.index_info(*(("100644", blob, 0, f"files/{n:05}.txt".encode()) for n in range(5000)))
    run = "import sys; from omerta.cli import main; sys.exit(main(['check', '--all']))"
    with subprocess.Popen(
        [sys.executable, "-c", run], cwd=repo.path, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        assert process.stdout is not None and process.stderr is not None
        assert process.stdout.readline() == b"files/00000.txt:1: API_KEY (from .env)\n"
        process.stdout.close()
        assert process.stderr.read() == b""
    assert process.returncode == 1


def test_findings_go_to_stdout_and_errors_to_stderr(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    from omerta import check
    from omerta.errors import OmertaError

    def run(git, entries, targets, patterns, findings: list[Finding]) -> None:
        findings.append(Finding(path=b"b.py", line=1, variable="K", env_file=".env"))
        findings.append(Finding(path=b"a.py", line=2, variable="K", env_file=".env"))
        raise OmertaError("stopped")

    monkeypatch.setattr(check, "run", run)
    result = omerta("check", cwd=repo.path)
    assert result.code == 2
    assert result.lines == ["a.py:2: K (from .env)", "b.py:1: K (from .env)"]
    assert result.err == "omerta: stopped\n"
    quiet = omerta("check", "--quiet", cwd=repo.path)
    assert (quiet.code, quiet.out, quiet.err) == (2, "", "omerta: stopped\n")


def test_a_value_with_a_nul_is_found_where_it_is_whole(omerta, repo: Repo):
    repo.write(".env", b"KEY=abc\0defghijkl\n")
    repo.write("a.txt", "one\ntwo\nthe abc of things\nfour\nfive\n")
    repo.write("b.bin", b"one\nthe abc\nabc\0defghijkl\n")
    repo.add("a.txt", "b.bin")
    result = omerta("check", cwd=repo.path)
    assert (result.code, result.lines, result.err) == (1, ["b.bin:3: KEY (from .env)"], "")


def test_an_env_file_in_utf16_without_a_byte_order_mark_is_read_as_it_is(omerta, repo: Repo):
    # As UTF-8, each of its characters is followed by a NUL, in the values too:
    # they match text written the same way, and no ordinary one.
    repo.write(".env", f"KEY={_KEY}\n".encode("utf-16-le"))
    repo.write("app.py", f'KEY = "{_KEY}"\n')
    repo.write("wide.txt", f"\nexport KEY={_KEY}\n".encode("utf-16-le"))
    repo.add("app.py", "wide.txt")
    result = omerta("check", cwd=repo.path)
    assert (result.code, result.err) == (1, "")
    assert [line.partition(":")[0] for line in result.lines] == ["wide.txt"]
    result.assert_silent_about(_KEY, "\0".join(_KEY))


@pytest.mark.parametrize("turned", [False, True])
def test_a_value_that_another_of_its_key_encodes_to_enters_where_it_is_written(
    omerta, repo: Repo, turned: bool
):
    # The second is the URL form of the first: a form of both.
    values = ["p@ssw0rd/xyz", "p%40ssw0rd%2Fxyz"]
    order = values[::-1] if turned else values
    repo.write(".env", "".join(f"DB_PASSWORD={value}\n" for value in order))
    commits = []
    for value in values:
        repo.write("a.py", f"{value}\n")
        repo.add("a.py")
        commits.append(repo.commit())
    result = omerta("history", cwd=repo.path)
    assert (result.code, result.lines) == (
        1,
        [f"{commit} a.py: DB_PASSWORD (from .env)" for commit in reversed(commits)],
    )


@pytest.mark.parametrize("turned", [False, True])
def test_a_value_that_a_version_held_as_another_of_its_key_does_not_enter_again(
    omerta, repo: Repo, turned: bool
):
    # The first is a form of the second, a URL without its trailing slash: the
    # version that the second commit replaces held both.
    values = ["https://host.example.com", "https://host.example.com/"]
    order = values[::-1] if turned else values
    repo.write(".env", "".join(f"URL={value}\n" for value in order))
    commits = []
    for value in values:
        repo.write("a.py", f"{value}\n")
        repo.add("a.py")
        commits.append(repo.commit())
    result = omerta("history", cwd=repo.path)
    assert (result.code, result.lines) == (1, [f"{commits[0]} a.py: URL (from .env)"])


def test_the_entry_point_exits_with_the_code_of_main(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "argv", ["omerta", "--version"])
    assert cli.main() == 0


def test_no_test_reaches_the_network():
    with socket.socket() as connection, pytest.raises(tethered.EgressBlocked):
        connection.connect(("192.0.2.1", 443))
