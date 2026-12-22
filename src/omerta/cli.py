"""The command line: ``omerta check``, ``omerta history`` and ``omerta docker``."""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import sys
import traceback
from pathlib import Path
from typing import NoReturn, TextIO

from omerta import __version__, check, config, docker, envfiles, history
from omerta.errors import OmertaError
from omerta.git import WINDOWS, Git, GitError, environment, find_executable, find_repository
from omerta.output import Finding, json_line, sort_key, text_line
from omerta.search import Target, redact, targets

_ISSUES = "https://github.com/shcherbak-ai/omerta/issues"


def main(argv: list[str] | None = None) -> int:
    """Run omerta with the arguments of the command line, or ``argv``.

    Returns:
        The exit code: 0 when nothing is found, 1 when a value, a tracked env
        file or an env file in a build context is found, and 2 on an error,
        which wins over findings.
    """
    # argparse writes each option here as it reads it: after a usage error, the
    # `-C` folders read before it are still known.
    args = argparse.Namespace(folders=[])
    try:
        _parse(sys.argv[1:] if argv is None else argv, args)
    except SystemExit as exit_:  # --help and --version
        return exit_.code if isinstance(exit_.code, int) else 0 if exit_.code is None else 2
    except _UsageError as usage:
        # An argument may hold a value: a staged file whose name starts with
        # "-", which argparse reads as an option where no `--` comes before it.
        folder = os.path.realpath(os.path.join(os.getcwd(), *args.folders))
        _write(sys.stderr, _hidden(str(usage), _readable(find_repository(folder), None)))
        return 2
    findings: list[Finding] = []
    searched: list[Target] = []

    def hide(data: bytes) -> bytes:
        """``data`` with each value of the env files replaced by its variable's name."""
        return redact(data, searched)

    try:
        _run(args, findings, searched)
        error = None
    except GitError as failure:
        error = failure.describe(hide)
    except OmertaError as failure:
        error = str(failure)
    except Exception as failure:  # noqa: BLE001 - reported without its text, which may hold a value
        frame = traceback.extract_tb(failure.__traceback__)[-1]
        error = (
            f"unexpected {type(failure).__name__} at {Path(frame.filename).name}:{frame.lineno}; "
            f"please report it at {_ISSUES}"
        )
    if not args.quiet:
        line = json_line if args.json else text_line
        ordered = sorted(findings, key=sort_key)
        _write(sys.stdout, "".join(line(each, hide) + "\n" for each in ordered))
    if error is not None:
        # A path or an env file's name in the message may hold a value too.
        _write(sys.stderr, _hidden(f"omerta: {error}\n", searched))
        return 2
    return 1 if findings else 0


def _run(args: argparse.Namespace, findings: list[Finding], searched: list[Target]) -> None:
    """Run a command, adding what it finds to ``findings``, and its targets to ``searched``."""
    start = os.getcwd()
    folder = start
    top = None
    try:
        for given in args.folders:
            folder = os.path.join(folder, given)
            if not os.path.isdir(folder):
                raise OmertaError(f"cannot change to {given}: no such folder")
        # Where its links lead, as git sees it: git's `--show-cdup` climbs from there.
        folder = os.path.realpath(folder)
        executable = find_executable(
            os.environ.get("PATH", ""), [start, folder], find_repository(folder)
        )
        git = Git(executable, folder, environment())
        git.open()
        top = git.top
        if args.command == "history" and git.is_shallow():
            raise OmertaError(
                "this repository is a shallow clone, whose history stops at a cut: fetch all of "
                "it (in CI, check out with fetch-depth: 0)"
            )
        settings = _settings(Path(top), args)
        index = git.index()
        sources = envfiles.find(Path(top), settings.patterns, {entry.path for entry in index})
        searched.extend(targets(sources, settings))
    except OmertaError:
        # The error may name a path or an env file whose name holds a value:
        # the values of every env file that can be read are hidden in it.
        if top is None:
            top = find_repository(os.path.realpath(folder))
        searched.extend(_readable(top, args))
        raise
    if args.command == "check":
        entries = check.select(git, index, args.paths, args.all)
        check.run(git, entries, searched, settings.patterns, findings)
    elif args.command == "history":
        history.run(git, searched, settings.patterns, findings)
    else:
        known = {source.path for source in sources}
        searched.extend(_also_named(Path(top), settings, known))
        docker.run(Path(top), settings, findings)


def _settings(top: Path, args: argparse.Namespace | None) -> config.Settings:
    """The settings of a run: the options of ``args``, if read, over the configuration."""
    if args is None:
        return config.load(top)
    return config.load(
        top,
        env_files=args.env_files,
        min_chars=args.min_chars,
        ignore=args.ignore,
        encoded=args.encoded,
    )


def _also_named(top: Path, settings: config.Settings, known: set[str]) -> list[Target]:
    """The targets of the env files that ``docker`` reports beside the sources, to hide in it.

    It names tracked env files and those of nested repositories too, and a
    path may hold one of their values (``Dockerfile.<TOKEN>``), so their
    values are hidden in its output as the sources' are. One that cannot be
    read or parsed, or a swap file, has none.
    """
    found: list[Target] = []
    for path in envfiles.every(top, settings.patterns):
        if path not in known:
            env_file = envfiles.EnvFile(path, top.joinpath(*path.split("/")))
            with contextlib.suppress(OmertaError):
                found.extend(targets([env_file], settings))
    return found


