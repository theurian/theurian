"""The fixed JSON nesting ceiling (SEC-8, T-6, #1042)."""

from __future__ import annotations

import json

import pytest
from hang_guard import CAN_INTERRUPT_A_HANG, fails_rather_than_hanging

from theurian.security.json_loading import MAX_JSON_NESTING, JsonNestingError, load_json

pytestmark = pytest.mark.unit


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def test_the_ceiling_is_pinned() -> None:
    assert MAX_JSON_NESTING == 256, "load-bearing; changing it is a security decision"


def test_a_document_at_the_ceiling_parses_and_one_level_past_it_is_refused() -> None:
    at_the_ceiling = _nested(MAX_JSON_NESTING)
    assert load_json(at_the_ceiling) == json.loads(at_the_ceiling)

    with pytest.raises(JsonNestingError) as caught:
        load_json(_nested(MAX_JSON_NESTING + 1))
    assert isinstance(caught.value, json.JSONDecodeError)
    assert str(caught.value) == (
        f"more than {MAX_JSON_NESTING} levels of nesting: "
        f"line 1 column {MAX_JSON_NESTING + 1} (char {MAX_JSON_NESTING})"
    ), "the refusal names the ceiling and the bracket that crossed it"


def test_a_document_no_interpreter_can_decode_is_refused_by_the_ceiling_not_the_decoder() -> None:
    """Past the deepest onset measured anywhere (465,619 levels, 3.14 under
    ``ulimit -s 65520``), so a check made after ``json.loads`` raises
    ``RecursionError`` here rather than ``JsonNestingError``."""
    with pytest.raises(JsonNestingError):
        load_json(_nested(1_000_000))


def test_brackets_inside_strings_do_not_count_toward_the_ceiling() -> None:
    """An escaped quote does not end a string, so the brackets after it are text too."""
    text = json.dumps("[" * (MAX_JSON_NESTING + 10) + '"[{')
    document = "[" * MAX_JSON_NESTING + text + "]" * MAX_JSON_NESTING
    assert load_json(document) == json.loads(document)


@pytest.mark.skipif(not CAN_INTERRUPT_A_HANG, reason="needs SIGALRM to bound the scan")
def test_an_unterminated_string_is_scanned_in_linear_time() -> None:
    """Quadratic here measured 12.6 s at 32,000 escaped quotes; this is 200,000."""
    with (
        fails_rather_than_hanging(5, waiting_for="the nesting scan of an unterminated string"),
        pytest.raises(json.JSONDecodeError, match="Unterminated string"),
    ):
        load_json('["' + '\\"' * 200_000)


@pytest.mark.parametrize(
    "document",
    [
        '{"a": ["é"]}'.encode(),
        '{"a": ["é"]}'.encode("utf-8-sig"),
        '{"a": ["é"]}'.encode("utf-16"),
        b'{"a": "\xed\xa0\x80"}',
        b'{"a": "\xff"}',
    ],
    ids=["utf-8", "utf-8-bom", "utf-16-bom", "lone-surrogate", "invalid-utf-8"],
)
def test_bytes_decode_exactly_as_json_loads_decodes_them(document: bytes) -> None:
    try:
        expected: object = json.loads(document)
    except UnicodeDecodeError as exc:
        with pytest.raises(UnicodeDecodeError) as caught:
            load_json(document)
        assert str(caught.value) == str(exc)
        return
    assert load_json(document) == expected


def test_bytes_are_scanned_after_decoding() -> None:
    with pytest.raises(JsonNestingError):
        load_json(_nested(MAX_JSON_NESTING + 1).encode("utf-16"))
