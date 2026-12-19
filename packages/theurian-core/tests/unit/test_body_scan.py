"""``daemon/body_scan.py``'s ``scan``, driven on raw request bytes (#1256, #1257).

A body the scan wrongly refuses is a call the daemon can no longer serve; a body
it wrongly passes is parsed whole, which #1256 and #1257 measured at up to
657 MiB at the body cap. So its three budgets are driven on both sides of their
boundaries, and the admitted side is also generated.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any, Final

import pytest
from hypothesis import assume, given, seed, settings
from hypothesis import strategies as st
from hypothesis.strategies import DrawFn

from theurian.daemon.body_scan import (
    ENCODING_REFUSAL,
    NESTING_REFUSAL,
    STRING_REFUSAL,
    VALUES_REFUSAL,
    scan,
)
from theurian.daemon.server import MAX_REQUEST_BODY_BYTES
from theurian.mcp.validation import (
    MAX_ENVELOPE_STRING_BYTES,
    MAX_PARAMS_NESTING,
    MAX_PARAMS_NODES,
    _unbounded,
)

pytestmark = pytest.mark.unit

ORDINARY_ARGUMENTS: Final = {"projectId": "demo", "query": "q"}


def _call(arguments: object = ORDINARY_ARGUMENTS, **params: object) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "knowledge.search", "arguments": arguments, **params},
    }


def _encoded(message: object, *, ensure_ascii: bool = False) -> bytes:
    return json.dumps(message, separators=(",", ":"), ensure_ascii=ensure_ascii).encode()


def _wire_bytes(text: str, *, ensure_ascii: bool) -> int:
    """What ``text`` spans between its quotes once ``json.dumps`` has escaped it."""
    return len(json.dumps(text, ensure_ascii=ensure_ascii).encode()) - 2


def _spanning(size: int, unit: str, *, ensure_ascii: bool) -> str:
    """Mostly ``unit``, spanning exactly ``size`` wire bytes."""
    width = _wire_bytes(unit, ensure_ascii=ensure_ascii)
    text = unit * (size // width) + "a" * (size % width)
    assert _wire_bytes(text, ensure_ascii=ensure_ascii) == size
    return text


# -- AC6: what the scan must admit ---------------------------------------------

#: The six bodies the DoR's ``preparse_probe.py`` measured as legitimate.
LEGITIMATE: Final[dict[str, Callable[[], bytes]]] = {
    "ordinary call": lambda: _encoded(_call()),
    "99,990 ints in arguments": lambda: _encoded(
        _call({"projectId": "demo", "query": list(range(99_990))})
    ),
    "99,990 empty objects in arguments": lambda: _encoded(
        _call({"projectId": "demo", "query": [{} for _ in range(99_990)]})
    ),
    "24 MiB ASCII leaf in arguments.query": lambda: _encoded(
        _call({"projectId": "demo", "query": "a" * (24 * 2**20)})
    ),
    "8 MiB string of , { [ quote in arguments.query": lambda: _encoded(
        _call({"projectId": "demo", "query": ',{["' * (2 * 2**20)})
    ),
    "nesting 32 in arguments": lambda: _encoded(
        _call({"projectId": "demo", "query": json.loads("[" * 31 + "]" * 31)})
    ),
}


@pytest.mark.parametrize("body", sorted(LEGITIMATE))
def test_a_body_the_dor_measured_as_legitimate_is_not_refused(body: str) -> None:
    assert scan(LEGITIMATE[body]()) is None


#: Fillers spending two scan tokens per value, each list element being itself
#: and its comma: the rate ``body_scan.MAX_BODY_TOKENS``'s derivation bounds a
#: JSON text by.
DENSEST_FILLERS: Final[dict[str, object]] = {
    "empty object": {},
    "empty list": [],
    "empty string": "",
}


@pytest.mark.parametrize("filler", sorted(DENSEST_FILLERS))
def test_arguments_of_exactly_max_params_nodes_values_are_not_refused(filler: str) -> None:
    """The post-parse bound admits this many values, so the scan must too."""
    # The arguments object, the key and the list are three values.
    at_bound = {"query": [DENSEST_FILLERS[filler]] * (MAX_PARAMS_NODES - 3)}
    one_more = {"query": [DENSEST_FILLERS[filler]] * (MAX_PARAMS_NODES - 2)}
    assert _unbounded("t", at_bound) is None
    assert _unbounded("t", one_more) is not None

    assert scan(_encoded(_call(at_bound))) is None


# -- The three limits, at their boundaries --------------------------------------


def _values_body(tokens: int) -> bytes:
    """``{"x":[0,...]}`` counting ``tokens``: the brace, the key, the bracket and
    one comma per element after the first."""
    return b'{"x":[' + b",".join([b"0"] * (tokens - 2)) + b"]}"


def test_the_value_budget_admits_twice_max_params_nodes_plus_1024_tokens_and_no_more() -> None:
    budget = 2 * MAX_PARAMS_NODES + 1024

    assert scan(_values_body(budget)) is None
    assert scan(_values_body(budget + 1)) == VALUES_REFUSAL


def _nested_body(depth: int) -> bytes:
    return b'{"x":' + b"[" * (depth - 1) + b"]" * (depth - 1) + b"}"


def test_the_nesting_budget_admits_max_params_nesting_plus_two_levels_and_no_more() -> None:
    """``params.arguments`` opens at body depth 3, so its own limit is the body's
    less two."""
    assert scan(_nested_body(MAX_PARAMS_NESTING + 2)) is None
    assert scan(_nested_body(MAX_PARAMS_NESTING + 3)) == NESTING_REFUSAL


#: Characters spanning each wire-byte width ``json.dumps`` gives one, raw or
#: escaped: 1, 2, 3, 4, 6 and 12.
ENVELOPE_UNITS: Final = ("a", '"', "\\", "\n", "\x00", "\x7f", "é", "日", "\U0001f600")


@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("unit", ENVELOPE_UNITS, ids=ascii)
def test_an_envelope_string_is_capped_in_wire_bytes(unit: str, ensure_ascii: bool) -> None:
    at_cap = _spanning(MAX_ENVELOPE_STRING_BYTES, unit, ensure_ascii=ensure_ascii)
    past_cap = _spanning(MAX_ENVELOPE_STRING_BYTES + 1, unit, ensure_ascii=ensure_ascii)

    assert scan(_encoded({**_call(), "id": at_cap}, ensure_ascii=ensure_ascii)) is None
    assert scan(_encoded({**_call(), "id": past_cap}, ensure_ascii=ensure_ascii)) == STRING_REFUSAL


# -- Where the envelope cap applies ----------------------------------------------

OUTSIDE_ARGUMENTS: Final[dict[str, Callable[[str], dict[str, Any]]]] = {
    "jsonrpc": lambda text: {**_call(), "jsonrpc": text},
    "id": lambda text: {**_call(), "id": text},
    "method": lambda text: {**_call(), "method": text},
    "params.name": lambda text: {**_call(), "params": {"name": text, "arguments": {}}},
    "a value in params._meta": lambda text: _call(_meta={"x": text}),
    "a key in params._meta": lambda text: _call(_meta={text: 1}),
    "a key in params before arguments": lambda text: {
        **_call(),
        "params": {text: 1, "name": "knowledge.search", "arguments": {}},
    },
    "a key in params after arguments": lambda text: _call(**{text: 1}),
    "a value in params after arguments": lambda text: _call(x=text),
    "a top-level key": lambda text: {**_call(), text: 1},
    "a top-level value": lambda text: {**_call(), "x": text},
    "a value under a top-level key named arguments": lambda text: {
        **_call(),
        "arguments": {"q": text},
    },
}

INSIDE_ARGUMENTS: Final[dict[str, Callable[[str], dict[str, Any]]]] = {
    "arguments.query": lambda text: _call({"projectId": "demo", "query": text}),
    "a key in arguments": lambda text: _call({text: 1}),
    "a key nested in arguments": lambda text: _call({"q": {"a": [{text: 1}]}}),
    "a list element in arguments": lambda text: _call({"q": [1, text]}),
    "a value after a closed container in arguments": lambda text: _call(
        {"a": {"b": [1, {}]}, "z": text}
    ),
}


@pytest.mark.parametrize("position", sorted(OUTSIDE_ARGUMENTS))
def test_a_string_outside_arguments_past_the_cap_is_refused(position: str) -> None:
    text = "a" * (MAX_ENVELOPE_STRING_BYTES + 1)

    assert scan(_encoded(OUTSIDE_ARGUMENTS[position](text))) == STRING_REFUSAL


@pytest.mark.parametrize("position", sorted(INSIDE_ARGUMENTS))
def test_a_string_inside_arguments_past_the_cap_is_not_refused(position: str) -> None:
    text = "a" * (MAX_ENVELOPE_STRING_BYTES + 1)

    assert scan(_encoded(INSIDE_ARGUMENTS[position](text))) is None


def test_an_escaped_spelling_of_arguments_reads_as_outside_it() -> None:
    """The parser decodes ``\\u0061rguments`` to ``arguments``; the scan compares
    raw bytes, so it caps what the parser would hand the tool. Stricter, never
    looser, as ``scan``'s docstring records."""
    text = "a" * (MAX_ENVELOPE_STRING_BYTES + 1)
    body = _encoded(_call({"q": text})).replace(b'"arguments"', b'"\\u0061rguments"', 1)
    assert json.loads(body)["params"]["arguments"] == {"q": text}

    assert scan(body) == STRING_REFUSAL


