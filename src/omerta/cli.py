"""The command line: ``omerta check``, ``omerta history`` and ``omerta docker``."""

from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import io
import os
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn, TextIO

from omerta import __version__, check, config, docker, envfiles, history
from omerta.errors import OmertaError
from omerta.git import WINDOWS, Git, GitError, environment, find_executable, find_repository
from omerta.output import Finding, json_line, sort_key, text_line
from omerta.patterns import Pattern
from omerta.search import Target, redact, targets

_ISSUES = "https://github.com/shcherbak-ai/omerta/issues"


@dataclass
class _Run:
    """What a run knows and has found so far, from which it prints, after an error too."""

    args: argparse.Namespace
    top: str | None = None
    """The root of the repository, once git has named it."""

    searched: list[Target] = field(default_factory=list)
    """The values searched for, and for ``docker``, those hidden in what it finds."""

    findings: list[Finding] = field(default_factory=list)


def main(argv: list[str] | None = None) -> int:
    """Run omerta with the arguments of the command line, or ``argv``.

    Returns:
        The exit code: 0 when nothing is found, 1 when a value, a tracked env
        file or an env file in a build context is found, and 2 on an error,
        which wins over findings.
    """
    given = sys.argv[1:] if argv is None else argv
    run = _Run(_arguments())
    error = None
    try:
        try:
            _parse(given, run.args)
            _search(run)
        except OmertaError as failure:
            error = _explained(failure, given, run)
    except SystemExit:  # --help and --version, which argparse has written but not flushed
        return 0 if _print("") else 2
    except Exception as failure:  # noqa: BLE001 - reported without its text, which may hold a value
        frame = traceback.extract_tb(failure.__traceback__)[-1]
        error = (
            f"omerta: unexpected {type(failure).__name__} at {Path(frame.filename).name}:"
            f"{frame.lineno}; please report it at {_ISSUES}\n"
        )
    printed = True
    if run.findings and not run.args.quiet:

        @functools.cache
        def hide(data: bytes) -> bytes:
            """``data`` with each value of the env files replaced by its variable's name."""
            return redact(data, run.searched)

        line = json_line if run.args.json else text_line
        ordered = sorted(run.findings, key=sort_key)
        printed = _print("".join(line(each, hide) + "\n" for each in ordered))
    if error is not None:
        _write(sys.stderr, error)
    if error is not None or not printed:
        return 2
    return 1 if run.findings else 0


def _search(run: _Run) -> None:
    """Run a command, adding what it searches for and what it finds to ``run``."""
    args = run.args
    start = folder = os.getcwd()
    for place, given in enumerate(args.folders):
        folder = os.path.join(folder, given)
        if not os.path.isdir(folder):
            raise _NoFolderError(place)
    # Where its links lead, as git sees it: git's `--show-cdup` climbs from there.
    folder = os.path.realpath(folder)
    executable = find_executable(
        os.environ.get("PATH", ""), [start, folder], find_repository(folder)
    )
    git = Git(executable, folder, environment())
    git.open()
    run.top = git.top
    top = Path(git.top)
    if args.command == "history" and git.is_shallow():
        raise OmertaError(
            "this repository is a shallow clone, whose history stops at a cut: fetch all of "
            "it (in CI, check out with fetch-depth: 0)"
        )
    settings = _settings(top, args)
    index = git.index()
    sources = envfiles.find(top, settings.patterns, {entry.path for entry in index})
    run.searched.extend(targets(sources, settings))
    if args.command == "check":
        entries = check.select(git, index, args.paths, args.all)
        check.run(git, entries, run.searched, settings.patterns, run.findings)
    elif args.command == "history":
        history.run(git, run.searched, settings.patterns, run.findings)
    else:
        # docker names tracked env files and those of nested repositories too,
        # and a path may hold one of their values (`Dockerfile.<TOKEN>`): they
        # are hidden in its output as the sources' are.
        known = {source.path for source in sources}
        others = [path for path in envfiles.every(top, settings.patterns) if path not in known]
        run.searched.extend(_readable(top, others, settings))
        docker.run(top, settings, run.findings)


def _settings(top: Path, args: argparse.Namespace) -> config.Settings:
    """The settings of a run: its options over the configuration."""
    return config.load(
        top,
        env_files=args.env_files,
        min_chars=args.min_chars,
        ignore=args.ignore,
        encoded=args.encoded,
    )


