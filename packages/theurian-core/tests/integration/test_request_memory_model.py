"""What one in-flight request costs, pinned at the enumerated members of each path family.

``daemon/server.py`` prices a request as up to **three** terms -- the transport's
buffers, the parse's own peak, and ``jsonschema``'s message construction -- and
records that *which* of them exist depends on the path the request takes. Three
families follow: **(i) charge-refused** shapes, where ``_unbounded`` answers
before ``iter_errors`` is ever called and nothing renders; **(ii)
``jsonschema``-answered** shapes, which pass the charge gate and then fail a
keyword that interpolates ``{instance!r}``; and **(iii) valid** shapes, where
nothing fails and the root ``unevaluatedProperties: false`` still builds
transient renders of a large value, two for a 4,000,000-character
``knowledge.proposeChange`` body (#1305).

**This file exists in the shape it does because its first version was wrong, and
wrong in the way that matters.** It pinned a *two*-term model, and its fixture
guard asserted that the body was charge-refused -- which reads as rigour and is
the opposite: it structurally excluded family (ii), the one family whose peak
that model does not predict. A legal 3 MB request measured **38.04x** against
the 7.00x it predicted (CPython 3.13, 2026-09-15). The premise written above
that guard -- *"at the cap, an at-cap body
is refused by the render charge before jsonschema sees it"* -- was false for
every printable multi-byte body, which is charged one character per code point
and passes. And the 5.03x family (ii) produces on plain ASCII had already been
*measured* and written into this module's own prose, as a reason to steer away
from it. So: the families are enumerated first, each family's enumerated
members are the fixtures, and the parts are checked against the measured whole.

**One expression fits the shapes this module pins**, which is what makes it a
model rather than an arithmetic that fits one row. A request's peak is the
larger of the two moments it passes through::

    peak = max(
        2*wire + parse_peak,                           # the parse moment
        2*wire + code_points*kind + 2*rendered*kind,    # the render moment
    )

Family (i) never reaches the second moment, so its peak is the first -- the
two-term composition the four recorded at-cap rows check. Family (ii) reaches
both, and for its ratio-worst member the second is several times the first.
Family (iii) is family (i) without a refusal, plus those transient renders.

**Read the expression as an upper bound for one large string leaf in
``params.arguments.query`` on the SDK's default parse path, not as a
prediction**, which is how ``daemon/server.py``
now records it. It is tight -- always above, by the request's fixed overhead --
over the five shapes this module pins (measured 2026-12-19 at 1dd1430a: +0.07x
to +0.13x on CPython 3.13.18, +0.14x to +0.15x on 3.14.10), and those five
share a scope: each is a **single large leaf** whose **widest code point is
printable or 1-byte**. Outside that scope, for the single-leaf bodies named
next, it over-predicts rather than failing, because the render moment's
``kind`` is the *parsed* string's while the strings it prices sit at the width
of the ``repr`` *output* -- and ``repr`` escapes every non-printable code point
to ASCII, so only a code point that survives it raw can widen the result. A
body of non-printable astral characters measures about 8.1x where the
expression says 23.00x (3.13.18 and 3.14.10, 2026-12-19). A body of many small
values is outside the scope too, and there it under-predicts: 99,990 ``{}``
measure 47.9x on 3.13.18 where it gives about 3x. It has no term for
``json.loads``'s decode of the whole body on the SDK's 2026-07-28 path. The
expression is an upper bound short of the request's fixed overhead, by which a
measured peak sits above it where it is tight (other leaf counts, request
positions and the 2026-07-28 path: the per-path rows in T-6 and ADR-0031's
Amendment 2). The sweep over the
whole code point space that first recorded this is not in the tree. The arms
below drive the shapes inside the scope; the over-prediction outside it is
recorded in ADR-0031's Amendment 1, not asserted here.

**The recorded rows themselves stay unpinned, on purpose.** Nothing in the build
computes a recorded row, so a test asserting one would transcribe the
same reading a second time. What is checkable is the model, and the model holds
at any size -- so it is measured at a body a hundredth of the cap.

Instrument: ``tracemalloc`` peak, the Python-heap question. The ``ru_maxrss``
column beside the recorded rows answers a different one, moves with what the
process already touched, and is deliberately not asserted.

This module's other subject is the *other* recorded memory ceiling this package
carries: ``mcp/validation.py``'s chunked-transient bound, driven at its own
worst instance. It lives here rather than beside the charge tests because it is
a ``tracemalloc`` measurement, and keeping that instrument in one module keeps
the unit tests free of it.
"""

from __future__ import annotations

import ast
import gc
import inspect
import json
import os
import shutil
import site
import subprocess
import sys
import threading
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final
from unittest.mock import Mock

import pydantic_core
import pytest

from theurian.application.project_service import ProjectRegistry
from theurian.daemon.body_scan import ENCODING_REFUSAL, STRING_REFUSAL, VALUES_REFUSAL, scan
from theurian.daemon.runner import build_server
from theurian.daemon.server import MAX_REQUEST_BODY_BYTES
from theurian.mcp.validation import (
    _CHUNK_CODE_POINTS,
    MAX_ENVELOPE_STRING_BYTES,
    MAX_PARAMS_NODES,
    MAX_PARAMS_RENDERED_CHARS,
    _rendered_width,
)

from mcp_wire_session import headers, open_client, payload, refusal_envelope  # isort: skip

pytestmark = pytest.mark.integration

#: A non-printable 2-byte BMP character: two raw wire bytes, six rendered
#: characters. That ratio is what lets a body a tenth of the transport cap
#: exceed the render budget, which is the only way to reach family (i) at a
#: scaled size.
WIDE_BMP: Final = "؀"

#: A printable astral character. One anywhere in a body takes the parsed ``str``
#: to PEP 393's widest kind -- and, on a rendering path, the repr and the
#: message with it.
WIDE_ASTRAL: Final = "\U0001f600"

