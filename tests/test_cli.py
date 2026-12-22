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
    assert "-h, --help" in help_.out
    # Under its long name, and a start of it, as argparse takes any option.
    for args in (["check", "--help"], ["check", "--he"], ["history", "-h"], ["docker", "-h"]):
        assert omerta(*args, cwd=tmp_path).out.startswith(f"usage: omerta {args[0]} [-h]")
    assert omerta("-h", cwd=tmp_path).out.startswith("usage: omerta [-h]")


@pytest.mark.parametrize(
    "args",
    [
        # A file whose name starts with `-`, which a hook passes without `--`.
        ["check", "-hello.txt"],
        ["check", "app.py", "-qh"],
        ["check", "--json", "-help.md", "app.py"],
        ["history", "-qh"],
        ["docker", "-hq"],
        ["-hC", "check"],
    ],
)
def test_a_help_option_inside_another_argument_is_a_usage_error(
    omerta, repo: Repo, args: list[str]
):
    # argparse reads the `-h` in it: the help was printed, nothing was
    # searched, and the run exited with 0.
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("app.py", f"{_KEY}\n")
    repo.add("app.py")
    result = omerta(*args, cwd=repo.path)
    assert (result.code, result.out) == (2, "")
    assert result.err.startswith("usage: omerta ")
    assert "error: -h is inside another argument" in result.err
    # Asked for in an argument of its own, the help is printed whatever the others are.
    assert omerta(*args, "-h", cwd=repo.path).code == 0


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        ([], "the following arguments are required: COMMAND"),
        (["scan"], "invalid choice: 'scan'"),
        (["check", "--min-chars", "0"], "0 is not an integer of at least 1"),
        (["check", "--min-chars", "eight"], "eight is not an integer of at least 1"),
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
        (
            ["check", "--env-file", "/etc/.env"],
            "argument --env-file: env file pattern /etc/.env is absolute",
        ),
        (["docker", "--env-file="], "argument --env-file: an env file pattern is empty"),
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


@pytest.mark.parametrize(
    ("value", "args", "problem"),
    [
        # argparse takes the first letters of these for options.
        (
            "quarterly-reports-7731",
            ["check", "-quarterly-reports-7731.json"],
            "unrecognized arguments: -<BUCKET>.json",
        ),
        (
            "q-reports-7731-prod",
            ["check", "-q-reports-7731-prod.json"],
            "unrecognized arguments: -<BUCKET>.json",
        ),
        (
            "Config-reports-7731",
            ["-Config-reports-7731", "scan"],
            "invalid choice: 'scan'",
        ),
        (
            "h-reports-7731-prod",
            ["check", "-h-reports-7731-prod.json"],
            "unrecognized arguments: -<BUCKET>.json",
        ),
        # These, `repr` writes with escapes.
        (
            "abcd\u00a0efgh1",
            ["check", "--min-chars", "abcd\u00a0efgh1"],
            "argument --min-chars: <BUCKET> is not an integer of at least 1",
        ),
        ("abcd\u00a0efgh1", ["abcd\u00a0efgh1"], "invalid choice: '<BUCKET>'"),
        ("esc\x1b[31m-7731", ["esc\x1b[31m-7731"], "invalid choice: '<BUCKET>'"),
        ("it's\"quoted", ["check", "--all=it's\"quoted"], "explicit argument '<BUCKET>'"),
        ("CORP\\svc-build-77", ["CORP\\svc-build-77"], "invalid choice: '<BUCKET>'"),
        # Without its value, the command line can be read, or prints its help.
        ("--unknown-7731", ["check", "--unknown-7731"], "the arguments cannot be read"),
        ("--min-chars=x", ["check", "--min-chars=x", "-h"], "the arguments cannot be read"),
    ],
)
def test_a_usage_error_names_no_part_of_a_value(
    omerta, repo: Repo, value: str, args: list[str], problem: str
):
    # Without the encoded forms, of which JSON's has some of the escapes.
    repo.write(".omerta.toml", "encoded = false\n")
    repo.write(".env", f"BUCKET={value}\n")
    result = omerta(*args, cwd=repo.path)
    assert (result.code, result.out) == (2, "")
    assert result.err.startswith("usage: omerta ")
    assert problem in result.err
    result.assert_silent_about(value, value[1:], repr(value)[1:-1])


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        # The whole argument is the value: without it, the command line can be read.
        ("--env-file=/reports-7731", "the arguments cannot be read"),
        ("/reports-7731", "env file pattern <BUCKET>/**.env has '**' within a part"),
        ("reports-7731", "env file pattern /<BUCKET>/**.env is absolute"),
    ],
)
def test_a_pattern_of_the_command_line_that_cannot_be_read_shows_no_part_of_a_value(
    omerta, repo: Repo, value: str, problem: str
):
    # argparse takes the pattern out of its argument, and the error named it:
    # a part of the value, in which the whole value is not found.
    repo.write(".env", f"BUCKET={value}\n")
    result = omerta("check", "--env-file=/reports-7731/**.env", cwd=repo.path)
    assert (result.code, result.out) == (2, "")
    assert result.err.startswith("usage: omerta ")
    assert problem in result.err
    result.assert_silent_about("reports-7731")