def _readable(top: str | None, args: argparse.Namespace | None) -> list[Target]:
    """The targets of every env file that can be read, to hide in an error.

    For an error that comes before the search has its own: the env files of the
    repository at ``top``, tracked ones too, as the index may not have been
    read, with the settings of the run, or the defaults where those cannot be
    read.
    """
    found: list[Target] = []
    if top is None:
        return found
    try:
        settings = _settings(Path(top), args)
    except OmertaError:
        settings = config.DEFAULTS
    with contextlib.suppress(OmertaError):
        for source in envfiles.find(Path(top), settings.patterns, set()):
            with contextlib.suppress(OmertaError):
                found.extend(targets([source], settings))
    return found


def _hidden(text: str, searched: list[Target]) -> str:
    """``text`` with each value of the env files replaced by its variable's name."""
    data = redact(text.encode("utf-8", "surrogateescape"), searched)
    return data.decode("utf-8", "backslashreplace")


class _UsageError(Exception):
    """A command line that cannot be read: argparse's usage and message, not yet printed."""


class _Parser(argparse.ArgumentParser):
    """argparse's parser, whose errors are raised, to be printed with the values hidden."""

    def error(self, message: str) -> NoReturn:
        """Raise the usage and ``message``, as argparse would print them."""
        raise _UsageError(f"{self.format_usage()}{self.prog}: error: {message}\n")


def _parse(given: list[str], args: argparse.Namespace) -> None:
    """Read the arguments of the command line into ``args``.

    After a ``--``, every argument is a PATH, wherever the options and the
    PATHs before it are.

    Raises:
        _UsageError: The command line cannot be read.
    """
    parser, check_parser = _parser()
    end = given.index("--") if "--" in given else len(given)
    paths = given[end + 1 :]
    _, left = parser.parse_known_args(given[:end], args)
    if args.command == "check":
        # argparse gives a command the PATHs before one of its options only:
        # those that come after it are left over, with what is no option.
        more, left = check_parser.parse_known_args(left)
        args.paths = [*args.paths, *more.paths, *paths]
    else:
        left += paths
    if left:
        parser.error(f"unrecognized arguments: {' '.join(left)}")
    if args.command == "check" and args.all and args.paths:
        check_parser.error("PATH arguments cannot be given with --all")


def _parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    """The parser of the command line, and that of ``check``."""
    parser = _Parser(
        prog="omerta",
        description="Fail when a value of your env files, e.g. an API key in .env, is in git.",
    )
    parser.add_argument(
        "-C",
        dest="folders",
        action="append",
        default=[],
        metavar="PATH",
        help="run as if started in PATH, as git -C does",
    )
    parser.add_argument("--version", action="version", version=f"omerta {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    # The options of every command, then those of the commands that search values.
    common = _Parser(add_help=False)
    common.add_argument(
        "--env-file",
        dest="env_files",
        action="append",
        metavar="PATTERN",
        help="an env file pattern, repeatable (default: .env and .env.*)",
    )
    common.add_argument("--json", action="store_true", help="findings as JSON Lines")
    common.add_argument(
        "-q", "--quiet", action="store_true", help="print no findings: the exit code says it"
    )
    options = _Parser(add_help=False, parents=[common])
    options.add_argument(
        "--min-chars",
        type=_positive,
        metavar="N",
        help="the shortest value searched for, in characters (default: 8)",
    )
    options.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="NAME",
        help="a variable not searched for, repeatable",
    )
    options.add_argument(
        "--encoded",
        action=argparse.BooleanOptionalAction,
        help="search the URL, JSON and base64 forms too (default), or the plain forms only",
    )
    found = commands.add_parser(
        "check",
        parents=[options],
        help="search the staged changes, PATHs, or every index entry",
        description=(
            "Search the index content of the staged changes, of the PATHs given, or with --all "
            "of every entry."
        ),
    )
    found.add_argument("paths", nargs="*", metavar="PATH", help="paths of index entries")
    found.add_argument("--all", action="store_true", help="search every index entry")
    commands.add_parser(
        "history",
        parents=[options],
        help="search every blob and message reachable from a ref",
        description=(
            "Search every blob reachable from a ref, and the messages of the commits and tags."
        ),
    )
    built = commands.add_parser(
        "docker",
        parents=[common],
        help="find the env files in the build context of each Dockerfile of the working tree",
        description=(
            "Find the env files in the build context of each Dockerfile of the working tree, "
            "whatever git makes of either: those that its .dockerignore, matched as Docker's "
            "BuildKit matches it, does not leave out."
        ),
    )
    built.set_defaults(min_chars=None, ignore=[], encoded=None)
    return parser, found


def _positive(text: str) -> int:
    """An integer of at least 1, from the command line."""
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not an integer of at least 1")
    return number


def _write(stream: TextIO, text: str) -> None:
    """Write text to a stream in UTF-8, with ``\\n`` line ends, whatever its encoding.

    A stream whose reader has gone (``omerta history | head``) takes nothing
    more: the rest is dropped, and so is what Python would flush into it at exit.
    """
    buffer = getattr(stream, "buffer", None)
    try:
        if buffer is None:
            stream.write(text)
            return
        stream.flush()
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    except OSError as error:
        if not _reader_gone(error):
            raise
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())
        os.close(devnull)


def _reader_gone(error: OSError) -> bool:
    """Whether a write failed because the reader of its pipe has gone.

    Other platforms raise :class:`BrokenPipeError`. Windows raises it too
    for a reader that goes while omerta writes, but ``EINVAL`` for one that
    went before the write.
    """
    return isinstance(error, BrokenPipeError) or (WINDOWS and error.errno == errno.EINVAL)