def _readable(top: Path, paths: list[str], settings: config.Settings) -> list[Target]:
    """The targets of the env files at ``paths``, to hide in what is printed.

    One that cannot be read or parsed, or a swap file, has none.
    """
    found: list[Target] = []
    for path in paths:
        env_file = envfiles.EnvFile(path, top.joinpath(*path.split("/")))
        with contextlib.suppress(OmertaError):
            found.extend(targets([env_file], settings))
    return found


def _explained(failure: OmertaError, given: list[str], run: _Run) -> str:
    """An error as it is printed, with the values of the env files hidden in it.

    argparse may take an argument apart (``-quarterly.json`` as ``-q`` and
    ``-uarterly.json``), and what is left of a value is not found in the
    message: the text is that of the command line read again, with the values
    hidden in each argument first.
    """
    known = [*run.searched, *_known(run)]

    def hide(data: bytes) -> bytes:
        """``data`` with each value replaced, as it is or escaped."""
        return redact(data, known, escaped=True)

    text = failure.describe(hide) if isinstance(failure, GitError) else str(failure)
    if isinstance(failure, (_UsageError, _NoFolderError)):
        args, usage = _read_again([_hidden(each, hide) for each in given])
        if isinstance(failure, _UsageError):
            return _hidden(usage, hide)
        # They are the same folders, unless a value was what made a `-C` of one.
        if len(args.folders) == len(run.args.folders):
            text = f"cannot change to {args.folders[failure.place]}: no such folder"
    return _hidden(f"omerta: {text}\n", hide)


def _known(run: _Run) -> list[Target]:
    """The targets of every env file that can be read, to hide in an error.

    They are those of the repository, tracked ones too, whatever the run had
    read of them, and with its settings, or the defaults where those cannot be
    read. A folder that cannot be listed has none.
    """
    top = run.top
    if top is None:
        folder = os.path.join(os.getcwd(), *run.args.folders)
        top = find_repository(os.path.realpath(folder))
    if top is None:
        return []
    try:
        settings = _settings(Path(top), run.args)
    except OmertaError:
        settings = config.DEFAULTS
    paths = envfiles.every(Path(top), settings.patterns, lenient=True)
    return _readable(Path(top), paths, settings)


def _hidden(text: str, hide: Callable[[bytes], bytes]) -> str:
    """``text``, of arguments and paths, after ``hide``, as text that can be printed."""
    try:
        data = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:  # half of a character, which an argument on Windows can hold
        data = text.encode("utf-8", "backslashreplace")
    return hide(data).decode("utf-8", "backslashreplace")


class _NoFolderError(OmertaError):
    """A ``-C`` folder that does not exist, given by its place among them.

    It is named when the error is printed: ``-Config`` is read as ``-C onfig``.
    """

    def __init__(self, place: int) -> None:
        super().__init__("cannot change to a folder given with -C: no such folder")
        self.place = place


class _UsageError(OmertaError):
    """A command line that cannot be read: argparse's usage and message, not yet printed."""


class _Parser(argparse.ArgumentParser):
    """argparse's parser, whose errors are raised, to be printed with the values hidden.

    It prints the help only where ``-h`` or ``--help`` is an argument of its
    own. argparse reads a ``-h`` inside another argument too, the name of a
    file that starts with ``-`` among them (``-hello.txt``, or ``-qh``), which
    a hook passes where no ``--`` comes before the PATHs: the help would be
    printed, nothing searched, and the hook would pass. There it is a usage
    error.
    """

    help_alone = True
    """Whether ``-h`` or ``--help`` is an argument of its own on the command line."""

    def format_help(self) -> str:
        """The help, or a usage error for a ``-h`` inside another argument."""
        if not self.help_alone:
            self.error(
                "-h is inside another argument: for a PATH that starts with -, put -- before "
                "the PATHs"
            )
        return super().format_help()

    def error(self, message: str) -> NoReturn:
        """Raise the usage and ``message``, as argparse would print them."""
        raise _UsageError(f"{self.format_usage()}{self.prog}: error: {message}\n")


def _asks_for_help(argument: str) -> bool:
    """Whether an argument is ``-h``, ``--help`` or a start of it that argparse accepts."""
    return argument == "-h" or (len(argument) > 2 and "--help".startswith(argument))