def test_a_usage_error_hides_the_values_of_the_env_files_that_its_options_name(omerta, repo: Repo):
    repo.write("secrets.txt", "BUCKET=acme-prod-data-7731\n")
    run = ("check", "--env-file", "secrets.txt")
    unknown = omerta(*run, "-acme-prod-data-7731.json", cwd=repo.path)
    # argparse stops at this one, before it gives any of the command's options.
    wrong = omerta(*run, "--min-chars", "acme-prod-data-7731", cwd=repo.path)
    assert unknown.err.endswith("error: unrecognized arguments: -<BUCKET>.json\n")
    assert wrong.err.endswith("--min-chars: <BUCKET> is not an integer of at least 1\n")
    for result in (unknown, wrong):
        assert result.code == 2
        result.assert_silent_about("acme-prod-data-7731")


@pytest.mark.parametrize(
    ("value", "args", "folder"),
    [
        ("config-7731", ["-C", "config-7731"], "<BUCKET>"),
        ("config-7731", ["-Cconfig-7731"], "<BUCKET>"),
        ("config-7731", ["-C.", "-Cconfig-7731/sub"], "<BUCKET>/sub"),
        # Not even without its first letter.
        ("Config-7731", ["-Config-7731"], "a folder given with -C"),
    ],
)
def test_a_folder_that_does_not_exist_is_named_without_any_part_of_a_value(
    omerta, repo: Repo, value: str, args: list[str], folder: str
):
    repo.write(".env", f"BUCKET={value}\n")
    result = omerta(*args, "check", cwd=repo.path)
    assert (result.code, result.err) == (2, f"omerta: cannot change to {folder}: no such folder\n")
    result.assert_silent_about(value, value[1:])


@pytest.mark.parametrize("argument", ["-\ud800x", "-\udcff\ud800", "-\udcffx"])
def test_an_argument_that_is_not_unicode_is_a_usage_error_as_any_other(
    omerta, repo: Repo, argument: str
):
    # Windows' arguments can have half of a character, and those of other
    # platforms a byte that is not UTF-8.
    repo.write(".env", "BUCKET=acme-prod-data-7731\n")
    for args in (["check", argument], ["check", "--min-chars", argument[1:]], [argument[1:]]):
        result = omerta(*args, cwd=repo.path)
        assert (result.code, result.out) == (2, "")
        assert "\nomerta" in result.err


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