#: A *non-printable* astral character: ``repr`` spells it ``\\UXXXXXXXX``, ten
#: characters per code point, the widest output the charge's fallback builds.
NARROW_ASTRAL: Final = "\U000e0001"

#: DEL. One raw wire byte, four rendered characters -- the highest
#: rendered-characters-per-wire-byte ratio any code point reaches, which is what
#: makes it the ratio-worst member of family (ii).
DEL: Final = "\x7f"

#: How many wire bytes the scaled bodies carry. Small enough to be free, large
#: enough that the per-request fixed costs -- a few hundred KB of client, session
#: and framing -- stay under a percent of the peak and cannot move a ratio by the
#: tolerance below.
BODY_BYTES: Final = 1_000_000

#: What the model says the parse peaks at, as a multiple of the wire bytes, for a
#: body whose code point count is about its wire byte count, keyed by
#: ``sys.version_info[:2]``. Each row is the pin for that exact named body, as
#: measured with ``pydantic_core.from_json`` (2.50.5) on 3.13.18 and 3.14.10 on
#: 2026-12-19: ``one_byte_kind`` is plain ASCII with no widener, 1.0 on both;
#: ASCII filler then one U+0600 (``two_byte_kind``) is 3.0 on 3.13 and 2.0 on
#: 3.14; ASCII then one U+1F600 (``four_byte_kind``) is 5.0 and 4.0;
#: ``two_step_widening``, ASCII then U+0600 then U+1F600, is 6.0 on both (first
#: measured 2026-12-16 at 39425e32). Other shapes are not pinned here; ADR-0031's
#: 2026-12-19 addendum records the swept ones. A version with no row fails by
#: name rather than skipping.
PARSE_KINDS: Final = ("one_byte_kind", "two_byte_kind", "four_byte_kind", "two_step_widening")
PARSE_TERM: Final = {
    (3, 13): {
        "one_byte_kind": 1.0,
        "two_byte_kind": 3.0,
        "four_byte_kind": 5.0,
        "two_step_widening": 6.0,
    },
    (3, 14): {
        "one_byte_kind": 1.0,
        "two_byte_kind": 2.0,
        "four_byte_kind": 4.0,
        "two_step_widening": 6.0,
    },
}


def _parse_term() -> dict[str, float]:
    version = sys.version_info[:2]
    assert version in PARSE_TERM, (
        f"CPython {version[0]}.{version[1]} has no row in PARSE_TERM; measure the parse term "
        f"of the {len(PARSE_KINDS)} members here and record it before trusting any figure "
        f"that composes from it"
    )
    row = PARSE_TERM[version]
    assert set(row) == set(PARSE_KINDS), (
        f"PARSE_TERM[{version}] and PARSE_KINDS disagree: only in the row "
        f"{sorted(set(row) - set(PARSE_KINDS))}, only in the tuple "
        f"{sorted(set(PARSE_KINDS) - set(row))}; a row member no arm drives is a figure "
        f"nothing measures"
    )
    return row


#: What the model says the transport holds while the parse runs: a ``bytearray``
#: accumulated by ``RequestBodyLimitMiddleware`` and the ``bytes`` copy it makes
#: itself (``bytes(received_body)``), both live at the parse's peak.
TRANSPORT_TERM: Final = 2.0

#: How far a measured ratio may sit from the model before the model is wrong
#: rather than the machine noisy. Measured 2026-09-15 on CPython 3.13 across two
#: scales and five shapes: every whole-request ratio landed within 0.12 of the
#: expression above, every isolated term within 0.06; 2026-12-19 at the scale
#: below, within 0.13 on 3.13.18 and 0.15 on 3.14.10.
#:
#: **0.5 against that spread is declared slack**, not a measurement: it buys
#: room for a loaded machine at the cost of not noticing a term that moved by
#: less than half the wire bytes. Tightening it toward the observed spread is
#: gap 3's neighbourhood on
#: https://github.com/theurian/theurian/issues/697; what is here is chosen to
#: fail on a whole-multiple change and to survive contention.
TOLERANCE: Final = 0.5


def _raw_call(query: object = "q", *, name: str = "knowledge.search", **extra: str) -> bytes:
    """A serialized ``tools/call`` carrying ``query``, raw UTF-8; ``extra`` adds
    top-level members.

    Raw rather than ``ensure_ascii``-escaped because the body's *widest code
    point* is a variable under test, and escaping erases it: an escaped
    ``\\uXXXX`` body is pure ASCII on the wire whatever it decodes to.
    """
    params = {"name": name, "arguments": {"projectId": "demo", "query": query}}
    message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params, **extra}
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode()


def _peak_of(work: Callable[[], object]) -> int:
    """Python-heap peak, in bytes, allocated while ``work`` runs.

    ``tracemalloc.start`` clears the traced set, so what comes back is the peak
    of what *this* call allocated rather than a figure standing on whatever the
    process already held -- the correction that turned a first measurement of
    5.11x into the 1.00x the model predicts.

    A ``gc.collect`` first, because a collection landing inside the window frees
    memory the peak has already counted and makes the reading depend on when the
    last test happened to allocate.

    **"This call" is a window, not a thread**: ``tracemalloc`` traces every
    thread, so under pytest-xdist the window is also charged for the worker's
    execnet receiver thread -- about 40.6 B per test index of each ``runtests``
    message landing in it (#943, measured 2026-10-14 at 0fe33d23 on
    pytest-xdist 3.8.0,
    https://github.com/theurian/theurian/issues/943#issuecomment-6163370420).
    Under stock ``--dist load``, with no worker crash and no crash-item or rerun
    plugin, at most one ``runtests`` refill and one index-free ``shutdown`` land
    during one test call
    (https://github.com/theurian/theurian/issues/946#issuecomment-6164106442).
    A refill carries at most ``pending // nodes // 2`` indices
    (``xdist/scheduler/load.py:190-207``), and ``pending`` is largest at the
    first refill, once ``items // nodes // 4`` per node have gone out
    (``:288-295``): at the offline selection's ~11,000 items on ``-n 4``, about
    8,252 // 4 // 2 = 1,031 indices, or about 42 KB, a size that moves with the
    suite and the worker count. The smallest margin of the arms measured,
    family (ii)'s ``plain_ascii``, read 382,640 to 383,053 B over three runs that
    day (3.13), 365,383 to 365,686 B on 3.13.18 and 354,447 to 354,697 B on
    3.14.10 on 2026-12-19 -- about eight times that refill. Its margin is its
    tolerance less the deviation, times the wire bytes; pytest's assertion
    introspection prints that deviation in full on the ``assert … <= 0`` line
    with ``TOLERANCE = 0``, not the two-decimal ratio in the arm's own message.
    Outside that scope the arms hold by margin, not by construction.
    The chunked-transient arm's margin was 3,892 B, under one message, so that
    arm measures in a child interpreter (:func:`_chunked_peak_in_child`), which
    no worker thread reaches in or out of that scope. On macOS on 2026-10-14
    the child read 360,652 B serially, at ``-n 4`` and with the parent under
    ``coverage --branch``; 360,788 B on 3.14.10 on 2026-12-19; no ubuntu reading
    is recorded.
    """
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    held = work()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    del held
    return peak


