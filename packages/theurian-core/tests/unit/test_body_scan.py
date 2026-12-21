"""``daemon/body_scan.py``'s ``scan``, driven on raw request bytes (#1256, #1257).

A body the scan wrongly refuses is a call the daemon can no longer serve; a body
it wrongly passes is parsed whole, which #1256 measured at 657 MiB for ``{}``
repeated to the body cap in ``arguments.query``, on the
``pydantic_core.from_json`` path.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any, Final, override

import pytest
from hypothesis import assume, given, seed, settings
from hypothesis import strategies as st
from hypothesis.strategies import DrawFn

from theurian.daemon.body_scan import (
    ENCODING_REFUSAL,
    MAX_BODY_DEPTH,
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

PAST_THE_CAP: Final = "a" * (MAX_ENVELOPE_STRING_BYTES + 1)


def _call(arguments: object = None, **params: object) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "knowledge.search", "arguments": arguments or {}, **params},
    }


def _encoded(message: object, *, ensure_ascii: bool = False) -> bytes:
    return json.dumps(message, separators=(",", ":"), ensure_ascii=ensure_ascii).encode()


def _query(query: object) -> bytes:
    return _encoded(_call({"projectId": "demo", "query": query}))


def _wire_bytes(text: str, *, ensure_ascii: bool) -> int:
    """What ``text`` spans between its quotes once ``json.dumps`` has escaped it."""
    return len(json.dumps(text, ensure_ascii=ensure_ascii).encode()) - 2


# -- AC6: what the scan must admit ---------------------------------------------

#: The six bodies the DoR's ``preparse_probe.py`` measured as legitimate.
LEGITIMATE: Final[dict[str, Callable[[], bytes]]] = {
    "ordinary call": lambda: _query("q"),
    "99,990 ints in arguments": lambda: _query(list(range(99_990))),
    "99,990 empty objects in arguments": lambda: _query([{} for _ in range(99_990)]),
    "24 MiB ASCII leaf in arguments.query": lambda: _query("a" * (24 * 2**20)),
    "8 MiB string of , { [ quote in arguments.query": lambda: _query(',{["' * (2 * 2**20)),
    "nesting 32 in arguments": lambda: _query(json.loads("[" * 31 + "]" * 31)),
}


@pytest.mark.parametrize("body", sorted(LEGITIMATE))
def test_a_body_the_dor_measured_as_legitimate_is_not_refused(body: str) -> None:
    assert scan(LEGITIMATE[body]()) is None


@pytest.mark.parametrize("filler", [{}, [], ""], ids=["{}", "[]", '""'])
def test_arguments_of_exactly_max_params_nodes_values_are_not_refused(filler: object) -> None:
    """Each list element costs two scan tokens, itself and its comma: the rate
    ``body_scan.MAX_BODY_TOKENS``'s derivation bounds a JSON text by."""
    # The arguments object, the key and the list are three values.
    at_bound = {"query": [filler] * (MAX_PARAMS_NODES - 3)}
    assert _unbounded("t", at_bound) is None
    assert _unbounded("t", {"query": [filler] * (MAX_PARAMS_NODES - 2)}) is not None

    assert scan(_encoded(_call(at_bound))) is None


# -- The limits, at their boundaries --------------------------------------------


def test_the_value_budget_admits_twice_max_params_nodes_plus_1024_tokens_and_no_more() -> None:
    budget = 2 * MAX_PARAMS_NODES + 1024

    # The brace, the key, the bracket and a comma per element after the first.
    def counting(tokens: int) -> bytes:
        return b'{"x":[' + b",".join([b"0"] * (tokens - 2)) + b"]}"

    assert scan(counting(budget)) is None
    assert scan(counting(budget + 1)) == VALUES_REFUSAL