def test_a_key_beside_arguments_at_the_body_cap_is_refused_as_an_envelope_string() -> None:
    """WatchDog 2026-12-19: a sibling of ``arguments`` is not inside it. A key is
    inside only from depth 3, the arguments object's own; the reference
    prototype also took depth 2, ``params`` itself."""
    skeleton = len(_encoded(_call(**{"": 1})))
    body = _encoded(_call(**{"k" * (MAX_REQUEST_BODY_BYTES - skeleton): 1}))
    assert len(body) == MAX_REQUEST_BODY_BYTES

    assert scan(body) == STRING_REFUSAL


@pytest.mark.parametrize(
    "encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"]
)
def test_a_utf16_or_utf32_body_is_refused_as_not_utf8(encoding: str) -> None:
    """``json.loads`` decodes both on the SDK's 2026-07-28 path, where a byte
    scan misreads their tokens (``test_request_memory_model.py`` drives one)."""
    assert scan(json.dumps(_call()).encode(encoding)) == ENCODING_REFUSAL


# -- AC9: the scan's time on an unterminated string ------------------------------

#: How a string opened in ``arguments.query`` and never closed ends the body.
UNTERMINATED_ENDINGS: Final = {"on an escape": b"", "on a lone backslash": b"\\"}


@pytest.mark.parametrize("ending", sorted(UNTERMINATED_ENDINGS))
def test_an_unterminated_string_is_scanned_in_well_under_a_second(ending: str) -> None:
    r"""Measured 2026-12-20 on this 80 KB body, the tokenizer alone: about 0.5 ms
    on CPython 3.13.18 and 3.14.10 as shipped, against 9.8-10.3 s with the
    ``(?:"|\\?\Z)`` arm cut back to ``"`` (the escape ending) or to ``(?:"|\Z)``
    (the backslash ending). Those find no token, and on 3.13.18 the first one's
    time quadrupled with each doubling of the body from 10 KB. The 1 s bound sits
    three orders of magnitude above the first figure and a tenth of the second,
    so it fails on the defect rather than on a slow machine.
    """
    head = _encoded(_call({"projectId": "demo", "query": ""}))[: -len(b'"}}}')]
    body = head + b'\\"' * 40_000 + UNTERMINATED_ENDINGS[ending]

    started = time.monotonic()
    refusal = scan(body)
    elapsed = time.monotonic() - started

    assert refusal is None, "the open string is in arguments, where no length limit applies"
    assert elapsed < 1.0, f"an unterminated 80 KB string took {elapsed:.2f}s to scan"