def test_an_error_hides_the_values_of_a_tracked_env_file_whenever_it_comes(omerta, repo: Repo):
    repo.write(".env", "BUCKET=acme-prod-data-7731\n")
    outside = ("check", "../acme-prod-data-7731.json")
    hidden = "omerta: ../<BUCKET>.json is outside the repository\n"
    assert omerta(*outside, cwd=repo.path).err == hidden
    repo.add(".env")
    # It is no source, but its values are no less secret.
    result = omerta(*outside, cwd=repo.path)
    assert (result.code, result.out, result.err) == (2, "", hidden)


def test_an_error_hides_a_value_that_its_quoting_escapes(omerta, repo: Repo):
    repo.write(".env", "BUCKET=acme\x7fprod-7731\nNAME='it\"s\\made-up'\nKEY=abcd\u00a0efgh1\n")
    repo.write(".omerta.toml", "encoded = false\n")
    # A file's name, which has the value.
    repo.write(".env.acme\x7fprod-7731", 'BAD="not closed\n')
    named = omerta("check", cwd=repo.path)
    assert named.err == (
        'omerta: ".env.<BUCKET>", line 1: python-dotenv cannot parse this statement\n'
    )
    (repo.path / ".env.acme\x7fprod-7731").unlink()
    # A pattern of the command line.
    pattern = omerta("check", "--env-file", '/it"s\\made-up', cwd=repo.path)
    assert pattern.err.endswith(
        "error: argument --env-file: env file pattern /<NAME> is absolute: write it from the root\n"
    )
    # The configuration, in omerta's own words and in those of tomllib.
    repo.write(".omerta.toml", '"abcd\u00a0efgh1" = 1\n')
    setting = omerta("check", cwd=repo.path)
    assert setting.err == "omerta: .omerta.toml: unknown setting <KEY>\n"
    repo.write(".omerta.toml", '["abcd\u00a0efgh1"]\n["abcd\u00a0efgh1"]\n')
    twice = omerta("check", cwd=repo.path)
    assert twice.err.startswith("omerta: .omerta.toml: Cannot declare ('<KEY>',) twice (at line 2")
    for result in (named, pattern, setting, twice):
        assert result.code == 2
        result.assert_silent_about("prod-7731", "made-up", "efgh1")


@pytest.mark.parametrize("command", ["check", "history", "docker"])
def test_a_folder_that_cannot_be_listed_is_named_with_its_values_hidden(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch, command: str
):
    repo.write(".omerta.toml", 'env-files = ["**/.env"]\n')
    repo.write(".env", "TOKEN=made-up-token-0123\n")
    # Walked before the folder and after it.
    repo.write("a/.env", "A=made-up-value-of-a\n")
    repo.write("z/.env", "Z=made-up-value-of-z\n")
    (repo.path / "made-up-token-0123-made-up-value-of-a-made-up-value-of-z").mkdir()
    scandir = os.scandir

    def refuse(path: str | Path):
        if Path(path).name.startswith("made-up-token-0123"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse)
    result = omerta(command, cwd=repo.path)
    assert (result.code, result.out, result.err) == (
        2,
        "",
        "omerta: folder <TOKEN>-<A>-<Z> cannot be listed (Permission denied)\n",
    )
    result.assert_silent_about("made-up-value-of-a", "made-up-value-of-z")