def test_the_nesting_budget_admits_max_params_nesting_plus_two_levels_and_no_more() -> None:
    """``params.arguments`` opens at body depth 3."""

    def nested(depth: int) -> bytes:
        return b'{"x":' + b"[" * (depth - 1) + b"]" * (depth - 1) + b"}"

    assert scan(nested(MAX_PARAMS_NESTING + 2)) is None
    assert scan(nested(MAX_PARAMS_NESTING + 3)) == NESTING_REFUSAL


def test_the_scan_ends_at_a_stray_close_and_only_the_nul_check_reads_past_it() -> None:
    """mcp-tools.md, tenth exemption: the reach ends at a close with nothing open."""
    envelope = _encoded(_call())

    assert scan(envelope + b"]" + b"[" * (MAX_BODY_DEPTH + 1)) is None
    assert scan(envelope + b"]\x00") == ENCODING_REFUSAL


@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("unit", ["a", "\n", "\x00", "\x7f", "é", "日", "\U0001f600"], ids=ascii)
def test_an_envelope_string_is_capped_in_wire_bytes(unit: str, ensure_ascii: bool) -> None:
    """Units spanning each width ``json.dumps`` gives a character: 1, 2, 3, 4, 6
    and 12 bytes."""

    def spanning(size: int) -> bytes:
        width = _wire_bytes(unit, ensure_ascii=ensure_ascii)
        text = unit * (size // width) + "a" * (size % width)
        assert _wire_bytes(text, ensure_ascii=ensure_ascii) == size
        return _encoded({**_call(), "id": text}, ensure_ascii=ensure_ascii)

    assert scan(spanning(MAX_ENVELOPE_STRING_BYTES)) is None
    assert scan(spanning(MAX_ENVELOPE_STRING_BYTES + 1)) == STRING_REFUSAL


#: Keys outside ``params.arguments``, and a value under a root key named like it.
OUTSIDE_ARGUMENTS: Final[dict[str, Any]] = {
    "a top-level key": {**_call(), PAST_THE_CAP: 1},
    "a key in params before arguments": {**_call(), "params": {PAST_THE_CAP: 1, "arguments": {}}},
    "a key in params._meta": _call(_meta={PAST_THE_CAP: 1}),
    "under a top-level arguments": {**_call(), "arguments": {"q": PAST_THE_CAP}},
    "under a non-params root key's arguments": {"x": {"arguments": PAST_THE_CAP}},
    "under a root array holding params and arguments": ["z", "params", {"arguments": PAST_THE_CAP}],
    "in a batch element's params.arguments": [_call({"q": PAST_THE_CAP})],
}


@pytest.mark.parametrize("position", sorted(OUTSIDE_ARGUMENTS))
def test_a_string_outside_arguments_past_the_cap_is_refused(position: str) -> None:
    """The last three bodies put a long string under an ``arguments`` key that is
    not ``params.arguments`` of the root: one beneath a root key other than
    ``params``, one beneath a root array whose ``"params"`` element is not a key,
    one inside a batch element (a root that is not an object counts as outside)."""
    assert scan(_encoded(OUTSIDE_ARGUMENTS[position])) == STRING_REFUSAL


def test_a_key_beside_arguments_at_the_body_cap_is_refused_as_an_envelope_string() -> None:
    """WatchDog 2026-12-19: a sibling of ``arguments`` is not inside it. A key is
    inside only from depth 3, the arguments object's own; the reference
    prototype also took depth 2, ``params`` itself."""
    skeleton = len(_encoded(_call(**{"": 1})))
    body = _encoded(_call(**{"k" * (MAX_REQUEST_BODY_BYTES - skeleton): 1}))
    assert len(body) == MAX_REQUEST_BODY_BYTES

    assert scan(body) == STRING_REFUSAL


# -- AC9: the scan's time on an unterminated string ------------------------------


@pytest.mark.parametrize("ending", [b"", b"\\"], ids=["an escape", "a lone backslash"])
def test_an_unterminated_string_is_scanned_in_well_under_a_second(ending: bytes) -> None:
    r"""Measured 2026-12-19 on this 80 KB body, the tokenizer alone: about 0.5 ms
    on CPython 3.13.18 and 3.14.10 as shipped, against 9.8-10.3 s with the
    ``(?:"|\\?\Z)`` arm cut back to ``"`` (the escape ending) or to ``(?:"|\Z)``
    (the backslash ending). Those find no token, and on 3.13.18 the first one's
    time quadrupled with each doubling of the body from 10 KB. The 1 s bound sits
    three orders of magnitude above the first figure and a tenth of the second,
    so it fails on the defect rather than on a slow machine.
    """
    body = _query("")[: -len(b'"}}}')] + b'\\"' * 40_000 + ending

    started = time.monotonic()
    refusal = scan(body)
    elapsed = time.monotonic() - started

    assert refusal is None, "the open string is in arguments, where no length limit applies"
    assert elapsed < 1.0, f"an unterminated 80 KB string took {elapsed:.2f}s to scan"


# -- AC6's generated half ------------------------------------------------------------


def _depth(value: object) -> int:
    """Levels ``value`` spans, counted the way ``_unbounded`` counts them."""
    if isinstance(value, dict | list):
        children = value.values() if isinstance(value, dict) else value
        return 1 + max(map(_depth, children), default=0)
    return 1


_CHARACTERS = st.characters(codec="utf-8")
_KEYS = st.text(_CHARACTERS, max_size=6) | st.builds(
    lambda unit: unit * (MAX_ENVELOPE_STRING_BYTES + 1), _CHARACTERS
)
_LEAVES = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | _KEYS
)
_TREES = st.recursive(
    _LEAVES,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_KEYS, inner, max_size=3),
    max_leaves=10,
)


