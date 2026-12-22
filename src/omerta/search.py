"""What is searched for, the search itself, and the redaction of what is printed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import hyperscan

from omerta.config import Settings
from omerta.envfiles import EnvFile, read
from omerta.forms import forms
from omerta.output import escape

Member = tuple[int, int, bytes, str]
"""A form: its rank among the target's forms, its value's index, its bytes and its kind."""

Occurrence = tuple[int, int, str]
"""Where a value is first found: the position, the rank of the form there, and its kind."""

# The longest literal Hyperscan takes, in bytes. An encoded form is longer than
# its value: a few thousand characters of JSON pass it once percent-encoded.
LITERAL_LIMIT = 16000

# The bytes of content that Hyperscan is given at once, besides those of an
# occurrence that starts in them. Its binding keeps the length in 32 bits: of
# content of 4 GiB or more, it scans the first `length % 2**32` bytes only,
# without an error.
WINDOW = 2**30


@dataclass(frozen=True)
class Target:
    """A variable of an env file, with the forms of each value it has there."""

    variable: str
    env_file: str
    """The env file's path relative to the root, with ``/``."""

    env_order: int
    """The env file's place in the order of the patterns, then of the paths."""

    members: tuple[Member, ...] = field(repr=False)
    """The forms of each value as UTF-8 bytes, in their order: a form that
    several values share is there for each of them. Never printed."""

    @property
    def forms(self) -> tuple[tuple[bytes, str], ...]:
        """Each form once, with the kind it first has, in their order."""
        kinds: dict[bytes, str] = {}
        for _, _, form, kind in self.members:
            kinds.setdefault(form, kind)
        return tuple(kinds.items())


@dataclass(frozen=True)
class Hit:
    """The first occurrence of a target in some content."""

    position: int
    form: str


def targets(env_files: list[EnvFile], settings: Settings) -> list[Target]:
    """The variables to search for, from the env files in their order.

    Left out are a key without a value, the variables of ``ignore``, and values
    shorter than ``min_chars`` characters. When env files give one variable the
    same value, the first of them has it.

    Raises:
        OmertaError: An env file cannot be read or parsed.
    """
    seen: set[tuple[str, str]] = set()
    values: dict[tuple[int, str], list[str]] = {}
    for order, env_file in enumerate(env_files):
        for variable, value in read(env_file):
            if value is None or variable in settings.ignore or len(value) < settings.min_chars:
                continue
            if (variable, value) not in seen:
                seen.add((variable, value))
                values.setdefault((order, variable), []).append(value)
    found = []
    for (order, variable), each in values.items():
        members: list[Member] = []
        for number, value in enumerate(each):
            for text, kind in forms(
                value, encoded=settings.encoded, min_chars=settings.min_chars
            ).items():
                members.append((len(members), number, text.encode("utf-8"), kind))
        found.append(
            Target(
                variable=variable,
                env_file=env_files[order].path,
                env_order=order,
                members=tuple(members),
            )
        )
    return found


class Matcher:
    """Every form of every target in one Hyperscan database, which one pass over content searches.

    Each form is a literal reported at its first occurrence only, which is all a
    search needs: a form's first end, less its length, is its first position.
    A form that Hyperscan does not take whole, longer than ``LITERAL_LIMIT`` or
    with a NUL, has the start that it takes as its literal (:func:`_literal`):
    content without that start is without the form, and content with it is
    searched for the whole form from there. Content longer than Hyperscan scans
    at once is given to it in windows (``WINDOW``).
    """

    def __init__(self, searched: list[Target]) -> None:
        self._forms: list[bytes] = []
        # For each form, every target that has it: the target's index, the
        # value's index, the form's rank in the target, and its kind.
        self._owners: list[list[tuple[int, int, int, str]]] = []
        # For each literal, the forms that it is or that it starts. The empty
        # one, that of a form that starts with a NUL, is not for Hyperscan: it
        # is where any content starts.
        self._started: dict[bytes, list[int]] = {}
        numbers: dict[bytes, int] = {}
        for index, target in enumerate(searched):
            for rank, value, form, kind in target.members:
                if form not in numbers:
                    numbers[form] = len(self._forms)
                    self._forms.append(form)
                    self._owners.append([])
                    self._started.setdefault(_literal(form), []).append(numbers[form])
                self._owners[numbers[form]].append((index, value, rank, kind))
        self._literals = [literal for literal in self._started if literal]
        self._anywhere = {b"": 0} if b"" in self._started else {}
        self._longest = max(map(len, self._literals), default=0)
        self._database = None
        if self._literals:
            self._database = hyperscan.Database(mode=hyperscan.HS_MODE_BLOCK)
            self._database.compile(
                expressions=self._literals,
                ids=list(range(len(self._literals))),
                elements=len(self._literals),
                flags=[hyperscan.HS_FLAG_SINGLEMATCH] * len(self._literals),
                literal=True,
            )

    def occurrences(self, data: bytes) -> dict[int, dict[int, Occurrence]]:
        """Where each value of each target is first found in ``data``.

        Returns:
            For each target found, by its index: for each of its values found, by
            the value's index, its first occurrence. At one position, the form
            listed first wins.
        """
        found: dict[int, dict[int, Occurrence]] = {}
        for literal, start in self._starts(data).items():
            for form in self._started[literal]:
                whole = self._forms[form]
                # Where the literal is the form's start only, no occurrence of
                # the form comes before the first of its start.
                position = start if whole == literal else data.find(whole, start)
                if position < 0:
                    continue
                for index, value, rank, kind in self._owners[form]:
                    values = found.setdefault(index, {})
                    if value not in values or (position, rank) < values[value][:2]:
                        values[value] = (position, rank, kind)
        return found

    def _starts(self, data: bytes) -> dict[bytes, int]:
        """Where each literal that is in ``data`` first starts: the empty one, at its start."""
        starts = dict(self._anywhere)
        if self._database is None:
            return starts
        window = 0

        def matched(number: int, start: int, end: int, *_: object) -> None:
            """Note where a literal first starts, from where it ends (``start`` is not given)."""
            literal = self._literals[number]
            starts.setdefault(literal, window + end - len(literal))

        # Each window goes on past its end by the longest literal less a byte, so
        # that it holds whole every occurrence that starts in it: a literal's
        # first occurrence is in the first window that has one. A slice that is
        # all of the content, as nearly every one is, is no copy.
        for window in range(0, len(data), WINDOW):
            self._database.scan(
                data[window : window + WINDOW + self._longest - 1], match_event_handler=matched
            )
        return starts

    def search(self, data: bytes) -> dict[int, Hit]:
        """The first occurrence of each target found in ``data``, by its index."""
        return {index: first(values) for index, values in self.occurrences(data).items()}