def test_docker_names_a_folder_of_a_nested_repository_with_its_values_hidden(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    repo.write(".omerta.toml", 'env-files = ["**/.env"]\n')
    repo.write(".env", "TOKEN=tracked-token-0123\n")
    repo.add(".env")
    # Only docker enters it, to find what a build would copy.
    Repo(repo.path / "vendor")
    (repo.path / "vendor" / "tracked-token-0123").mkdir()
    scandir = os.scandir

    def refuse(path: str | Path):
        if Path(path).name == "tracked-token-0123":
            raise PermissionError(errno.EACCES, "Permission denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse)
    result = omerta("docker", cwd=repo.path)
    assert (result.code, result.out, result.err) == (
        2,
        "",
        "omerta: folder vendor/<TOKEN> cannot be listed (Permission denied)\n",
    )
    assert omerta("check", "--all", cwd=repo.path).lines == [".env: tracked env file"]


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


def _plant_git(folder: Path) -> None:
    """Put a program named git in a folder, which fails wherever it is run."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("git", "git.exe"):
        planted = folder / name
        planted.write_bytes(b"#!/bin/sh\nexit 3\n")
        planted.chmod(0o755)


def test_a_git_where_omerta_starts_or_in_the_repository_is_not_run(
    omerta, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo.write(".env", f"API_KEY={_KEY}\n")
    repo.write("a.py", f"{_KEY}\n")
    repo.add("a.py")
    start, tools = tmp_path / "start", repo.path / "tools"
    _plant_git(start)
    _plant_git(tools)
    (repo.path / "sub").mkdir()
    real = os.environ["PATH"]
    found = ["a.py:1: API_KEY (from .env)"]
    for planted in (start, tools):
        monkeypatch.setenv("PATH", f"{planted}{os.pathsep}{real}")
        result = omerta("-C", str(repo.path / "sub"), "check", "--all", cwd=start)
        assert (result.lines, result.err) == (found, "")
    result.assert_silent_about(_KEY)


def test_a_git_in_the_folder_given_with_c_is_not_run_outside_a_repository_either(
    omerta, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    folder, start = tmp_path / "folder", tmp_path / "start"
    start.mkdir()
    _plant_git(folder)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    result = omerta("-C", str(folder), "check", cwd=start)
    assert result.code == 2
    assert "not a git repository" in result.err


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
def test_another_failure_to_write_is_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError, windows: bool
):
    monkeypatch.setattr(cli, "WINDOWS", windows)
    target = tmp_path / "out.txt"
    with target.open("wb") as file:
        assert cli._write(_GonePipe(file.fileno(), error), "a.py:1: K (from .env)\n") is error
        # What Python would flush into the stream at exit does not fail again.
        os.write(file.fileno(), b"a.py:1: K (from .env)\n")
    assert target.read_bytes() == b""


def _repository_with_a_finding_and_an_error(repo: Repo) -> None:
    """Staged: a file with a value, and one after it whose object is missing."""
    repo.write(".env", f"API_KEY={_KEY}\n")
    blob = repo.blob(f"{_KEY}\n")
    repo.index_info(("100644", blob, 0, b"a.py"), ("100644", "1" * 40, 0, b"b.py"))


def test_a_closed_standard_output_takes_nothing_and_fails_nothing(
    omerta, repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    _repository_with_a_finding_and_an_error(repo)
    # As Python has it after `omerta check >&-`.
    monkeypatch.setattr(sys, "stdout", None)
    assert omerta("check", "c.py", cwd=repo.path).code == 0
    found = omerta("check", "a.py", cwd=repo.path)
    assert (found.code, found.out, found.err) == (1, "", "")
    both = omerta("check", "--all", cwd=repo.path)
    assert (both.code, both.err) == (2, f"omerta: git object {'1' * 40} cannot be read\n")
    monkeypatch.setattr(sys, "stderr", None)
    assert omerta("check", "--all", cwd=repo.path).code == 2
    assert omerta("check", "--unknown", cwd=repo.path).code == 2
    assert omerta("--version", cwd=repo.path).code == 0


def test_a_standard_output_that_cannot_be_written_is_an_error_before_the_pending_one(
    omerta, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _repository_with_a_finding_and_an_error(repo)
    full = OSError(errno.ENOSPC, "No space left on device")
    failed = "omerta: standard output cannot be written (No space left on device)\n"
    with (tmp_path / "out.txt").open("wb") as file:
        monkeypatch.setattr(sys, "stdout", _GonePipe(file.fileno(), full))
        found = omerta("check", "a.py", cwd=repo.path)
        both = omerta("check", "--all", cwd=repo.path)
        quiet = omerta("check", "-q", "a.py", cwd=repo.path)
        version = omerta("--version", cwd=repo.path)
        monkeypatch.setattr(sys, "stderr", _GonePipe(file.fileno(), full))
        silent = omerta("check", "a.py", cwd=repo.path)
    assert (found.code, found.err) == (2, failed)
    assert (both.code, both.err) == (2, f"{failed}omerta: git object {'1' * 40} cannot be read\n")
    assert (quiet.code, quiet.err) == (1, "")
    assert (version.code, version.err) == (2, failed)
    assert (silent.code, silent.err) == (2, "")


def test_an_error_that_cannot_be_written_leaves_the_exit_code(
    omerta, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with (tmp_path / "err.txt").open("wb") as file:
        full = OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(sys, "stderr", _GonePipe(file.fileno(), full))
        assert omerta("check", "--unknown", cwd=repo.path).code == 2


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


@pytest.mark.parametrize(
    ("written", "form"),
    [
        ("made%20up%2F%C3%A9%20%22key%22", "url"),
        ("made%20up%2f%c3%a9%20%22key%22", "url"),
        ("made+up%2F%C3%A9+%22key%22", "url"),
        ("made+up%2f%c3%a9+%22key%22", "url"),
        (r"made up/\u00e9 \"key\"", "json"),
        (r"made up\/\u00e9 \"key\"", "json"),
        (r"made up/é \"key\"", "json"),
        (r"made up\/é \"key\"", "json"),
    ],
)
def test_a_url_and_a_json_form_is_found_at_its_line_however_it_is_escaped(
    omerta, repo: Repo, written: str, form: str
):
    repo.write(".env", "KEY='made up/é \"key\"'\n")
    repo.write("a.txt", f"one\ntwo\nx={written}\n")
    repo.add("a.txt")
    result = omerta("check", "--json", cwd=repo.path)
    assert (result.code, [json.loads(line) for line in result.lines]) == (
        1,
        [{"path": "a.txt", "line": 3, "variable": "KEY", "env_file": ".env", "form": form}],
    )
    result.assert_silent_about(written)


def test_encoded_and_no_encoded_override_the_configuration(omerta, repo: Repo):
    repo.write(".env", "KEY=made-up/0123456789\n")
    repo.write("a.txt", "made-up%2F0123456789\n")
    repo.add("a.txt")
    found = ["a.txt:1: KEY (from .env)"]
    repo.write(".omerta.toml", "encoded = false\n")
    assert omerta("check", cwd=repo.path).lines == []
    assert omerta("check", "--encoded", cwd=repo.path).lines == found
    repo.write(".omerta.toml", "encoded = true\n")
    assert omerta("check", cwd=repo.path).lines == found
    assert omerta("check", "--no-encoded", cwd=repo.path).lines == []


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


def test_a_variable_whose_name_has_the_value_of_another_is_named_without_it(omerta, repo: Repo):
    repo.write(
        ".env", "SERVICE=PAYMENTS_API\nPAYMENTS_API_TOKEN=tok-0123456789\nQ=tok-9876543210\n"
    )
    repo.write("c.txt", "tok-9876543210 tok-0123456789\n")
    repo.write("tok-0123456789.txt", "")
    repo.add("c.txt", "tok-0123456789.txt")
    result = omerta("check", cwd=repo.path)
    # Sorted by the names themselves: P before Q.
    assert (result.code, result.lines) == (
        1,
        [
            "c.txt:1: <SERVICE>_TOKEN (from .env)",
            "c.txt:1: Q (from .env)",
            "<***_TOKEN>.txt (path): <SERVICE>_TOKEN (from .env)",
        ],
    )
    as_json = omerta("check", "--json", "c.txt", cwd=repo.path)
    assert json.loads(as_json.lines[0])["variable"] == "<SERVICE>_TOKEN"


def test_the_entry_point_exits_with_the_code_of_main(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "argv", ["omerta", "--version"])
    assert cli.main() == 0


def test_no_test_reaches_the_network():
    with socket.socket() as connection, pytest.raises(tethered.EgressBlocked):
        connection.connect(("192.0.2.1", 443))