def _shuffled(draw: DrawFn, mapping: dict[str, Any]) -> dict[str, Any]:
    return {key: mapping[key] for key in draw(st.permutations(list(mapping)))}


class _Body(bytes):
    """A generated body. Its repr writes each run of one character once, with
    its length, so a falsifying example prints instead of tripping hypothesis's
    large-repr warning."""

    @override
    def __repr__(self) -> str:
        runs = re.compile(r"(.)\1{40,}", re.DOTALL)
        return runs.sub(lambda run: f"{run[1]}x{len(run[0])}", self.decode())


@st.composite
def _bodies(draw: DrawFn) -> _Body:
    """A ``tools/call`` whose arguments ``_unbounded`` admits, nest up to
    ``MAX_PARAMS_NESTING`` and may hold strings past the envelope cap, beside
    envelope strings up to that cap, in a drawn key order and layout."""
    ensure_ascii = draw(st.booleans())

    def capped() -> str:
        unit: str = draw(_CHARACTERS)
        size = draw(st.just(MAX_ENVELOPE_STRING_BYTES) | st.integers(0, MAX_ENVELOPE_STRING_BYTES))
        return unit * (size // _wire_bytes(unit, ensure_ascii=ensure_ascii))

    tree = draw(_TREES)
    room = MAX_PARAMS_NESTING - 1 - _depth(tree)
    for _ in range(draw(st.just(room) | st.integers(0, room))):
        tree = [tree]
    arguments = _shuffled(draw, {**draw(st.dictionaries(_KEYS, _LEAVES, max_size=3)), "q": tree})
    assume(_unbounded("t", arguments) is None)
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
    return _Body(body.encode())


#: ``@seed`` fixes the corpus; ``derandomize`` alone derives it from the test's
#: identity (``_GENERATED`` in ``test_ref_recording.py`` records why).
_GENERATED = settings(deadline=None, derandomize=True, database=None, max_examples=200)


@seed(1256)
@_GENERATED
@given(body=_bodies())
def test_a_generated_body_inside_every_limit_is_not_refused(body: _Body) -> None:
    assert scan(body) is None