def _literal(form: bytes) -> bytes:
    """The start of a form that Hyperscan takes as a literal, the whole form for most.

    Its binding cuts a literal at a NUL, and refuses an empty one, which a form
    that starts with a NUL has here.
    """
    return form[:LITERAL_LIMIT].partition(b"\0")[0]


def first(values: dict[int, Occurrence]) -> Hit:
    """The first occurrence of any of the values of a target."""
    position, _, kind = min(values.values())
    return Hit(position, kind)


def line_of(data: bytes, position: int) -> int:
    """The line of a position, counted from 1."""
    return data.count(b"\n", 0, position) + 1


def _written(form: bytes) -> set[bytes]:
    """A form as the text of an error can have it: as it is, and as two quotings write it.

    An error's message quotes a name (:func:`omerta.output.quote`) before the
    values are hidden in it, and those of argparse and tomllib have what they
    name as ``repr`` writes it, where a ``'`` is escaped only beside a ``"``.
    """
    text = form.decode("utf-8")
    shown = repr(f'"{text}')[2:-1]
    return {each.encode() for each in (text, escape(text), shown, shown.replace("\\'", "'"))}


def redact(data: bytes, searched: list[Target], *, escaped: bool = False) -> bytes:
    """``data`` with each occurrence of a form replaced by its variable's name.

    Overlapping occurrences are replaced together, by the names of their
    variables (``<A|B>``), so that no part of a value is left. A value that is
    part of such a name is ``***`` in it. With ``escaped``, for the text of an
    error, a form is found as it is written there too (:func:`_written`).
    """
    return _replaced(
        data,
        _occupied(data, searched, escaped),
        lambda names: b"<%s>" % b"|".join(_masked(name.encode(), searched) for name in names),
    )


def _masked(name: bytes, searched: list[Target]) -> bytes:
    """A variable's name that stands for a value, with no value in it, its own neither."""
    return _replaced(name, _occupied(name, searched), lambda _: b"***")


def _replaced(
    data: bytes, spans: list[tuple[int, int, list[str]]], shown: Callable[[list[str]], bytes]
) -> bytes:
    """``data`` with each span replaced by what its variables are ``shown`` as."""
    pieces = []
    done = 0
    for start, end, names in spans:
        pieces += [data[done:start], shown(names)]
        done = end
    return b"".join(pieces) + data[done:]


def _occupied(
    data: bytes, searched: list[Target], escaped: bool = False
) -> list[tuple[int, int, list[str]]]:
    """Each stretch of ``data`` that values occupy, with the variables that they are of."""
    spans = []
    for target in searched:
        for form, _ in target.forms:
            for each in _written(form) if escaped else (form,):
                start = data.find(each)
                while start >= 0:
                    spans.append((start, start + len(each), target.variable))
                    start = data.find(each, start + 1)
    merged: list[tuple[int, int, list[str]]] = []
    for start, end, variable in sorted(spans):
        if merged and start < merged[-1][1]:
            last_start, last_end, names = merged[-1]
            merged[-1] = (last_start, max(last_end, end), names)
            if variable not in names:
                names.append(variable)
        else:
            merged.append((start, end, [variable]))
    return merged