#: Run in a fresh interpreter so the window holds this arm's allocations and
#: nothing else; :func:`_peak_of` records why an in-process window cannot (#943).
_CHUNKED_PEAK_CHILD: Final = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
import gc, tracemalloc
from theurian.mcp import validation
from theurian.mcp.validation import MAX_PARAMS_RENDERED_CHARS, _CHUNK_CODE_POINTS, _chunked_width

filler, tail = json.loads(sys.argv[2])
leaf = filler * (_CHUNK_CODE_POINTS * 40 - 1) + tail
gc.collect()
tracemalloc.start()
tracemalloc.reset_peak()
held = _chunked_width(leaf, MAX_PARAMS_RENDERED_CHARS)
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
flags = sys.flags
print(json.dumps({"file": validation.__file__, "isolated": flags.isolated, "no_site": flags.no_site,
                  "dont_write_bytecode": flags.dont_write_bytecode, "peak": peak}))
"""


def _refuse_unclean(report: dict[str, object], parent_file: str) -> None:
    for flag, spawned_with in (
        ("isolated", "-I"),
        ("no_site", "-S"),
        ("dont_write_bytecode", "-B"),
    ):
        assert report[flag] == 1, f"the child ran without {spawned_with} (sys.flags.{flag} is 0)"
    assert report["file"] == parent_file, (
        f"the child imported theurian from {report['file']}, not {parent_file}"
    )


def _chunked_peak_in_child(
    flags: tuple[str, ...] = ("-I", "-S", "-B"), first_path: str | None = None
) -> int:
    """Peak of ``_chunked_width`` over the worst leaf, in a child that runs nothing else.

    The invariant: before the window, only the interpreter and the child script
    run. ``-I`` drops ``PYTHON*`` variables and the cwd; ``-S`` stops ``site``, so
    no ``.pth`` or ``sitecustomize`` executes (coverage's included); the paths come
    from the parent as arguments. ``-B`` writes no bytecode into the tree, which
    ``tools/mutate.py`` relies on. The child reports ``sys.flags.isolated``, ``no_site``
    and ``dont_write_bytecode`` and the ``validation.__file__`` it imported; the
    parent refuses any that is off or foreign. ``flags`` and ``first_path`` exist so the
    tests can remove a flag or plant a foreign tree and watch the refusal.
    """
    from theurian.mcp import validation

    paths = [str(Path(validation.__file__).parents[2]), *site.getsitepackages()]
    if first_path is not None:
        paths.insert(0, first_path)
    done = subprocess.run(  # noqa: S603 - argv is module-owned, never user input
        [
            sys.executable,
            *flags,
            "-c",
            _CHUNKED_PEAK_CHILD,
            json.dumps(paths),
            json.dumps([NARROW_ASTRAL, WIDE_ASTRAL]),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, f"the child exited {done.returncode}: {done.stderr}"
    try:
        report = json.loads(done.stdout)
    except json.JSONDecodeError as err:
        raise AssertionError(f"the child's stdout is not JSON: {done.stdout!r}") from err

    _refuse_unclean(report, validation.__file__)
    return int(report["peak"])


def _kind_bytes(query: str) -> int:
    """How many bytes per code point PEP 393 gives the parsed ``str``.

    Its *widest* member decides it, which is the whole reason one astral
    character in a 26 MB body quadruples the parse.
    """
    widest = max(map(ord, query))
    return 4 if widest > 0xFFFF else 2 if widest > 0x7F else 1


def _render_moment(query: str, wire: int) -> int:
    """What is live when ``jsonschema`` builds a ``{instance!r}`` message.

    Four things at once: the transport's two buffers, the parsed string, the
    ``repr`` of it, and the message that repr is interpolated into. The last two
    are the third term, and both sit at the parsed string's PEP 393 width --
    which is why one printable astral character multiplies them by four.

    ``len(repr(query)) - 2`` rather than ``_rendered_width(query)``: the quantity
    wanted is what ``repr`` actually builds, and taking it from the charge under
    test would make the prediction agree with the implementation by
    construction. That the two *are* equal is the charge's own invariant, and it
    is asserted where it belongs rather than assumed here.
    """
    kind = _kind_bytes(query)
    return 2 * wire + len(query) * kind + 2 * (len(repr(query)) - 2) * kind


#: Family (ii), enumerated, with the ratio-worst member first and named.
#:
#: A shape reaches ``iter_errors`` when its charge is under
#: :data:`~theurian.mcp.validation.MAX_PARAMS_RENDERED_CHARS` and it then fails a
#: keyword that interpolates the instance -- here ``maxLength``, which every
#: query past 2,000 characters fails. Two ways in, and both are represented:
#:
#: * **charged cheaply**, so the body may be large. Printable text is charged one
#:   character per code point whatever its UTF-8 length, which is the clause the
#:   withdrawn premise missed entirely.
#: * **charged expensively but small**, which is where the worst *ratio* lives.
#:   ``DEL`` costs one wire byte and renders four characters, the highest ratio
#:   any code point reaches; add one printable astral and the repr and the
#:   message both go to four bytes a character. That is 2 x 4 x 4 = 32x the wire
#:   bytes in the third term alone, and it is the shape the record measures at
#:   114.1 MiB / 38.04x.
#:
#: ``printable_cjk`` is carried because, on CPython 3.13, its parse moment
#: *exceeds* its render moment (5.00x against 4.00x); on 3.14.10 the render moment wins
#: (2.67x against 4.00x). A
#: family enumerated only by its expensive members would not show that the
#: ``max`` in the model is doing work.
JSONSCHEMA_ANSWERED: Final = {
    "ratio_worst_del_plus_astral": lambda n: DEL * (n - 4) + WIDE_ASTRAL,
    "printable_two_byte": lambda n: "д" * (n // 2),
    "printable_cjk": lambda n: "日" * (n // 3),
    "printable_cjk_plus_astral": lambda n: "日" * (n // 3 - 2) + WIDE_ASTRAL,
    "plain_ascii": lambda n: "a" * n,
}

#: The one member of family (ii) whose third term dominates everything else, and
#: the fixture any "the model holds" claim has to survive. Named so the arm
#: below can assert it is *in* the family rather than leaving that to the reader.
RATIO_WORST: Final = "ratio_worst_del_plus_astral"


# -- The terms, in isolation ---------------------------------------------------


@pytest.mark.parametrize("kind", PARSE_KINDS)
def test_the_parse_term_is_the_multiple_of_the_wire_bytes_the_model_records(kind: str) -> None:
    """The model's second term, measured where the SDK actually parses.

    :data:`PARSE_TERM` holds each member's figure per version, and each is the
    pin for that exact named body only.

    **Scoped to a single large leaf**, which is the shape this cap is sized for
    and the shape these bodies are. A body of many small values instead pays
    CPython's per-object overhead -- ~46 bytes a value, taking 98,900 short
    strings to 4.87x where one leaf of the same size parses at 1.00x -- which
    these ratios do not include.
    :data:`~theurian.mcp.validation.MAX_PARAMS_NODES` does not bound it, being
    counted after the parse; ``daemon/body_scan.py``'s limit of 201,024 opening
    braces and brackets, commas and strings bounds how many values reach the
    parse (#1256).

    One or two characters decide each widening row, and that is deliberate: those
    bodies are identical but for their last two to six bytes, so a ratio that failed to
    move would mean the widening is not happening rather than that the body is
    different.

    Measured through ``pydantic_core.from_json`` on the raw bytes, which is the
    call ``streamable_http.py`` makes. Measuring ``json.loads`` instead is what
    produced the withdrawn figure that exceeded the whole request's own peak --
    a term of a model cannot exceed the total it is part of.
    """
    expected = _parse_term()[kind]
    filler = "a" * BODY_BYTES
    widest = {
        "one_byte_kind": "",
        "two_byte_kind": WIDE_BMP,
        "four_byte_kind": WIDE_ASTRAL,
        "two_step_widening": WIDE_BMP + WIDE_ASTRAL,
    }[kind]
    raw = _raw_call(filler[: BODY_BYTES - len(widest.encode())] + widest)

    ratio = _peak_of(lambda: pydantic_core.from_json(raw)) / len(raw)

    assert abs(ratio - expected) <= TOLERANCE, (
        f"parsing a {len(raw)}-byte {kind.replace('_', ' ')} body peaks at "
        f"{ratio:.2f}x the wire bytes, not the "
        f"{expected:.2f}x MAX_REQUEST_BODY_BYTES's model records. That term is one "
        f"of the three the recorded rows compose from, so a term that moved makes every one "
        f"of those rows a reading with no model behind it"
    )


@pytest.mark.parametrize("widest", ["", WIDE_ASTRAL])
def test_a_charge_refused_request_holds_twice_the_wire_bytes_beyond_its_parse(
    widest: str, tmp_path: Path
) -> None:
    """Family (i)'s transport term, measured as the difference the model says it is.

    There is no seam to call for this one: the two buffers are
    ``RequestBodyLimitMiddleware``'s ``bytearray`` and the ``bytes`` copy it
    makes itself, both inside code this daemon does not own. So it is measured
    the way the model states it -- what a whole request costs *beyond* its parse
    -- which is also the arithmetic that has to hold for the four recorded rows
    to be ``2 + parse`` rather than four unrelated numbers.

    **The fixture is charge-refused because that is what family (i) *is*, not
    to keep a model alive.** The distinction is the whole reason this module was
    rewritten: an earlier version asserted the same guard while claiming to pin
    *the* memory model, which made a family-specific measurement read as a
    general one and hid the family where it fails. Here the guard is the
    family's definition, the arm's name says which family it holds, and family
    (ii) is pinned separately below.

    :data:`WIDE_BMP` is charged six characters per two wire bytes, so a body a
    tenth of the cap is refused by the charge exactly as an at-cap body is --
    which is what makes this a scaled measurement of the at-cap path rather than
    of a different one.

    Parametrized over the widest code point so the term is shown to be
    *independent* of it: the transport holds 2x whatever the body carries, and
    the parse term is what varies. Asserting it once would not distinguish the
    two.
    """
    query = WIDE_BMP * (MAX_PARAMS_RENDERED_CHARS // 6 + 1 - len(widest)) + widest
    raw = _raw_call(query)
    del query

    with open_client(build_server(ProjectRegistry(path=tmp_path / "p.json")), tmp_path) as (
        client,
        session,
    ):
        client.post("/mcp", content=_raw_call("warm"), headers=headers(session))
        whole = _peak_of(lambda: client.post("/mcp", content=raw, headers=headers(session)))
        answer = client.post("/mcp", content=raw, headers=headers(session))

    parse = _peak_of(lambda: pydantic_core.from_json(raw))
    transport = (whole - parse) / len(raw)

    assert payload(answer)["result"]["isError"] is True, payload(answer)
    assert "characters of content" in payload(answer)["result"]["content"][0]["text"], (
        "this fixture is no longer charge-refused, so it is not a member of family (i) and "
        "this arm is measuring a path it does not describe -- the render term would be live "
        "and unaccounted for"
    )
    assert abs(transport - TRANSPORT_TERM) <= TOLERANCE, (
        f"a charge-refused request peaks at {whole / len(raw):.2f}x its {len(raw)} wire bytes "
        f"and its parse alone at {parse / len(raw):.2f}x, leaving {transport:.2f}x for the "
        f"transport's own buffers -- not the {TRANSPORT_TERM:.2f}x the model records. Either "
        f"a buffer was added or removed between the socket and the parse, or the terms no "
        f"longer compose, in which case the recorded rows are readings rather than a model"
    )


# -- Family (ii): the path the two-term model does not predict -----------------


@pytest.mark.parametrize("shape", sorted(JSONSCHEMA_ANSWERED))
def test_a_jsonschema_answered_request_peaks_where_the_three_term_model_says(
    shape: str, tmp_path: Path
) -> None:
    """Each of family (ii)'s five enumerated members, against the module's expression.

    A body charged under the render budget is *admitted*, and then a keyword
    that interpolates ``{instance!r}`` renders it: a second string at the parsed
    string's PEP 393 width, and a third holding the message. That term exists on
    no family-(i) path, is uncorrelated with the size of the request that
    triggers it, and is what took a legal 3 MB request to 38.04x (3.13 and
    3.14, 2026-12-19).

    Predicted as ``max(parse moment, render moment)`` -- not as a sum, because a
    peak is a maximum over time and the parse's transient buffers are gone
    before the render begins. On CPython 3.13 ``printable_cjk`` shows the ``max``
    is load-bearing: its parse moment is 5.00x and its render moment 4.00x; on
    3.14.10 the render moment is 4.00x against a parse
    moment of 2.67x.

    **Teeth depend on the interpreter**, and that is declared rather than
    implied. Where the ``max`` picks the parse moment, this arm stays green with
    the render term removed. Driven 2026-12-19 at 1dd1430a: removing it from the
    prediction fails 2 of the 5 members on 3.13.18 (``ratio_worst_del_plus_astral``
    and ``plain_ascii``) and all 5 on 3.14.10. The members that stay green on
    3.13 hold the *composition*, not the third term, and giving them teeth is
    gap 3 on https://github.com/theurian/theurian/issues/697.

    The render moment's inputs are the body's own code point count, its PEP 393
    kind and ``len(repr(...))`` -- none of them read from the charge this daemon
    applies, so the prediction cannot agree with the implementation by
    construction.

    Asserted on the tier too, and that assertion is the point of the arm: if a
    fixture stops reaching ``jsonschema`` it has left the family, and a model
    checked against the wrong family is what this module was rewritten for.
    """
    query = JSONSCHEMA_ANSWERED[shape](BODY_BYTES)
    raw = _raw_call(query)
    charged = _rendered_width(query)

    with open_client(build_server(ProjectRegistry(path=tmp_path / "p.json")), tmp_path) as (
        client,
        session,
    ):
        client.post("/mcp", content=_raw_call("warm"), headers=headers(session))
        whole = _peak_of(lambda: client.post("/mcp", content=raw, headers=headers(session)))
        answer = client.post("/mcp", content=raw, headers=headers(session))

    parse = _peak_of(lambda: pydantic_core.from_json(raw))
    text = payload(answer)["result"]["content"][0]["text"]
    predicted = max(2 * len(raw) + parse, _render_moment(query, len(raw))) / len(raw)

    assert charged <= MAX_PARAMS_RENDERED_CHARS, (
        f"{shape} is charged {charged} against a {MAX_PARAMS_RENDERED_CHARS} budget, so the "
        f"charge refuses it and it is a member of family (i), not this one. A family-(ii) "
        f"fixture that drifts into family (i) is exactly how the third term went unmeasured"
    )
    assert "characters of content" not in text, (
        f"{shape} met the charge refusal rather than jsonschema, so no instance was rendered "
        f"and the third term is absent from this measurement: {text}"
    )
    assert "maxLength" in text, (
        f"{shape} was not answered by the keyword this arm needs -- only a keyword that "
        f"interpolates the instance builds the string being priced: {text}"
    )
    assert abs(whole / len(raw) - predicted) <= TOLERANCE, (
        f"a {shape} request peaks at {whole / len(raw):.2f}x its {len(raw)} wire bytes; the "
        f"model predicts {predicted:.2f}x from max(parse moment "
        f"{(2 * len(raw) + parse) / len(raw):.2f}x, render moment "
        f"{_render_moment(query, len(raw)) / len(raw):.2f}x). Either jsonschema stopped "
        f"rendering the instance, or it renders more of it than the record says, or a buffer "
        f"moved -- and the recorded per-request ceiling moves with it"
    )


def test_family_two_del_plus_astral_is_predicted_above_the_largest_pinned_composition() -> None:
    """The claim the withdrawn two-term model made false, stated as arithmetic.

    The earlier version of this module pinned family (i)'s composition while
    excluding the family that breaks it. This arm is the one that would have
    caught it: the ratio-worst member of family (ii) is predicted -- from its own
    code points, kind and repr, with no measurement in the loop -- to exceed the
    largest composition the pins hold, ``max(PARSE_TERM row) + TRANSPORT_TERM``.

    Prediction only, deliberately. It runs no request and needs no daemon, so it
    cannot be made to pass by a fixture that quietly stops reaching
    ``jsonschema``; it fails if the arithmetic of the third term stops being
    what the record says. The measured counterpart is the parametrized arm
    above.
    """
    query = JSONSCHEMA_ANSWERED[RATIO_WORST](BODY_BYTES)
    wire = len(_raw_call(query))

    predicted = _render_moment(query, wire) / wire
    largest_pinned_composition = max(_parse_term().values()) + TRANSPORT_TERM

    assert RATIO_WORST in JSONSCHEMA_ANSWERED, RATIO_WORST
    assert predicted > largest_pinned_composition, (
        f"the ratio-worst family-(ii) shape is predicted at {predicted:.2f}x the wire bytes "
        f"and the largest composition the pins hold at {largest_pinned_composition:.2f}x. The "
        f"record says the first exceeds the second, and a model that no longer produces that is "
        f"back to describing the memory cost as a function of the body's widest code point "
        f"alone, which is the claim family (ii) is the counterexample to"
    )


# -- The other recorded ceiling: the charge's own chunked transient -------------


def test_the_chunked_transient_stays_under_its_ceiling_at_the_worst_leaf() -> None:
    """``_CHUNK_CODE_POINTS * (10 + 1) * 4``, driven where both its terms are live.

    The bound has two terms because the line builds two strings per slice: the
    concatenation ``'"' + value[...]`` and the ``repr`` of it. Both can sit in
    PEP 393's 4-byte kind at once, so the ceiling is eleven characters per code
    point at four bytes each -- not the ``* 10 * 4`` an earlier record priced,
    which counted the repr output and omitted the concatenation.

    **The worst leaf needs two different characters, and that is why the old
    corroborations could not find the ceiling.** Non-printable *astral* filler
    makes ``repr`` emit ten characters per code point; one *printable* astral
    forces both strings into the widest kind. The figures that used to
    corroborate the bound -- 0.04 and 0.15 MiB -- were taken over dense U+007F,
    which renders four characters per code point rather than ten and lands at
    **0.11x of this ceiling**. A fixture nine times under the bound cannot say
    whether the bound is right.

    Recomputed from the live constant, so raising ``_CHUNK_CODE_POINTS`` raises
    what this admits by exactly the factor the record says it should. The margin
    is the two ``str`` object headers the payload arithmetic does not count.
    """
    ceiling = _CHUNK_CODE_POINTS * (10 + 1) * 4

    peak = _chunked_peak_in_child()

    assert peak <= ceiling + 4096, (
        f"the chunked transient peaks at {peak} bytes over a leaf of non-printable astral "
        f"characters carrying one printable astral, past the {ceiling}-byte ceiling "
        f"`_CHUNK_CODE_POINTS * (10 + 1) * 4` records ({peak / ceiling:.2f}x). That leaf is "
        f"the worst the fallback can be handed -- ten rendered characters per code point, "
        f"both strings in the 4-byte kind -- so a ceiling it exceeds is not a ceiling"
    )
    assert peak > ceiling * 0.9, (
        f"the chunked transient peaks at {peak} bytes, only {peak / ceiling:.2f}x the "
        f"{ceiling}-byte ceiling, over what is supposed to be the worst leaf the fallback "
        f"can be handed. A fixture well under the bound cannot tell a correct ceiling from "
        f"one that is too generous -- which is how `* 10 * 4` survived on a dense-U+007F "
        f"leaf measuring 0.11x of it"
    )


def test_the_chunked_transient_is_not_charged_for_another_threads_allocations() -> None:
    """Another thread's allocations must not move the child's reading (#943).

    Under pytest-xdist a receiver thread allocates in the worker while a test
    runs; an in-process window charged the arm for it, and the arm went red
    once on CI (see :func:`_peak_of`). Here four threads allocate and free a
    64 KiB ``bytearray`` in a loop across the second reading -- more than one
    ``runtests`` message at the 2026-10-14 suite size, about 42 KB. This holds
    :func:`_chunked_peak_in_child`, not the arm's use of it.
    """
    baseline = _chunked_peak_in_child()
    # Four threads so one is always waiting for the GIL when the window opens.
    stop = threading.Event()
    running = threading.Event()

    def allocate() -> None:
        while not stop.is_set():
            running.set()
            held = bytearray(64 * 1024)
            del held

    noisy = [threading.Thread(target=allocate, daemon=True) for _ in range(4)]
    switch = sys.getswitchinterval()
    try:
        sys.setswitchinterval(1e-6)
        for thread in noisy:
            thread.start()
        assert running.wait(timeout=5)
        perturbed = _chunked_peak_in_child()
    finally:
        stop.set()
        for thread in noisy:
            if thread.is_alive():
                thread.join()
        sys.setswitchinterval(switch)

    assert perturbed == baseline


def test_the_chunked_arm_takes_its_peak_from_the_child_helper() -> None:
    """The arm's ``peak`` must come from ``_chunked_peak_in_child``, never ``_peak_of`` (#943).

    The helper's own test cannot see the arm reverting to the in-process window.
    The key is the arm's source: the value assigned to ``peak`` is a call of the
    helper, and ``_peak_of`` is not called anywhere in the function. A rename,
    alias or indirection of either call is outside the key.
    """
    arm = ast.parse(
        inspect.getsource(test_the_chunked_transient_stays_under_its_ceiling_at_the_worst_leaf)
    )
    assigned = [
        node.value
        for node in ast.walk(arm)
        if isinstance(node, ast.Assign)
        and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["peak"]
    ]
    called = {
        n.func.id for n in ast.walk(arm) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }

    assert len(assigned) == 1
    assert (
        isinstance(assigned[0], ast.Call)
        and getattr(assigned[0].func, "id", None) == "_chunked_peak_in_child"
    )
    assert "_peak_of" not in called


@pytest.mark.parametrize("flag", ["-I", "-S", "-B"])
def test_a_child_spawned_without_an_isolation_flag_is_refused(flag: str) -> None:
    """Drives the spawn, the child's report and the parent's refusal together (#943)."""
    flags = tuple(f for f in ("-I", "-S", "-B") if f != flag)

    with pytest.raises(AssertionError, match=f"without {flag}"):
        _chunked_peak_in_child(flags)


def test_a_child_that_imports_another_theurian_is_refused(tmp_path: Path) -> None:
    from theurian.mcp import validation

    shutil.copytree(
        Path(validation.__file__).parents[1],
        tmp_path / "theurian",
        ignore=shutil.ignore_patterns("__pycache__"),
    )

    with pytest.raises(AssertionError, match="imported theurian from"):
        _chunked_peak_in_child(first_path=str(tmp_path))


# -- #1256 and #1257: bodies refused before the parse ----------------------------

#: A whole-request bound on the five faces below only, each posted on this
#: module's 2025-06-18 session and refused before the parse: the 200.1 MiB
#: ADR-0031 records for a render-charge-refused leaf at the body cap, which
#: #1256's ruling (2026-12-19) set for them. It bounds no body the scan admits.
PRE_PARSE_CEILING: Final = int(200.1 * 2**20)


def _empty_objects(room: int) -> bytes:
    return b"[" + b",".join([b"{}"] * ((room - 1) // 3)) + b"]"


def _del_then_astral(room: int) -> bytes:
    return b'"' + DEL.encode() * (room - 6) + WIDE_ASTRAL.encode() + b'"'


#: The five faces #1256 and #1257 reported: a skeleton, what fills its ``"@"`` to
#: the body cap, and the refusal the scan answers it with.
PRE_PARSE_FACES: Final[dict[str, tuple[Callable[[], bytes], Callable[[int], bytes], str]]] = {
    "empty objects in arguments.query": (lambda: _raw_call("@"), _empty_objects, VALUES_REFUSAL),
    "empty objects as a top-level member": (
        lambda: _raw_call(x="@"),
        _empty_objects,
        VALUES_REFUSAL,
    ),
    "an over-budget ASCII leaf then empty objects": (
        lambda: _raw_call(["a" * (MAX_PARAMS_RENDERED_CHARS + 1), "@"]),
        _empty_objects,
        VALUES_REFUSAL,
    ),
    "a DEL then astral leaf in params.name": (
        lambda: _raw_call(name="@"),
        _del_then_astral,
        STRING_REFUSAL,
    ),
    "a DEL then astral leaf in id": (lambda: _raw_call(id="@"), _del_then_astral, STRING_REFUSAL),
}


@pytest.mark.parametrize("face", sorted(PRE_PARSE_FACES))
def test_a_face_of_1256_or_1257_is_refused_before_the_parse_under_the_ceiling(
    face: str, tmp_path: Path
) -> None:
    """AC1-AC5. The scan's refusal, rather than ``_unbounded``'s or the SDK's, is
    what shows the body was never parsed. #1257's ``id`` face was the SDK echoing
    the leaf back as the response's ``id``."""
    build, fill, refusal = PRE_PARSE_FACES[face]
    skeleton = build()
    raw = skeleton.replace(b'"@"', fill(MAX_REQUEST_BODY_BYTES - len(skeleton) + 3), 1)
    assert MAX_REQUEST_BODY_BYTES - 3 <= len(raw) <= MAX_REQUEST_BODY_BYTES, len(raw)

    with open_client(build_server(ProjectRegistry(path=tmp_path / "p.json")), tmp_path) as (
        client,
        session,
    ):
        client.post("/mcp", content=_raw_call("warm"), headers=headers(session))
        whole = _peak_of(lambda: client.post("/mcp", content=raw, headers=headers(session)))
        answer = client.post("/mcp", content=raw, headers=headers(session))

    assert answer.status_code == 400, answer.text[:300]
    assert answer.json() == refusal_envelope(refusal)
    for spelling in (DEL.encode(), b"\\u007f", WIDE_ASTRAL.encode(), b"\\ud83d"):
        assert spelling not in answer.content.lower(), spelling
    assert whole <= PRE_PARSE_CEILING, (
        f"{face} at the body cap peaks at {whole / 2**20:.1f} MiB, past the "
        f"{PRE_PARSE_CEILING / 2**20:.1f} MiB the refused faces are held to"
    )


#: Per path: whether the post carries the token, its status, and how many times
#: it is scanned. ``build_app``'s router hands ``/nope`` to the MCP mount;
#: unscanned, the SDK app's router would answer it with its 404. ``/mcp%0A`` has
#: two answers:
#: Starlette 1.10.0 (``uv.lock``) matches the mount's pattern with ``$``, which
#: accepts a trailing newline, so the scan refuses it; 1.11.2 anchors with ``\Z``,
#: so ``build_app``'s own router answers a plain-text 404 and the SDK app never
#: sees the body. Either way the body is not parsed unscanned.
REFUSED_PATHS: Final = {
    "/mcp%0A": (True, 400, 1),
    "/nope": (True, 400, 1),
    "/health": (False, 401, 0),
}


@pytest.mark.parametrize("path", sorted(REFUSED_PATHS))
def test_a_refused_body_is_refused_on_every_path_the_router_might_route(
    path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1261 round 2's HIGHs: an exact ``/mcp`` compare let this body to
    ``/mcp%0A`` reach the SDK's parse, and exempting ``/health`` for every
    method let an unauthenticated ``POST`` there reach the scan."""
    authenticated, status, scans = REFUSED_PATHS[path]
    build, fill, refusal = PRE_PARSE_FACES["empty objects in arguments.query"]
    skeleton = build()
    raw = skeleton.replace(b'"@"', fill(MAX_REQUEST_BODY_BYTES - len(skeleton) + 3), 1)
    spy = Mock(wraps=scan)
    monkeypatch.setattr("theurian.daemon.server.scan", spy)

    with open_client(build_server(ProjectRegistry(path=tmp_path / "p.json")), tmp_path) as (
        client,
        session,
    ):
        sent = headers(session) if authenticated else {}
        spy.reset_mock()
        answer = client.post(path, content=raw, headers=sent)
        scanned = spy.call_count
        whole = _peak_of(lambda: client.post(path, content=raw, headers=sent))

    if path == "/mcp%0A" and scanned == 0:
        # Unscanned is safe only as a Starlette router 404, at either layer: it
        # means no handler read the body, while the SDK's handler answers JSON or SSE.
        assert (answer.status_code, answer.text) == (404, "Not Found"), answer.text[:300]
        assert answer.headers["content-type"].startswith("text/plain")
    else:
        assert (answer.status_code, scanned) == (status, scans), answer.text[:300]
        if authenticated:
            assert answer.json() == refusal_envelope(refusal)
    assert whole <= 2**20, f"a refused body to {path} peaks at {whole / 2**20:.1f} MiB"


def _hidden_from_a_byte_scan(encoding: str) -> bytes:
    """A ``ping`` carrying a list of ``{}`` that a byte scan reads as strings,
    near the body cap.

    In UTF-16 and UTF-32 a JSON ``"∀"`` holds three ``"`` bytes, U+2200 encoding
    with a 0x22 byte, so to a byte scan each one leaves a string state the
    opposite of how it found it. The ``{}`` between the two in each period sit in
    what the scan reads as one string, short enough to pass the envelope cap.
    """
    toggle = '"∀"'
    hidden = (MAX_ENVELOPE_STRING_BYTES - 16) // len(",{}".encode(encoding))
    period = toggle + ",{}" * hidden + "," + toggle + ","
    head, tail = '{"jsonrpc":"2.0","id":1,"method":"ping","x":[', '"a"]}'
    room = MAX_REQUEST_BODY_BYTES - len((head + tail).encode(encoding))
    return (head + period * (room // len(period.encode(encoding))) + tail).encode(encoding)


#: Posts the body in ``argv[2]/body`` on the SDK's 2026-07-28 path, whose parse is
#: ``json.loads``, and reports the request's peak and answer.
_PRE_PARSE_PEAK_CHILD: Final = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
import gc, tracemalloc
from pathlib import Path
from theurian.application.project_service import ProjectRegistry
from theurian.daemon.runner import build_server
from theurian.mcp import validation
from mcp_wire_session import headers, open_client

data = Path(sys.argv[2])
raw = (data / "body").read_bytes()
with open_client(build_server(ProjectRegistry(path=data / "p.json")), data) as (client, session):
    sent = {**headers(session), "MCP-Protocol-Version": "2026-07-28"}
    client.post("/mcp", content=raw[:64], headers=sent)
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    answer = client.post("/mcp", content=raw, headers=sent)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
flags = sys.flags
print(json.dumps({"file": validation.__file__, "isolated": flags.isolated, "no_site": flags.no_site,
                  "dont_write_bytecode": flags.dont_write_bytecode, "peak": peak,
                  "status": answer.status_code, "body": answer.text}))
"""


def _pre_parse_peak_in_child(raw: bytes, data: Path) -> dict[str, Any]:
    """Whole-request peak of posting ``raw``, in a child that runs nothing else.

    In-process, a 0.1 MiB bound sat less than one pytest-xdist ``runtests``
    message above the reading (:func:`_peak_of`). The first post warms the
    refusal path with ``raw``'s first 64 bytes.
    """
    from theurian.mcp import validation

    (data / "body").write_bytes(raw)
    paths = [
        str(Path(validation.__file__).parents[2]),
        str(Path(__file__).parents[1]),
        *site.getsitepackages(),
    ]
    argv = [sys.executable, "-I", "-S", "-B", "-c", _PRE_PARSE_PEAK_CHILD, json.dumps(paths)]
    done = subprocess.run(  # noqa: S603 - argv is module-owned, never user input
        [*argv, str(data)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={**os.environ, "HOME": str(data), "THEURIAN_DATA_DIR": str(data)},
    )
    assert done.returncode == 0, f"the child exited {done.returncode}: {done.stderr}"
    report: dict[str, Any] = json.loads(done.stdout)
    _refuse_unclean(report, validation.__file__)
    return report


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-32-le"])
def test_a_utf16_or_utf32_body_is_refused_before_it_is_decoded(
    encoding: str, tmp_path: Path
) -> None:
    """WatchDog 2026-12-19. ``json.loads`` decodes UTF-16 and UTF-32, so the scan
    refuses a NUL byte rather than misread their tokens. Unrefused, the same
    bodies peak at 213.8 MiB (UTF-32) and 378.1 MiB (UTF-16); the refusal reads
    91.0-91.4 KB on 3.13 and 99.3-99.7 KB on 3.14 in the child process. 1 MiB
    separates the two by two orders of magnitude and leaves CI headroom."""
    raw = _hidden_from_a_byte_scan(encoding)
    assert len(raw) > MAX_REQUEST_BODY_BYTES - 2 * MAX_ENVELOPE_STRING_BYTES, len(raw)
    assert len(raw) <= MAX_REQUEST_BODY_BYTES, len(raw)
    assert raw.decode(encoding).count("{}") > MAX_PARAMS_NODES

    report = _pre_parse_peak_in_child(raw, tmp_path)

    assert report["status"] == 400, report["body"][:300]
    assert json.loads(report["body"]) == refusal_envelope(ENCODING_REFUSAL)
    assert report["peak"] <= 2**20, (
        f"a {encoding} body at the cap peaks at {report['peak']} bytes before its refusal, "
        f"past 1 MiB"
    )


def test_the_scan_allocates_under_a_mebibyte_over_an_escape_dense_leaf() -> None:
    r"""Every second wire byte of this 8 MiB leaf is an escape. The textbook
    string regex ``"[^"\\]*(?:\\.[^"\\]*)*"`` peaked at 285.6 MiB tokenizing the
    DoR's 8 MiB string of ``,{["``, and at 556.50 MiB tokenizing this body on
    CPython 3.13.18 and 3.14.10 (2026-12-19); the shipped one at 0.00 MiB."""
    raw = _raw_call('"' * (4 * 2**20))
    assert raw.count(b'\\"') == 4 * 2**20

    peak = _peak_of(lambda: scan(raw))

    assert scan(raw) is None
    assert peak <= 2**20, f"scanning an 8 MiB escape-dense leaf peaks at {peak / 2**20:.1f} MiB"