def _arguments() -> argparse.Namespace:
    """The arguments of a command line before any is read.

    argparse writes the options that come before the command here as it reads
    them: after a usage error, the ``-C`` folders read before it are known.
    """
    return argparse.Namespace(folders=[], env_files=None, min_chars=None, ignore=[], encoded=None)


def _read_again(given: list[str]) -> tuple[argparse.Namespace, str]:
    """What a command line that cannot be run gives once its values are hidden.

    Returns:
        Its arguments, as far as they are read, and argparse's usage and
        message, which names no argument where the command line can now be read.
    """
    args = _arguments()
    parser, _ = _parser()
    usage = f"{parser.format_usage()}omerta: error: the arguments cannot be read\n"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            _parse(given, args)
    except _UsageError as failure:
        usage = str(failure)
    except SystemExit:  # --help and --version, printed nowhere
        pass
    return args, usage


def _parse(given: list[str], args: argparse.Namespace) -> None:
    """Read the arguments of the command line into ``args``.

    After a ``--``, every argument is a PATH, wherever the options and the
    PATHs before it are.

    Raises:
        _UsageError: The command line cannot be read.
    """
    end = given.index("--") if "--" in given else len(given)
    paths = given[end + 1 :]
    parser, check_parser = _parser(any(_asks_for_help(each) for each in given[:end]))
    # argparse writes a command's options only once it has read them all: the
    # env files are read first, for the error of another option.
    patterns = _Parser(add_help=False)
    patterns.add_argument("--env-file", dest="env_files", action="append", type=_pattern)
    with contextlib.suppress(_UsageError):
        patterns.parse_known_args(given[:end], args)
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


def _parser(help_alone: bool = True) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    """The parser of the command line, and that of ``check``.

    Args:
        help_alone: Whether ``-h`` or ``--help`` is an argument of its own on
            the command line: if not, a ``-h`` that argparse reads is inside
            another argument (:class:`_Parser`).
    """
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
        type=_pattern,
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
    commands.add_parser(
        "docker",
        parents=[common],
        help="find the env files in the build context of each Dockerfile of the working tree",
        description=(
            "Find the env files in the build context of each Dockerfile of the working tree, "
            "whatever git makes of either: those that its .dockerignore, matched as Docker's "
            "BuildKit matches it, does not leave out."
        ),
    )
    for each in (parser, *commands.choices.values()):
        each.help_alone = help_alone
    return parser, found


def _pattern(text: str) -> str:
    """An env file pattern, from the command line.

    One that cannot be read is a usage error, which is printed from the
    command line read again with the values hidden (:func:`_explained`): the
    pattern of ``--env-file=PATTERN`` is a part of its argument, and a value
    that the whole argument holds would not be found in it.
    """
    try:
        Pattern(text)
    except OmertaError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return text


def _positive(text: str) -> int:
    """An integer of at least 1, from the command line."""
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{text} is not an integer of at least 1")
    return number


def _print(text: str) -> bool:
    """Write text to standard output, or an error, which says why not, to standard error.

    Returns:
        Whether nothing failed: a reader that wants no more is no failure.
    """
    failure = _write(sys.stdout, text)
    if failure is not None:
        _write(sys.stderr, f"omerta: standard output cannot be written ({failure.strerror})\n")
    return failure is None


def _write(stream: TextIO | None, text: str) -> OSError | None:
    """Write text to a stream in UTF-8, with ``\\n`` line ends, whatever its encoding.

    A stream that is closed (``omerta history >&-``), which is ``None`` to
    Python, or whose reader has gone (``omerta history | head``) takes nothing
    more: the rest is dropped. After any failure, so is what Python would
    flush into the stream at exit, which would fail again.

    Returns:
        The error, where the text could not be written for another reason.
    """
    if stream is None:
        return None
    buffer = getattr(stream, "buffer", None)
    try:
        if buffer is None:
            stream.write(text)
        else:
            stream.flush()
            buffer.write(text.encode("utf-8"))
            buffer.flush()
    except OSError as error:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())
        os.close(devnull)
        return None if _reader_gone(error) else error
    return None


def _reader_gone(error: OSError) -> bool:
    """Whether a write failed because the reader of its pipe has gone.

    Other platforms raise :class:`BrokenPipeError`. Windows raises it too
    for a reader that goes while omerta writes, but ``EINVAL`` for one that
    went before the write.
    """
    return isinstance(error, BrokenPipeError) or (WINDOWS and error.errno == errno.EINVAL)
