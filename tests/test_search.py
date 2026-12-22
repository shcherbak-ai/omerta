"""What is searched for, and the search."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest import mock

import hyperscan
import pytest
from hypothesis import given
from hypothesis import strategies as st

from omerta import config, search
from omerta.envfiles import EnvFile
from omerta.output import escape, quote
from omerta.search import LITERAL_LIMIT, Hit, Matcher, Target, line_of, redact, targets

_KEY = "sk-test-0123456789abcdef"
_OTHER = "sk-other-fedcba9876543210"


def _env(tmp_path: Path, name: str, text: str) -> EnvFile:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return EnvFile(name, path)


def test_targets_leave_out_short_ignored_and_missing_values(tmp_path: Path):
    env = _env(
        tmp_path,
        ".env",
        f"KEY={_KEY}\nSHORT=1234567\nEIGHT=12345678\nHOST=db.example.com\nNONE\nEMPTY=\n",
    )
    settings = config.Settings(patterns=(), min_chars=8, ignore=frozenset({"HOST"}), encoded=False)
    found = targets([env], settings)
    assert [(t.variable, t.env_file, t.env_order) for t in found] == [
        ("KEY", ".env", 0),
        ("EIGHT", ".env", 0),
    ]
    assert found[0].forms == ((_KEY.encode(), "plain"),)


def test_a_value_given_in_two_env_files_is_searched_for_with_the_first(tmp_path: Path):
    first = _env(tmp_path, ".env", f"KEY={_KEY}\n")
    second = _env(tmp_path, ".env.local", f"KEY={_KEY}\nKEY={_OTHER}\nKEY={_OTHER}\n")
    settings = config.Settings(patterns=(), min_chars=8, ignore=frozenset(), encoded=False)
    found = targets([first, second], settings)
    assert [(t.variable, t.env_file, t.forms) for t in found] == [
        ("KEY", ".env", ((_KEY.encode(), "plain"),)),
        ("KEY", ".env.local", ((_OTHER.encode(), "plain"),)),
    ]


def test_the_values_of_a_key_given_twice_are_both_searched_for(tmp_path: Path):
    env = _env(tmp_path, ".env", f"KEY={_KEY}\nKEY={_OTHER}\n")
    settings = config.Settings(patterns=(), min_chars=8, ignore=frozenset(), encoded=False)
    (target,) = targets([env], settings)
    assert target.forms == ((_KEY.encode(), "plain"), (_OTHER.encode(), "plain"))


def test_a_form_that_two_values_share_counts_for_each_and_is_one_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _env(tmp_path, ".env", "URL=https://res.example.com/\nURL=https://res.example.com\n")
    settings = config.Settings(patterns=(), min_chars=8, ignore=frozenset(), encoded=False)
    (target,) = targets([env], settings)
    slash, bare = b"https://res.example.com/", b"https://res.example.com"
    assert target.members == ((0, 0, slash, "plain"), (1, 0, bare, "plain"), (2, 1, bare, "plain"))
    assert target.forms == ((slash, "plain"), (bare, "plain"))
    compiled = []

    class Database(hyperscan.Database):
        def compile(self, expressions: list[bytes], **options: Any) -> None:
            compiled.extend(expressions)
            super().compile(expressions=expressions, **options)

    monkeypatch.setattr(hyperscan, "Database", Database)
    matcher = Matcher([target])
    assert compiled == [slash, bare]
    assert matcher.occurrences(b"see " + bare) == {0: {0: (4, 1, "plain"), 1: (4, 2, "plain")}}
    # The kind that is reported is that of the first of them.
    assert matcher.search(b"see " + bare) == {0: Hit(4, "plain")}


def _target(*forms: tuple[bytes, str], variable: str = "KEY", value: int = 0) -> Target:
    """A target whose forms all belong to one of its values."""
    members = tuple((rank, value, form, kind) for rank, (form, kind) in enumerate(forms))
    return Target(variable, ".env", 0, members)


def test_search_finds_the_first_occurrence_of_any_form():
    data = b"one\ntwo c2stdGVzdC0 three\nsk-test-0123456789abcdef"
    plain = _target((_KEY.encode(), "plain"), (b"c2stdGVzdC0", "base64"))
    missing = _target((b"absent-value", "plain"))
    assert Matcher([missing, plain]).search(data) == {1: Hit(8, "base64")}
    assert line_of(data, 8) == 2
    assert line_of(data, 0) == 1


def test_at_one_position_the_form_listed_first_wins():
    data = b"https://res.example.com/v1"
    target = _target((b"https://res.example.com", "plain"), (b"https://res", "plain"))
    assert Matcher([target]).search(data) == {0: Hit(0, "plain")}
    target = _target((b"https://res", "url"), (b"https://res.example.com", "plain"))
    assert Matcher([target]).search(data) == {0: Hit(0, "url")}


def test_a_form_that_two_targets_have_is_found_for_both():
    shared = b"sk-shared-0123456789"
    first = _target((shared, "plain"), variable="A")
    second = _target((b"unrelated-value", "plain"), (shared, "plain"), variable="B")
    assert Matcher([first, second]).search(b"x " + shared) == {
        0: Hit(2, "plain"),
        1: Hit(2, "plain"),
    }


def test_each_value_of_a_target_is_found_on_its_own():
    members = ((0, 0, _KEY.encode(), "plain"), (1, 1, _OTHER.encode(), "plain"))
    target = Target("KEY", ".env", 0, members)
    data = f"{_OTHER} {_KEY} {_OTHER}".encode()
    assert Matcher([target]).occurrences(data) == {
        0: {0: (len(_OTHER) + 1, 0, "plain"), 1: (0, 1, "plain")}
    }


def test_a_form_longer_than_hyperscan_takes_is_searched_for_whole():
    # Hyperscan has the first 16,000 bytes of each: one literal for the three.
    start = b"0123456789abcdef" * (LITERAL_LIMIT // 16)
    assert len(start) == LITERAL_LIMIT
    one, two = start + b"-one", start + b"-two"
    matcher = Matcher(
        [
            _target((one, "url"), variable="A"),
            _target((two, "json"), variable="B"),
            _target((start, "plain"), variable="C"),
        ]
    )
    # The start of a form is not the form.
    assert matcher.search(b"x" + start + b"-on") == {2: Hit(1, "plain")}
    # A form is found where it is whole, after an earlier occurrence of its start.
    assert matcher.search(b"x" + start + b"\n" + one + b"\n" + two) == {
        0: Hit(len(start) + 2, "url"),
        1: Hit(2 * len(start) + 7, "json"),
        2: Hit(1, "plain"),
    }


def test_content_longer_than_hyperscan_scans_at_once_is_searched_whole(
    monkeypatch: pytest.MonkeyPatch,
):
    # Hyperscan's binding keeps a length in 32 bits: a window, with the longest
    # literal that can start at its end, must stay below them.
    assert search.WINDOW + LITERAL_LIMIT < 2**32
    key = _KEY.encode()
    matcher = Matcher([_target((b"0123", "url"), (key, "plain"))])
    monkeypatch.setattr(search, "WINDOW", 10)
    # Whole in a window, across the end of one or of several, at the very end,
    # and with an earlier occurrence in the window before.
    for start in range(45):
        assert matcher.search(bytes(start) + key) == {0: Hit(start, "plain")}
        assert matcher.search(bytes(start) + key + key) == {0: Hit(start, "plain")}
    assert matcher.search(bytes(45) + key[:-1]) == {0: Hit(53, "url")}


def test_a_form_with_a_nul_is_searched_for_whole():
    # Hyperscan's binding cuts a literal at its first NUL, and refuses an empty one.
    inside, ahead = b"abc\0defghijkl", b"\0s\0k\0-\0t"
    searched = [
        _target((inside, "plain"), variable="A"),
        _target((ahead, "plain"), variable="B"),
        _target((b"abc", "plain"), variable="C"),
    ]
    matcher = Matcher(searched)
    # The part before the NUL is not the form.
    assert matcher.search(b"one\ntwo\nthe abc of things\n") == {2: Hit(12, "plain")}
    assert matcher.search(b"abc abc\0defghijkl" + ahead) == {
        0: Hit(4, "plain"),
        1: Hit(17, "plain"),
        2: Hit(0, "plain"),
    }
    # With no literal at all, there is still the search of the whole form.
    alone = Matcher([searched[1]])
    assert alone.search(b"s\0k" + ahead) == {0: Hit(3, "plain")}
    assert alone.search(b"sk-t") == {}


def test_with_nothing_to_search_for_nothing_is_found():
    assert Matcher([]).search(b"anything at all") == {}
    assert Matcher([_target((b"absent-value", "plain"))]).search(b"") == {}


def test_redact_replaces_each_occurrence_by_the_variable_name():
    target = _target((b"secret", "plain"), (b"secret-long", "plain"), variable="API_KEY")
    assert redact(b"x secret-long y secret", [target]) == b"x <API_KEY> y <API_KEY>"
    assert redact(b"nothing here", [target]) == b"nothing here"


def test_redact_leaves_no_part_of_overlapping_values():
    first = _target((b"abcdefgh12345678", "plain"), variable="A")
    second = _target((b"12345678zyxwvuts", "plain"), variable="B")
    third = _target((b"zyxw", "plain"), variable="C")
    assert redact(b"<abcdefgh12345678zyxwvuts>", [first, second, third]) == b"<<A|B|C>>"
    assert redact(b"abcdefgh12345678 zyxw", [first, third]) == b"<A> <C>"


def test_a_name_that_stands_for_a_value_shows_no_value_that_it_has():
    service = _target((b"PAYMENTS_API", "plain"), variable="SERVICE")
    token = _target((b"tok-0123456789", "plain"), variable="PAYMENTS_API_TOKEN")
    itself = _target((b"PLACEHOLDER", "plain"), variable="PLACEHOLDER")
    searched = [service, token, itself]
    assert redact(b"PAYMENTS_API_TOKEN", searched) == b"<SERVICE>_TOKEN"
    assert redact(b"a/tok-0123456789", searched) == b"a/<***_TOKEN>"
    assert redact(b"a/PLACEHOLDER", searched) == b"a/<***>"


def test_a_target_never_shows_its_forms():
    assert _KEY not in repr(_target((_KEY.encode(), "plain")))


# The forms of an example are cut from one short text of two letters, and of
# NULs too in half of them, often the whole of it, so that they overlap each
# other and themselves (`aba` in `ababa`), share prefixes, lie inside each
# other, start at one position and repeat. The names of variables can have them
# too. No `<`, `|`, `>` or `*`: those are the redaction's own.
_KINDS = st.sampled_from(["plain", "url", "json", "base64"])
_NOISE = st.text("ab%\0", min_size=1, max_size=3).map(str.encode)


@st.composite
def _example(draw: st.DrawFn) -> tuple[list[Target], bytes]:
    """Targets of one or two values each, built as ``targets`` builds them, and content."""
    alphabet = draw(st.sampled_from(["ab", "ab\0"]))
    text = draw(st.text(alphabet, min_size=3, max_size=8)).encode()
    parts = {
        text[start:end] for start in range(len(text)) for end in range(start + 1, len(text) + 1)
    }
    cuts = st.one_of(st.just(text), st.sampled_from(sorted(parts)))
    searched = []
    names = st.sampled_from(["A", "B", "AB", "a", "aBa", "ab"])
    for variable in draw(st.lists(names, min_size=1, max_size=3)):
        members: list[tuple[int, int, bytes, str]] = []
        for value in range(draw(st.integers(1, 2))):
            for form in draw(st.lists(cuts, min_size=1, max_size=3, unique=True)):
                members.append((len(members), value, form, draw(_KINDS)))
        searched.append(Target(variable, ".env", 0, tuple(members)))
    content = b"".join(draw(st.lists(st.one_of(cuts, _NOISE), max_size=8)))
    return searched, content


def _naive(data: bytes, target: Target) -> dict[int, tuple[int, int, str]]:
    """Where each value is first found, one find per form; at a tie, the earlier form."""
    found: dict[int, tuple[int, int, str]] = {}
    for rank, value, form, kind in target.members:
        position = data.find(form)
        if position >= 0 and (value not in found or position < found[value][0]):
            found[value] = (position, rank, kind)
    return found


def _assert_found_as_by_a_search_of_every_form(searched: list[Target], content: bytes) -> None:
    matcher = Matcher(searched)
    expected = {}
    for index, target in enumerate(searched):
        if found := _naive(content, target):
            expected[index] = found
    assert matcher.occurrences(content) == expected
    hits = matcher.search(content)
    assert hits.keys() == expected.keys()
    for index, values in expected.items():
        position, _, kind = min(values.values())
        assert hits[index] == Hit(position, kind)


@given(_example())
def test_the_matcher_finds_what_a_search_of_every_form_finds(example: tuple[list[Target], bytes]):
    _assert_found_as_by_a_search_of_every_form(*example)


# With literals of a few bytes, the forms of an example are longer than one, as
# long as one and shorter, and several forms start with the same literal. With
# windows of a few bytes, occurrences are in one, in several and across them.
@given(_example(), st.integers(1, 6), st.integers(1, 12))
def test_the_matcher_finds_the_same_with_literals_and_windows_of_a_few_bytes(
    example: tuple[list[Target], bytes], limit: int, window: int
):
    with (
        mock.patch.object(search, "LITERAL_LIMIT", limit),
        mock.patch.object(search, "WINDOW", window),
    ):
        _assert_found_as_by_a_search_of_every_form(*example)


# A value with characters that quoting escapes, each its own way, between two
# letters that the text around it does not have; and that text, any bytes of a
# path, with the quotes that decide how `repr` writes those of the value.
_ODD = st.sampled_from(
    ["'", '"', "\\", "\x7f", "\x1b", "\n", "\t", "\u00a0", "\u200b", "é", "1", "n"]
)
_VALUE = st.lists(_ODD, max_size=6).map(lambda odd: f"V{''.join(odd)}W")
_AROUND = st.lists(
    st.sampled_from([b"'", b'"', b"\\", b"\x7f", b"\xff", b"\xc2\xa0", b"a", b"1"]), max_size=4
).map(b"".join)


@given(_VALUE, _AROUND, _AROUND)
def test_an_error_that_quotes_a_path_shows_the_rest_of_it_and_no_part_of_a_value(
    value: str, before: bytes, after: bytes
):
    target = _target((value.encode(), "plain"))
    path, hidden = before + value.encode() + after, before + b"<KEY>" + after
    assert redact(path, [target], escaped=True) == hidden
    shown = redact(quote(path).encode(), [target], escaped=True).decode()
    # The quotes stay, where the value was all that the path had to be quoted for.
    rest = escape(hidden.decode("utf-8", "surrogateescape"))
    assert shown == (f'"{rest}"' if quote(path).startswith('"') else rest)
    # As argparse and tomllib write it.
    text = path.decode("utf-8", "backslashreplace")
    shown = redact(repr(text).encode(), [target], escaped=True).decode()
    assert shown.count("<KEY>") == 1
    assert "V" not in shown and "W" not in shown


def _covered(data: bytes, searched: list[Target]) -> list[bool]:
    """For each byte, whether an occurrence of a form covers it."""
    covered = [False] * len(data)
    for target in searched:
        for form, _ in target.forms:
            for start in range(len(data) - len(form) + 1):
                if data.startswith(form, start):
                    covered[start : start + len(form)] = [True] * len(form)
    return covered


@given(_example())
def test_redact_replaces_every_byte_of_every_occurrence_and_keeps_the_rest(
    example: tuple[list[Target], bytes],
):
    searched, content = example
    shown = redact(content, searched)
    covered = _covered(content, searched)
    kept = bytes(byte for byte, hidden in zip(content, covered, strict=True) if not hidden)
    assert re.sub(rb"<[ABab*|]+>", b"", shown) == kept
    for target in searched:
        for form, _ in target.forms:
            assert form not in shown