# -- AC6's generated half ------------------------------------------------------------


def _depth(value: object) -> int:
    """Levels ``value`` spans, counted the way ``_unbounded`` counts them."""
    if isinstance(value, dict):
        return 1 + max(map(_depth, value.values()), default=0)
    if isinstance(value, list):
        return 1 + max(map(_depth, value), default=0)
    return 1


_SHORT_TEXT = st.text(st.characters(codec="utf-8"), max_size=6)

#: Long enough that the envelope cap would refuse it outside ``params.arguments``.
_PAST_THE_CAP = st.builds(
    lambda unit: unit * (MAX_ENVELOPE_STRING_BYTES + 1), st.characters(codec="utf-8")
)
_LEAVES = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | _SHORT_TEXT
    | _PAST_THE_CAP
)
_TREES = st.recursive(
    _LEAVES,
    lambda inner: (
        st.lists(inner, max_size=3)
        | st.dictionaries(_SHORT_TEXT | _PAST_THE_CAP, inner, max_size=3)
    ),
    max_leaves=10,
)


def _shuffled(draw: DrawFn, mapping: dict[str, Any]) -> dict[str, Any]:
    return {key: mapping[key] for key in draw(st.permutations(list(mapping)))}


@st.composite
def _bodies(draw: DrawFn) -> tuple[bytes, dict[str, Any]]:
    """A ``tools/call`` whose arguments nest up to ``MAX_PARAMS_NESTING`` and may
    hold strings past the envelope cap, beside envelope strings up to that cap,
    in a drawn key order and layout."""
    ensure_ascii = draw(st.booleans())

    def capped() -> str:
        unit: str = draw(st.characters(codec="utf-8"))
        size: int = draw(
            st.just(MAX_ENVELOPE_STRING_BYTES) | st.integers(0, MAX_ENVELOPE_STRING_BYTES)
        )
        return unit * (size // _wire_bytes(unit, ensure_ascii=ensure_ascii))

    tree = draw(_TREES)
    room = MAX_PARAMS_NESTING - 1 - _depth(tree)
    for _ in range(draw(st.just(room) | st.integers(0, room))):
        tree = [tree]
    others = draw(st.dictionaries(_SHORT_TEXT | _PAST_THE_CAP, _LEAVES, max_size=3))
    arguments = _shuffled(draw, {**others, "q": tree})
    params: dict[str, Any] = {"name": capped(), "arguments": arguments}
    if draw(st.booleans()):
        params["_meta"] = {capped(): capped() for _ in range(draw(st.integers(0, 3)))}
    params.setdefault(capped(), capped())
    message: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": draw(st.integers() | st.just(capped())),
        "method": capped(),
        "params": _shuffled(draw, params),
    }
    for _ in range(draw(st.integers(0, 2))):
        message.setdefault(capped(), capped())
    separators, indent = draw(st.sampled_from([((",", ":"), None), ((",", ": "), 1)]))
    body = json.dumps(
        _shuffled(draw, message), ensure_ascii=ensure_ascii, separators=separators, indent=indent
    )
    return body.encode(), arguments


#: ``@seed`` fixes the corpus; ``derandomize`` alone derives it from the test's
#: identity (``_GENERATED`` in ``test_ref_recording.py`` records why).
_GENERATED = settings(deadline=None, derandomize=True, database=None, max_examples=200)


@seed(1256)
@_GENERATED
@given(case=_bodies())
def test_a_generated_body_inside_every_limit_is_not_refused(
    case: tuple[bytes, dict[str, Any]],
) -> None:
    body, arguments = case
    assume(_unbounded("t", arguments) is None)

    assert scan(body) is None
