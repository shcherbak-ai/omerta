"""A ``.dockerignore``, read and matched as Docker's BuildKit does.

BuildKit's Dockerfile frontend reads the file on the builder, which is Linux,
under Docker Desktop on Windows too (moby/patternmatcher's
``ignorefile.ReadAll``), and compiles its patterns there (patternmatcher's
``New``). The client that sends the build context compiles them again, under
its own platform's path rules, and leaves out what they match, walking the
context folder by folder: each path is matched with the results of its folder
(``MatchesUsingParentResults``, in tonistiigi/fsutil's ``filterFS.Walk``). Each
step is repeated here, as patternmatcher 0.6.1 and fsutil take it.

patternmatcher matches a pattern as a string when it can (whole, by its start
or by its end), and otherwise as a Go regular expression that it builds from
the pattern the first time it matches a path with it. That expression is read
here as Go reads it, Go's escapes and classes too (``\\d``, ``\\b``, ``\\x41``,
``[[:alpha:]]``), which a backslash makes of a letter on Linux and macOS, and
the alternations and repetitions that ``|``, ``{`` and ``}`` make, which
patternmatcher leaves unescaped, and matched as Go matches it, every way to
match at once: Python's ``re``, which tries one way after another, would not
come to an end on some patterns. A pattern that Docker refuses is an error, and
so is one with a Unicode class (``\\pL``), whose characters are not known here,
once it is matched: omerta never guesses what a pattern leaves out.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Callable
from dataclasses import dataclass, replace

from omerta.errors import OmertaError
from omerta.git import WINDOWS

# What Go's strings.TrimSpace removes: the characters of unicode.IsSpace, which,
# unlike Python's str.isspace, leaves out \x1c to \x1f.
GO_SPACES = (
    "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000"
)

# Go's bufio.Scanner, which ReadAll reads lines with, refuses a line of 64 KiB
# or more, and ReadAll the whole file with it. BuildKit's Dockerfile parser
# reads with one too, and stops there (docker.py).
LONGEST_LINE = 64 * 1024 - 1

# The characters that patternmatcher escapes in a regular expression. It means to
# escape `|`, `{` and `}` too, but the table it keeps them in drops every
# character from 64 up, so they reach Go as they are: `a|b` is an alternation,
# and `a{2}` a repetition, as Docker builds show.
_ESCAPED = ".+()$"

# A repetition as Go reads it, without leading zeros; any other `{` is itself.
_REPEAT = re.compile(r"\{(0|[1-9][0-9]*)(?:(,)(0|[1-9][0-9]*)?)?\}")

# The largest count of a repetition that Go takes.
_MOST_REPEATS = 1000

# What makes an exception more than a path for fsutil, short of a trailing `/**`
# or `/*`; and the backslash too, but on Windows, where it separates folders.
_GLOB = "*[]?^"

Ranges = tuple[tuple[int, int], ...]
"""Characters as ranges of code points, each from the first to the last."""

_LAST = 0x10FFFF

# What `.` takes: any character but a line feed.
_ANY: Ranges = ((0, 0x09), (0x0B, _LAST))

# The classes of Go's regular expressions, ASCII only: Perl's (`\d`, `\s`, `\w`,
# and their capitals for the rest), where `\s` leaves out `\v`, unlike Python's,
# and POSIX's (`[[:alpha:]]`, `[[:^alpha:]]` for the rest).
_PERL: dict[str, Ranges] = {
    "d": ((0x30, 0x39),),
    "s": ((0x09, 0x0A), (0x0C, 0x0D), (0x20, 0x20)),
    "w": ((0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A)),
}
_POSIX: dict[str, Ranges] = {
    "alnum": ((0x30, 0x39), (0x41, 0x5A), (0x61, 0x7A)),
    "alpha": ((0x41, 0x5A), (0x61, 0x7A)),
    "ascii": ((0x00, 0x7F),),
    "blank": ((0x09, 0x09), (0x20, 0x20)),
    "cntrl": ((0x00, 0x1F), (0x7F, 0x7F)),
    "digit": ((0x30, 0x39),),
    "graph": ((0x21, 0x7E),),
    "lower": ((0x61, 0x7A),),
    "print": ((0x20, 0x7E),),
    "punct": ((0x21, 0x2F), (0x3A, 0x40), (0x5B, 0x60), (0x7B, 0x7E)),
    "space": ((0x09, 0x0D), (0x20, 0x20)),
    "upper": ((0x41, 0x5A),),
    "word": ((0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A)),
    "xdigit": ((0x30, 0x39), (0x41, 0x46), (0x61, 0x66)),
}

# The one-letter Unicode classes (`\pL`), whose characters omerta does not know.
_UNICODE_LETTERS = "CLMNPSZ"

# The characters of Go's C escapes (`\t`); there is no `\b`, a word boundary.
_C_ESCAPES = {"a": 0x07, "f": 0x0C, "n": 0x0A, "r": 0x0D, "t": 0x09, "v": 0x0B}

# The assertions of Go's regular expressions, outside a class: `^` and `\A` at the
# start, `$` and `\z` at the end, and `\b` and `\B` where a word (`\w`) starts or
# ends, and where none does.
_ASSERTIONS = {"A": "^", "b": "b", "B": "B", "z": "$"}

# What a path has where its name is not Unicode: os.scandir gives a byte that is
# not UTF-8 as a surrogate on Linux and macOS, and an unpaired UTF-16 surrogate
# as itself on Windows. Go's regular expressions read each as U+FFFD.
_UNDECODED = re.compile("[\ud800-\udfff]")


class _RefusedError(Exception):
    """A pattern that Docker refuses."""


class _UnsupportedError(Exception):
    """A pattern that omerta cannot match as Docker does: one with a Unicode class or a BOM."""


@dataclass(frozen=True)
class _Pattern:
    """A pattern as patternmatcher compiles it: its text, without a leading ``!``."""

    text: str
    exclusion: bool
    line: int
    matches: Callable[[str], bool]
    """Whether a path matches it.

    Raises:
        _RefusedError: Go refuses its regular expression, built at the first call.
        _UnsupportedError: Its regular expression has a Unicode class.
    """


class Ignore:
    """The patterns of an ignore file, which leave paths out of a build context.

    Args:
        data: The file's bytes; empty where there is no file.
        name: The file's path, as an error names it.

    Raises:
        OmertaError: A line is not UTF-8 or is longer than Docker reads, or a
            pattern is one that Docker refuses or has a byte order mark inside.
            The error names the file and the line, never the pattern.
    """

    def __init__(self, data: bytes, name: str) -> None:
        self._name = name
        # The client's separator, which its patterns and paths have.
        self._separator = "\\" if WINDOWS else "/"
        self._patterns: list[_Pattern] = []
        for number, text in _read(data, name):
            try:
                pattern = _compiled(text, number)
            except (_RefusedError, _UnsupportedError) as error:
                raise _failure(name, number, error) from None
            if pattern is not None:
                self._patterns.append(pattern)
        # Each exception as fsutil takes it: without a trailing `/**`, then `/*`.
        separator = self._separator
        self._exceptions = [
            pattern.text.removesuffix(f"{separator}**").removesuffix(f"{separator}*")
            for pattern in self._patterns
            if pattern.exclusion
        ]
        glob = _GLOB if WINDOWS else f"{_GLOB}\\"
        self._paths_only = not any(
            char in glob for exception in self._exceptions for char in exception
        )

    def leaves_out(self, path: str) -> bool:
        """Whether the build context leaves out a file: ``path``, from its root, with ``/``.

        Each folder on the way is matched first, with the results of the
        folder above it, as BuildKit walks the context. A folder that is left
        out is not entered where no exception could bring back a path under
        it: when every exception is a path, short of a trailing ``/**`` or
        ``/*``, and none of them starts with the folder's.

        Raises:
            OmertaError: A pattern that the path is matched with is one whose
                regular expression Docker refuses, or one that omerta does not
                match as Docker does.
        """
        parts = path.split("/")
        results: list[bool] | None = None
        for depth in range(1, len(parts)):
            folder = self._separator.join(parts[:depth])
            left_out, results = self._match(folder, results)
            if left_out and self._skips(folder):
                return True
        return self._match(self._separator.join(parts), results)[0]

    def _match(self, path: str, above: list[bool] | None) -> tuple[bool, list[bool]]:
        """Whether a path is left out, and which patterns match it, from those of its folder.

        A pattern that matched the folder matches the path. Another is tried
        only where it could change the outcome: an exclusion once the path is
        left out, any other pattern while it is not.
        """
        left_out = False
        matched = []
        for index, pattern in enumerate(self._patterns):
            match = above is not None and above[index]
            if not match and pattern.exclusion == left_out:
                try:
                    match = pattern.matches(path)
                except (_RefusedError, _UnsupportedError) as error:
                    raise _failure(self._name, pattern.line, error) from None
            matched.append(match)
            if match:
                left_out = not pattern.exclusion
        return left_out, matched

    def _skips(self, folder: str) -> bool:
        """Whether BuildKit leaves a folder that is left out unentered."""
        if not self._paths_only:
            return False
        if not self._exceptions:
            return True
        separator = self._separator
        return not any(
            f"{exception}{separator}".startswith(f"{folder}{separator}")
            for exception in self._exceptions
        )


def _failure(name: str, line: int, error: _RefusedError | _UnsupportedError) -> OmertaError:
    """The error for a pattern at a line of an ignore file, which never shows the pattern."""
    if isinstance(error, _RefusedError):
        return OmertaError(f"{name}, line {line}: Docker refuses this pattern")
    return OmertaError(
        f"{name}, line {line}: omerta cannot match this pattern as Docker does: it has a "
        "Unicode class (such as \\pL) or a byte order mark"
    )


def _read(data: bytes, name: str) -> list[tuple[int, str]]:
    """The patterns of an ignore file, each with its line, as ``ignorefile.ReadAll`` gives them.

    A line that starts with ``#`` is a comment, but not one with a space
    before it. The rest is trimmed and cleaned as a path, under Linux's rules,
    and one leading ``/`` is dropped; a ``!`` stays in front.
    """
    lines = data.split(b"\n")
    if not lines[-1]:
        lines.pop()
    found = []
    for number, raw in enumerate(lines, 1):
        if len(raw) > LONGEST_LINE:
            raise OmertaError(f"{name}, line {number}: Docker refuses a line of 64 KiB or more")
        raw = raw.removesuffix(b"\r")
        if number == 1:
            raw = raw.removeprefix(codecs.BOM_UTF8)
        line = _decode(raw)
        if line is None:
            raise OmertaError(f"{name}, line {number} is not UTF-8 text")
        if line.startswith("#"):
            continue
        pattern = line.strip(GO_SPACES)
        if not pattern:
            continue
        exception = pattern.startswith("!")
        if exception:
            pattern = pattern[1:].strip(GO_SPACES)
        if pattern:
            pattern = _clean(pattern)
            if len(pattern) > 1 and pattern.startswith("/"):
                pattern = pattern[1:]
        found.append((number, f"!{pattern}" if exception else pattern))
    return found


def _decode(raw: bytes) -> str | None:
    """The text of a line, or ``None`` where it is not UTF-8."""
    # The caller raises its error outside of the handler, so that the decoding
    # error, which holds the bytes in question, is not its context.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _clean(path: str) -> str:
    """A path as Go's ``path.Clean`` makes it.

    Empty and ``.`` parts go, a ``..`` takes the part before it away, or
    stays at the start of a relative path, and a trailing ``/`` goes; an empty
    path is ``.``.
    """
    rooted = path.startswith("/")
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not rooted:
                parts.append(part)
            continue
        parts.append(part)
    cleaned = "/".join(parts)
    return f"/{cleaned}" if rooted else cleaned or "."


def _clean_here(path: str) -> str:
    """A path as Go's ``filepath.Clean`` makes it on this platform."""
    if not WINDOWS:
        return _clean(path)
    # Go counts bytes, not characters. A lone surrogate is in a file's name only.
    cleaned = _clean_on_windows(path.encode("utf-8", "surrogatepass"))
    return cleaned.decode("utf-8", "surrogatepass")


def _clean_on_windows(path: bytes) -> bytes:
    """A path as Go's ``filepath.Clean`` makes it on Windows, step by step.

    ``/`` and ``\\`` both separate folders, and the result has ``\\``; a drive
    or a network share (:func:`_volume`) stays at the start. A first part with
    a ``:`` in it gets ``.\\`` in front, so that it is not taken for a drive,
    but only where Go wrote the result in a buffer of its own, from the first
    byte that differs from the path's on (a ``/`` made ``\\``, a ``..``
    resolved), not where cleaning left the path as it was or only cut it
    short. So ``!.env.[[:digit:]]`` stays an exception, and
    ``![[:digit:]]/.env`` turns into ``.\\![[:digit:]]\\.env``, which is none.
    And Go looks for the ``:`` in the whole buffer, past the end of the result
    too, where the bytes of a part that a ``..`` took away are left over:
    ``.\\[[:alpha:]]\\..\\.env`` turns into ``.\\.env``, not ``.env``. Docker's
    Windows client shows each. A pattern with ``.\\`` in front matches no path
    of a build context, unless a ``|`` in it starts another alternative.
    """
    end = _volume(path)
    volume, rest = path[:end], path[end:]
    if not rest:
        share = end > 1 and path[0] in _SEPARATORS and path[1] in _SEPARATORS
        return path.replace(b"/", b"\\") if share else path + b"."
    buffer: bytearray | None = None
    size = 0

    def write(text: bytes) -> None:
        """Add to the result: in the path itself for as long as it says the same."""
        nonlocal buffer, size
        if buffer is None and rest[size : size + len(text)] != text:
            buffer = bytearray(len(rest))
            buffer[:size] = rest[:size]
        if buffer is not None:
            buffer[size : size + len(text)] = text
        size += len(text)

    rooted = rest[0] in _SEPARATORS
    if rooted:
        write(b"\\")
    starts: list[int] = []
    for part in rest.replace(b"/", b"\\").split(b"\\"):
        if part in (b"", b"."):
            continue
        if part != b"..":
            starts.append(size)
        elif starts:
            size = starts.pop()
            continue
        elif rooted:
            continue
        write(part if size == rooted else b"\\" + part)
    if not size:
        write(b".")
    if buffer is None:
        cleaned = rest[:size]
    else:
        cleaned = bytes(buffer[:size])
        first = re.search(rb"[\\:]", buffer)
        if not volume and first is not None and first[0] == b":":
            cleaned = b".\\" + cleaned
        elif not volume and buffer.startswith(b"\\??"):
            # Not taken for a device's path (`\??\C:\x`) either.
            cleaned = b"\\." + cleaned
    return volume.replace(b"/", b"\\") + cleaned


# What separates folders on Windows.
_SEPARATORS = b"/\\"


def _volume(path: bytes) -> int:
    """How long the drive or the network share at a path's start is, as Go's ``VolumeName`` has it.

    Any byte before a ``:`` makes a drive, not a letter only: the pattern
    ``[:alpha:]/.env`` is ``alpha:]\\.env`` on the drive ``[:``, as Docker's
    Windows client shows.
    """
    if path[1:2] == b":":
        return 2
    path = path.replace(b"/", b"\\").upper()
    if re.match(rb"\\\\\.\\UNC(?:\\|\Z)", path):
        start = 8
    elif re.match(rb"\\(?:\\[.?]|\?\?)(?:\\|\Z)", path):
        end = path.find(b"\\", 4)
        return len(path) if end < 0 else end
    elif path.startswith(b"\\\\"):
        start = 2
    else:
        return 0
    # The server and its share.
    server = path.find(b"\\", start)
    share = path.find(b"\\", server + 1) if server >= 0 else -1
    return len(path) if share < 0 else share


def sends(path: str) -> bool:
    """Whether Docker's client sends a file that BuildKit asks for by its path.

    BuildKit asks for a Dockerfile, an ignore file and what their links lead
    to with patterns (fsutil's ``FollowPaths``), so that a name with glob
    characters arrives only where, read as a pattern, it matches itself:
    ``r[1]`` matches ``r1`` alone, while ``r*`` matches ``r*`` too, and one
    that starts with ``!`` or a space is another pattern.

    Args:
        path: The file, or the link, from the folder that BuildKit reads, with ``/``.
    """
    separator = "\\" if WINDOWS else "/"
    text = _clean_here(path.strip(GO_SPACES))
    try:
        _check(text, escapes=not WINDOWS)
        matches = _compile(text, separator)
        return not text.startswith("!") and matches(path.replace("/", separator))
    except (_RefusedError, _UnsupportedError):
        return False


def _compiled(text: str, line: int) -> _Pattern | None:
    """A pattern as patternmatcher's ``New`` compiles it, or ``None`` where it is blank.

    On Windows, the builder compiles it first, under Linux's rules, and
    refuses what they refuse, such as a trailing ``\\``.

    Raises:
        _RefusedError: Docker refuses the pattern.
        _UnsupportedError: It has a byte order mark, which Go reads one way when it
            compares the pattern as a string and another in a regular
            expression.
    """
    text = text.strip(GO_SPACES)
    if not text:
        return None
    if WINDOWS:
        on_builder = _clean(text)
        if on_builder == "!":
            raise _RefusedError
        _check(on_builder.removeprefix("!"), escapes=True)
    text = _clean_here(text)
    exclusion = text.startswith("!")
    if exclusion:
        if text == "!":
            raise _RefusedError
        text = text[1:]
    if "\ufeff" in text:
        raise _UnsupportedError
    _check(text, escapes=not WINDOWS)
    return _Pattern(text, exclusion, line, _compile(text, "\\" if WINDOWS else "/"))


def _check(pattern: str, *, escapes: bool) -> None:
    """Check a pattern as patternmatcher does, with Go's ``filepath.Match(pattern, ".")``.

    Go checks each part of the pattern between two stars as it matches it to
    ``.``, and stops at the first that does not match: the parts after it go
    unchecked here, and are checked when the regular expression is built. A
    backslash escapes the character after it, but on Windows, where it is a
    separator (``escapes`` false).

    Raises:
        _RefusedError: A part that is checked is malformed: a ``[`` without its
            ``]``, a class that is empty or starts or ends with ``-``, or an
            escaping ``\\`` at its end.
    """
    name = "."
    while pattern:
        star, chunk, pattern = _scan_chunk(pattern, escapes)
        if star and not chunk:
            return
        rest = _match_chunk(chunk, name, escapes)
        if rest is None or (rest and not pattern):
            return
        name = rest


def _scan_chunk(pattern: str, escapes: bool) -> tuple[bool, str, str]:
    """The next part of a pattern: whether stars come before it, the part, and the rest."""
    star = False
    while pattern.startswith("*"):
        pattern = pattern[1:]
        star = True
    in_class = False
    position = 0
    while position < len(pattern):
        char = pattern[position]
        if char == "\\" and escapes and position + 1 < len(pattern):
            position += 1
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "*" and not in_class:
            return star, pattern[:position], pattern[position:]
        position += 1
    return star, pattern, ""


def _match_chunk(chunk: str, name: str, escapes: bool) -> str | None:
    """What is left of ``name`` after the part matches its start, or ``None``.

    The whole part is read, whether or not it matches.

    Raises:
        _RefusedError: The part is malformed.
    """
    failed = False
    while chunk:
        failed = failed or not name
        char = chunk[0]
        if char == "[":
            current = "\0"
            if not failed:
                current, name = name[0], name[1:]
            chunk = chunk[1:]
            negated = chunk.startswith("^")
            if negated:
                chunk = chunk[1:]
            match = False
            ranges = 0
            while not (chunk.startswith("]") and ranges):
                low, chunk = _class_end(chunk, escapes)
                high = low
                if chunk[0] == "-":
                    high, chunk = _class_end(chunk[1:], escapes)
                match = match or low <= current <= high
                ranges += 1
            chunk = chunk[1:]
            failed = failed or match == negated
        elif char == "?":
            # A separator, which `?` does not match, is never in ".".
            if not failed:
                name = name[1:]
            chunk = chunk[1:]
        else:
            if char == "\\" and escapes:
                chunk = chunk[1:]
                if not chunk:
                    raise _RefusedError
            if not failed:
                failed = chunk[0] != name[0]
                name = name[1:]
            chunk = chunk[1:]
    return None if failed else name


def _class_end(chunk: str, escapes: bool) -> tuple[str, str]:
    """A character of a class, unescaped, and the rest of the part after it.

    Raises:
        _RefusedError: The class ends here, or the character is ``-`` or ``]``.
    """
    if not chunk or chunk[0] in "-]":
        raise _RefusedError
    if chunk[0] == "\\" and escapes:
        chunk = chunk[1:]
        if not chunk:
            raise _RefusedError
    if len(chunk) == 1:
        raise _RefusedError
    return chunk[0], chunk[1:]


def _compile(text: str, separator: str) -> Callable[[str], bool]:
    """How a pattern matches a path, as patternmatcher's ``compile`` decides it.

    A pattern without ``*``, ``?``, ``[``, ``]`` or an escape matches a path
    equal to it; one that ends in ``**`` and has none of these before it, a
    path that starts with what comes before; one that starts with ``**`` and
    has none of these after it, a path that ends with what comes after, or
    equals it without the separator in front. Any other is a regular
    expression: ``*`` and ``?`` within a folder, ``**`` across folders. As Go
    does, it is built the first time it matches a path, and so are its errors.
    On Windows, where ``separator`` is ``\\``, a backslash is a separator,
    never an escape.
    """
    # The separator in a regular expression.
    written = "\\\\" if separator == "\\" else separator
    regex = "^"
    kind = "exact"
    position = 0
    while position < len(text):
        first = position == 0
        char = text[position]
        position += 1
        if char == "*":
            if text.startswith("*", position):
                position += 1
                if text.startswith(separator, position):
                    position += 1
                if position == len(text):
                    if kind == "exact":
                        kind = "prefix"
                    else:
                        regex += ".*"
                        kind = "regex"
                else:
                    regex += f"(.*{written})?"
                    kind = "regex"
                if first:
                    kind = "suffix"
            else:
                regex += f"[^{written}]*"
                kind = "regex"
        elif char == "?":
            regex += f"[^{written}]"
            kind = "regex"
        elif char in _ESCAPED:
            regex += f"\\{char}"
        elif char == "\\" and separator == "\\":
            regex += written
        elif char == "\\":
            if position < len(text):
                regex += f"\\{text[position]}"
                position += 1
                kind = "regex"
            else:
                regex += "\\"
        elif char in "[]":
            regex += char
            kind = "regex"
        else:
            regex += char
    if kind == "exact":
        return lambda path: path == text
    if kind == "prefix":
        start = text[:-2]
        return lambda path: path.startswith(start)
    if kind == "suffix":
        end = text[2:]
        return lambda path: path.endswith(end) or (end.startswith(separator) and path == end[1:])
    built: list[list[_Step]] = []

    def matches(path: str) -> bool:
        """Whether the regular expression, built at the first call, matches a path."""
        if not built:
            built.extend(_alternatives(f"{regex}$"))
        path = _UNDECODED.sub("\ufffd", path)
        return any(_found(steps, path) for steps in built)

    return matches


@dataclass(frozen=True)
class _Step:
    """A step of a regular expression: some characters, an assertion or a fork."""

    ranges: Ranges = ()
    """The characters it takes, one after another; none for an assertion or a fork."""

    least: int = 1
    last: int = 1
    endless: bool = False
    """How many of them it takes: from ``least`` to ``last``, or, where it is
    endless, any number from ``least`` on, of which ``last`` is one."""

    assertion: str = ""
    """What holds where it is, ``^``, ``$``, ``b`` or ``B``, for an assertion."""

    forks: tuple[int, ...] = ()
    """The steps that a fork goes on to, counted from its own."""


def _found(steps: list[_Step], path: str) -> bool:
    """Whether a regular expression, or one of its alternatives, matches somewhere in a path.

    As Go's own matcher does, it follows every way to match at once, a
    character at a time, so that the time it takes is bounded by the length of
    the steps times that of the path, whatever the pattern: Python's ``re``
    tries one way after another, which ``*a*a*a*a*b`` and a name of sixty
    ``a`` have no end of. A step that takes several characters is held once,
    with the numbers of them that it can have taken so far.
    """
    anchored = bool(steps) and steps[0].assertion == "^"
    held: dict[int, int] = {}
    for position in range(len(path) + 1):
        # The steps reached here, each with the numbers of characters that it
        # has taken on the ways to here, as the bits of an integer.
        reached: dict[int, int] = {}
        pending = [] if anchored and position else [0]
        if held:
            code = ord(path[position - 1])
            for index, taken in held.items():
                step = steps[index]
                for low, high in step.ranges:
                    if low <= code <= high:
                        break
                else:
                    continue
                taken <<= 1
                if taken >> (step.last + 1):
                    # Past the most that it takes, or as good as the last.
                    taken &= (2 << step.last) - 1
                    if step.endless:
                        taken |= 1 << step.last
                if taken:
                    reached[index] = taken
                if taken >> step.least:
                    pending.append(index + 1)
        while pending:
            index = pending.pop()
            if index == len(steps):
                return True
            taken = reached.get(index, 0)
            if taken & 1:
                continue
            reached[index] = taken | 1
            step = steps[index]
            if step.forks:
                pending.extend(index + fork for fork in step.forks)
            elif not step.least or (step.assertion and _holds(step.assertion, path, position)):
                pending.append(index + 1)
        if not reached:
            return False
        held = reached
    return False


def _holds(assertion: str, path: str, position: int) -> bool:
    """Whether an assertion holds between two characters of a path, or at an end."""
    if assertion == "^":
        return position == 0
    if assertion == "$":
        return position == len(path)
    words = [
        0 <= at < len(path) and any(low <= ord(path[at]) <= high for low, high in _PERL["w"])
        for at in (position - 1, position)
    ]
    return (words[0] != words[1]) == (assertion == "b")


def _alternatives(source: str) -> list[list[_Step]]:
    """A regular expression of patternmatcher's, read as Go reads it: its alternatives, as steps.

    Outside a class, it has anchors (``^``, and ``$`` at its end), ``.``, the
    group ``(.*/)?``, the only one, alternations and repetitions, classes, and
    escapes; any other character stands for itself. A repetition (``*``, or
    ``{2}``, ``{2,}``, ``{2,5}``) applies to the item before it. As in Go, one
    with no item before it, or right after another, is an error, while an
    empty ``\\Q\\E`` between two lets the second repeat the first.

    Raises:
        _RefusedError: Go refuses it.
        _UnsupportedError: It has a Unicode class (``\\pL``).
    """
    steps: list[_Step] = []
    alternatives = [steps]
    # Where the last item starts, and how often its repetitions repeat it.
    item, copies = -1, 1
    after_repeat = False
    position = 0
    while position < len(source):
        char = source[position]
        repeat = _repeat(source, position)
        if repeat is not None:
            least, most, position = repeat
            if after_repeat or item < 0:
                raise _RefusedError
            if char == "{":
                copies = _copies(copies, least, most)
            steps[item:] = _repeated(steps[item:], least, most)
            after_repeat = True
            continue
        after_repeat = False
        if char == "|":
            steps = []
            alternatives.append(steps)
            item, position = -1, position + 1
            continue
        if char == "(":
            # patternmatcher's `(.*/)?`: any folders, or none.
            end = source.index(")?", position)
            separator = ord(source[end - 1])
            items = [
                [_Step(forks=(1, 3)), _Step(_ANY, 0, 1, True), _Step(((separator, separator),))]
            ]
            position, after_repeat = end + 2, True
        elif char == "\\":
            items, position = _escape(source, position)
        elif char == "[":
            ranges, position = _class(source, position + 1)
            items = [[_Step(ranges)]]
        else:
            if char in "^$":
                step = _Step(assertion=char)
            else:
                step = _Step(_ANY if char == "." else ((ord(char), ord(char)),))
            items, position = [[step]], position + 1
        for found in items:
            item, copies = len(steps), 1
            steps.extend(found)
    return alternatives


def _repeat(source: str, position: int) -> tuple[int, int | None, int] | None:
    """A repetition at a position: its least and its most, and where it ends; ``None`` for none.

    Raises:
        _RefusedError: Its counts are over 1000, or the second is the smaller.
    """
    char = source[position]
    if char == "*":
        return 0, None, position + 1
    match = _REPEAT.match(source, position) if char == "{" else None
    if match is None:
        return None
    least = int(match[1])
    most = least if match[2] is None else None if match[3] is None else int(match[3])
    if least > _MOST_REPEATS or (most is not None and not least <= most <= _MOST_REPEATS):
        raise _RefusedError
    return least, most, match.end()


def _copies(copies: int, least: int, most: int | None) -> int:
    """How many copies of an item a repetition in braces makes, given those it already has.

    Raises:
        _RefusedError: They are over 1000, which Go refuses.
    """
    if most == 0:
        return 1
    copies *= (least if most is None else most) or 1
    if copies > _MOST_REPEATS:
        raise _RefusedError
    return copies


def _repeated(steps: list[_Step], least: int, most: int | None) -> list[_Step]:
    """The steps of an item, repeated."""
    if len(steps) == 1:
        step = steps[0]
        if step.assertion:
            # It takes no character: it holds as often as it is asked, or need not.
            return steps if least else []
        if step.least == step.last == 1 and not step.endless:
            last = max(least, 1) if most is None else most
            return [replace(step, least=least, last=last, endless=most is None)]
    size = len(steps) + 1
    if most is None:
        # A copy that can be passed over, and that leads back to where it starts.
        return steps * least + [_Step(forks=(1, size + 1)), *steps, _Step(forks=(-size,))]
    repeated = steps * least
    for left in range(most - least, 0, -1):
        repeated += [_Step(forks=(1, left * size)), *steps]
    return repeated


def _escape(source: str, position: int) -> tuple[list[list[_Step]], int]:
    """An escape of a Go regular expression, outside a class, as items, and where it ends.

    As Go reads it: an assertion (``\\A``, ``\\b``, ``\\B``, ``\\z``), literal
    characters up to ``\\E`` or the end (``\\Q``), each an item, so that a
    repetition after them repeats the last, a Unicode class, a Perl class
    (``\\d``, ``\\s``, ``\\w`` and their capitals), or one character.

    Raises:
        _RefusedError: Go refuses the escape.
        _UnsupportedError: It is a Unicode class.
    """
    letter = source[position + 1]
    if letter in _ASSERTIONS:
        return [[_Step(assertion=_ASSERTIONS[letter])]], position + 2
    if letter == "Q":
        end = source.find("\\E", position + 2)
        stop = len(source) if end < 0 else end
        literals = [[_Step(((ord(char), ord(char)),))] for char in source[position + 2 : stop]]
        return literals, len(source) if end < 0 else end + 2
    group = _group(source, position)
    if group is not None:
        return [[_Step(group[0])]], group[1]
    code, position = _escape_code(source, position)
    return [[_Step(((code, code),))]], position


def _class(source: str, position: int) -> tuple[Ranges, int]:
    """A class of a Go regular expression, from after its ``[``, and where it ends.

    As Go reads it: a ``^`` first negates it, a ``]`` first stands for itself,
    a POSIX class (``[:alpha:]``), a Unicode or a Perl class is a set of its
    own, a ``-`` between two characters makes a range, and anywhere else
    stands for itself.

    Raises:
        _RefusedError: The class has no ``]``, a range ends before it starts,
            or Go refuses a class or an escape in it.
        _UnsupportedError: It has a Unicode class.
    """
    negated = source.startswith("^", position)
    if negated:
        position += 1
    ranges: list[tuple[int, int]] = []
    first = True
    while True:
        if position == len(source):
            raise _RefusedError
        if source[position] == "]" and not first:
            break
        first = False
        end = source.find(":]", position + 2) if source.startswith("[:", position) else -1
        if end >= 0 and len(source) - position > 2:
            ranges.extend(_posix(source[position : end + 2]))
            position = end + 2
            continue
        group = _group(source, position) if source[position] == "\\" else None
        if group is not None:
            ranges.extend(group[0])
            position = group[1]
            continue
        low, position = _class_character(source, position)
        high = low
        if source.startswith("-", position) and source[position + 1 : position + 2] not in (
            "",
            "]",
        ):
            high, position = _class_character(source, position + 1)
            if high < low:
                raise _RefusedError
        ranges.append((low, high))
    return (_complement(tuple(ranges)) if negated else tuple(ranges)), position + 1


def _class_character(source: str, position: int) -> tuple[int, int]:
    """A character of a class, as its code point, and where the next one starts.

    Raises:
        _RefusedError: Go refuses its escape.
    """
    if source[position] == "\\":
        return _escape_code(source, position)
    return ord(source[position]), position + 1


def _posix(name: str) -> Ranges:
    """The characters of a POSIX class, such as ``[:alpha:]``, or of its negation ``[:^alpha:]``.

    Raises:
        _RefusedError: Go knows no class of that name.
    """
    inner = name[2:-2]
    negated = inner.startswith("^")
    ranges = _POSIX.get(inner[1:] if negated else inner)
    if ranges is None:
        raise _RefusedError
    return _complement(ranges) if negated else ranges


def _group(source: str, position: int) -> tuple[Ranges, int] | None:
    """A Perl class at a backslash, with where it ends; ``None`` for another escape.

    Raises:
        _RefusedError: It is ``\\p`` or ``\\P`` with a name that Go refuses.
        _UnsupportedError: It is a Unicode class.
    """
    letter = source[position + 1]
    if letter in "pP":
        # The name is one letter, or in braces, and may start with "^"; Go
        # refuses one that it has no class of.
        if source[position + 2] == "{":
            end = source.find("}", position)
            if end < 0 or not source[position + 3 : end].removeprefix("^"):
                raise _RefusedError
        elif source[position + 2] not in _UNICODE_LETTERS:
            raise _RefusedError
        raise _UnsupportedError
    ranges = _PERL.get(letter.lower())
    if ranges is None:
        return None
    return (ranges if letter.islower() else _complement(ranges)), position + 2


def _escape_code(source: str, position: int) -> tuple[int, int]:
    """The character of a one-character escape at a backslash, and where it ends.

    As Go's ``parseEscape`` reads it: a punctuation character stands for
    itself; up to three octal digits, the first ``0`` unless a second follows;
    ``\\x`` and two hexadecimal digits, or one or more in braces (``\\x{41}``);
    or a C escape (``\\t``).

    Raises:
        _RefusedError: Go refuses the escape: a non-ASCII character, a letter
            or digit that makes none of these, or a lone ``\\1`` to ``\\7``.
    """
    char = source[position + 1]
    rest = position + 2
    if char.isascii() and not char.isalnum():
        return ord(char), rest
    if char in "01234567":
        if char != "0" and not _octal(source, rest):
            raise _RefusedError
        code = int(char)
        for _ in range(2):
            if not _octal(source, rest):
                break
            code = code * 8 + int(source[rest])
            rest += 1
        return code, rest
    if char == "x":
        braced = source.startswith("{", rest)
        end = source.find("}", rest) if braced else rest + 2
        digits = source[rest + 1 : end] if braced else source[rest:end]
        if end < 0 or len(digits) < (1 if braced else 2):
            raise _RefusedError
        if any(digit not in "0123456789abcdefABCDEF" for digit in digits):
            raise _RefusedError
        code = int(digits, 16)
        if code > _LAST:
            raise _RefusedError
        return code, end + 1 if braced else end
    if char in _C_ESCAPES:
        return _C_ESCAPES[char], rest
    raise _RefusedError


def _octal(source: str, position: int) -> bool:
    """Whether an octal digit is at a position."""
    return position < len(source) and source[position] in "01234567"


def _complement(ranges: Ranges) -> Ranges:
    """Every character that is in none of the ranges."""
    out = []
    start = 0
    for low, high in sorted(ranges):
        if low > start:
            out.append((start, low - 1))
        start = max(start, high + 1)
    out.append((start, _LAST))
    return tuple(out)
