"""Measure ``knowledge.trace``'s duration (row 3) and rows read (row 6), ADR-0040 decision 9.

Command line, from the repository root::

    PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B tools/measure/trace_two_corpora_timing.py \
        [--n-direct 1000] [--n-wire 200] [--skip-timing] [--dogfood-db PATH --dogfood-project ID]

Instrument: ``time.perf_counter_ns`` on both sides of every comparison (row 3); a
``row_factory`` on the connection ``open_read_connection`` returns, counting every row the
store materialises (row 6, the mechanism of ``test_mcp_tools._RowMeter``). Nothing here asserts
a number. It asserts only preconditions: the A and B responses are byte-identical, W is read
exactly once in A, and the row meter counts a known non-zero read.

Row 3. For each k in 1..4 a corpus pair is built through the real CLI (``HOME`` and
``THEURIAN_DATA_DIR`` redirected): a visible chain ``c0 - c1 - c2 - c3 - c4`` of relations,
and a recorded edge from ``c(k-1)`` to W in both. A alone holds W (a draft) and the relation
``c(k-1) depends_on W``, so W sits at hop k and the trace runs with depth k. The two sides are
interleaved call by call, the order alternating, after a warmup. Channels: ``direct`` times
the handler's body (open the store, build the gates, ``run_trace``); ``wire`` times a
``knowledge.trace`` ``tools/call`` round trip through ``mcp_session``.

Row 6. Rows read per request: the dogfood database (``--dogfood-db``, built by the real CLI in a
scratch clone), and a synthetic pair at the decision-7 bound: a start with 130 visible
neighbours (more than ``MAX_NODES``), plus 100 withheld drafts related to it in A alone and
edges naming 5 of them in both. Counted in A and B, with ``100 x largest stored fan-out``.
"""

# ruff: noqa: SLF001, PLR0913, PLR0917 -- reuses the integration test's private pair builders
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

REPO: Final = Path(__file__).resolve().parents[2]
for _tests in ("packages/theurian-core/tests", "packages/theurian-core/tests/integration"):
    sys.path.insert(0, str(REPO / _tests))  # the pair builder's helpers live there

import test_knowledge_trace as tkt  # noqa: E402
from git_harness import commit_migrations  # noqa: E402
from mcp_wire_session import mcp_session  # noqa: E402

from theurian.application.authorization import StaticAuthorizationProvider  # noqa: E402
from theurian.application.project_service import ProjectRegistry  # noqa: E402
from theurian.daemon.runner import build_server  # noqa: E402
from theurian.domain.context import RequestContext  # noqa: E402
from theurian.domain.enums import TraceNodeType  # noqa: E402
from theurian.domain.identifiers import ItemId, ProjectId  # noqa: E402
from theurian.domain.specification import TraceNode  # noqa: E402
from theurian.infrastructure.sqlite import store as store_module  # noqa: E402, TID251
from theurian.infrastructure.sqlite.connection import (  # noqa: E402, TID251
    open_read_connection,
    write_transaction,
)
from theurian.infrastructure.sqlite.store import (  # noqa: E402, TID251
    SqliteCanonicalStore,
    SqliteWriter,
)
from theurian.mcp.tools import _trace_gates  # noqa: E402
from theurian.mcp.trace import (  # noqa: E402
    DEFAULT_DEPTH,
    MAX_DEPTH,
    MAX_EDGES,
    MAX_NODES,
    TraceDirection,
    run_trace,
)

PROJECT: Final = tkt.PROJECT
SENSITIVITIES: Final = StaticAuthorizationProvider().deployment_grant().sensitivities
WARMUP: Final = 20
CHAIN: Final = tuple(f"architecture.c{j}" for j in range(MAX_DEPTH + 1))
VISIBLE_NEIGHBOURS: Final = 130
WITHHELD_NEIGHBOURS: Final = 100
WITHHELD_WITH_EDGES: Final = 5
SYNTH_START: Final = "architecture.start"


def _slug(item_id: str) -> str:
    return item_id.split(".", 1)[1]


# -- the pair builders ---------------------------------------------------------------------


def _build(
    base: Path,
    shared_items: list[tuple[str, str]],  # (slug, status)
    shared_relations: list[tuple[str, str, str]],
    withheld_items: list[str],  # draft slugs, held by A alone
    withheld_relations: list[tuple[str, str, str]],
    edges: list[Any],
    *,
    holds_w: bool,
) -> ProjectRegistry:
    """``tkt._project``, over a corpus of its own: shared rows, A's extra rows, shared edges."""
    shared = tkt._migration(
        "01K1AAAAAA01234567890ABCDE",
        "".join(tkt._item(s, i, status) for i, (s, status) in enumerate(shared_items))
        + "".join(tkt._relation(a, t, b) for a, t, b in shared_relations),
    )
    extra = tkt._migration(
        "01K1ZAAAAA01234567890ABCDE",
        "".join(tkt._item(s, 5_000 + i, "draft") for i, s in enumerate(withheld_items))
        + "".join(tkt._relation(a, t, b) for a, t, b in withheld_relations),
    )
    slugs = [s for s, _ in shared_items] + (withheld_items if holds_w else [])
    with tkt._cli(base) as root:
        subprocess.run(["git", "init", "-q", "-b", "main"], check=True, capture_output=True)  # noqa: S607
        tkt._run("init")
        for slug in slugs:
            (root / f".theurian/knowledge/architecture/{slug}.md").write_text(tkt._body(slug))
        migrations = root / ".theurian/migrations"
        (migrations / "01K1AAAAAA01234567890ABCDE-shared.yaml").write_text(shared)
        if holds_w:
            (migrations / "01K1ZAAAAA01234567890ABCDE-withheld.yaml").write_text(extra)
        tkt._run("project", "register")
        commit_migrations(root)
        tkt._run("migrate", "apply")
    registry = ProjectRegistry.default(base / "datadir")
    with write_transaction(tkt._database(registry), base / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for edge in edges:
            writer.add_traceability_edge(edge)
        writer.record_walk(*tkt.WALK)
    return registry


def _chain_pair(base: Path, k: int) -> tuple[ProjectRegistry, ProjectRegistry]:
    """A holds W at hop ``k`` of the chain; both hold the edge ``c(k-1) -> W``."""
    items = [(_slug(c), "approved") for c in CHAIN]
    relations = [(CHAIN[j], "related_to", CHAIN[j + 1]) for j in range(MAX_DEPTH)]
    edges = [tkt._edge(1, tkt._knowledge(CHAIN[k - 1]), tkt._knowledge(tkt.W))]
    withheld = [(CHAIN[k - 1], "depends_on", tkt.W)]
    a = _build(base / "a", items, relations, [_slug(tkt.W)], withheld, edges, holds_w=True)
    b = _build(base / "b", items, relations, [_slug(tkt.W)], withheld, edges, holds_w=False)
    return a, b


def _synthetic_pair(base: Path) -> tuple[ProjectRegistry, ProjectRegistry]:
    """A start with 130 visible neighbours; A alone adds 100 withheld drafts related to it.

    The withheld ids sort before the visible ones (the relation listing orders by target id),
    so a walk that reads them spends its gate reads on them first.
    """
    visible = [f"architecture.v{n:03d}" for n in range(VISIBLE_NEIGHBOURS)]
    withheld = [f"architecture.aw{n:03d}" for n in range(WITHHELD_NEIGHBOURS)]
    items = [(_slug(SYNTH_START), "approved"), *((_slug(v), "approved") for v in visible)]
    relations = [(SYNTH_START, "related_to", v) for v in visible]
    extra = [(SYNTH_START, "related_to", w) for w in withheld]
    edges = [
        tkt._edge(n + 1, tkt._knowledge(SYNTH_START), tkt._knowledge(w))
        for n, w in enumerate(withheld[:WITHHELD_WITH_EDGES])
    ]
    a = _build(
        base / "a", items, relations, [_slug(w) for w in withheld], extra, edges, holds_w=True
    )
    b = _build(
        base / "b", items, relations, [_slug(w) for w in withheld], extra, edges, holds_w=False
    )
    return a, b


# -- one request ---------------------------------------------------------------------------


def _trace(database: Path, start: str, depth: int, project: str = PROJECT) -> dict[str, Any]:
    """The body of the ``knowledge.trace`` handler: open the store, the gates, ``run_trace``."""
    context = RequestContext(project_id=ProjectId(project))
    with SqliteCanonicalStore(database) as store:
        verdicts, read_endpoint, relation_visible = _trace_gates(store, context, SENSITIVITIES)
        return run_trace(
            store,
            context,
            start=TraceNode(TraceNodeType.KNOWLEDGE, start),
            direction=TraceDirection.BOTH,
            edge_type=None,
            depth=depth,
            verdicts=verdicts,
            read_endpoint=read_endpoint,
            relation_visible=relation_visible,
            refuse_start=tkt._withheld_start,
        )


def _holds_item(database: Path, item: str) -> bool:
    with contextlib.closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        found = connection.execute(
            "SELECT 1 FROM knowledge_items WHERE item_id = ?", (item,)
        ).fetchone()
    return found is not None


def _endpoint_reads(database: Path, start: str, depth: int, item: str) -> int:
    """How many times ``get_item_exact_metadata`` is called for ``item`` in one request."""
    calls: list[str] = []
    real = SqliteCanonicalStore.get_item_exact_metadata

    def counting(self: SqliteCanonicalStore, context: RequestContext, item_id: ItemId) -> Any:
        calls.append(item_id.value)
        return real(self, context, item_id)

    SqliteCanonicalStore.get_item_exact_metadata = counting  # type: ignore[method-assign]
    try:
        _trace(database, start, depth)
    finally:
        SqliteCanonicalStore.get_item_exact_metadata = real  # type: ignore[method-assign]
    return calls.count(item)


# -- row 3 ---------------------------------------------------------------------------------


def _mad(values: list[int]) -> float:
    median = statistics.median(values)
    return statistics.median(abs(v - median) for v in values)


def _report(channel: str, k: int, a: list[int], b: list[int]) -> None:
    ma, mb = statistics.median(a), statistics.median(b)
    delta = ma - mb
    noise = max(_mad(a), _mad(b))
    ratio = abs(delta) / noise if noise else float("inf")
    print(
        f"{channel:6} k={k} N={len(a)}/{len(b)}  median A={ma / 1e3:10.1f} us  "
        f"B={mb / 1e3:10.1f} us  delta(A-B)={delta / 1e3:+9.1f} us  "
        f"MAD={_mad(a) / 1e3:.1f}/{_mad(b) / 1e3:.1f} us  |delta|/MAD={ratio:.2f}"
    )


def _interleaved(call_a: Any, call_b: Any, n: int) -> tuple[list[int], list[int]]:
    a_ns: list[int] = []
    b_ns: list[int] = []
    for i in range(n + WARMUP):
        order = (("a", call_a), ("b", call_b)) if i % 2 == 0 else (("b", call_b), ("a", call_a))
        took = {}
        for side, call in order:
            start = time.perf_counter_ns()
            call()
            took[side] = time.perf_counter_ns() - start
        if i >= WARMUP:
            a_ns.append(took["a"])
            b_ns.append(took["b"])
    return a_ns, b_ns


def _wire_call(call: Any, k: int) -> Any:
    def one() -> dict[str, Any]:
        answer = call("knowledge.trace", {"projectId": PROJECT, "startId": CHAIN[0], "depth": k})
        if answer["result"]["isError"]:
            raise SystemExit(f"expected a trace: {answer}")
        return answer["result"]["structuredContent"]  # type: ignore[no-any-return]

    return one


def _row3(scratch: Path, n_direct: int, n_wire: int) -> None:
    for k in range(1, MAX_DEPTH + 1):
        a, b = _chain_pair(scratch / f"chain{k}", k)
        db_a, db_b = tkt._database(a), tkt._database(b)

        resp_a, resp_b = _trace(db_a, CHAIN[0], k), _trace(db_b, CHAIN[0], k)
        if json.dumps(resp_a, sort_keys=True) != json.dumps(resp_b, sort_keys=True):
            raise SystemExit(f"k={k}: the A and B responses differ")
        if tkt.W in json.dumps(resp_a):
            raise SystemExit(f"k={k}: W is shown, so this measures a visible node")
        if _holds_item(db_a, tkt.W) is not True or _holds_item(db_b, tkt.W) is not False:
            raise SystemExit(f"k={k}: W must be a stored row in A and absent from B")
        reads_a = _endpoint_reads(db_a, CHAIN[0], k, tkt.W)
        reads_b = _endpoint_reads(db_b, CHAIN[0], k, tkt.W)
        if reads_a != 1:
            raise SystemExit(f"k={k}: W was read {reads_a} times in A, not once")
        print(
            f"precondition k={k}: A and B responses byte-identical, W absent from both; "
            f"W stored in A only; endpoint reads per request A={reads_a} B={reads_b}; "
            f"nodes={len(resp_a['nodes'])} edges={len(resp_a['edges'])} "
            f"relations={len(resp_a['relations'])}"
        )
        for label, db in (("A", db_a), ("B", db_b)):
            rows, split, _ = _rows_read(db, CHAIN[0], k)
            print(f"split k={k} {label}: rows read={rows}  {split}")

        _report(
            "direct",
            k,
            *_interleaved(
                lambda a=db_a, k=k: _trace(a, CHAIN[0], k),
                lambda b=db_b, k=k: _trace(b, CHAIN[0], k),
                n_direct,
            ),
        )
        if n_wire:
            with (
                mcp_session(build_server(a), scratch / f"wire-a{k}") as call_a,
                mcp_session(build_server(b), scratch / f"wire-b{k}") as call_b,
            ):
                one_a, one_b = _wire_call(call_a, k), _wire_call(call_b, k)
                if json.dumps(one_a(), sort_keys=True) != json.dumps(one_b(), sort_keys=True):
                    raise SystemExit(f"k={k}: the wire A and B responses differ")
                _report("wire", k, *_interleaved(one_a, one_b, n_wire))


# -- row 6 ---------------------------------------------------------------------------------


class _RowMeter:
    """``test_mcp_tools._RowMeter``: rows the store materialises, counted at the connection."""

    def __init__(self) -> None:
        self.rows = 0

    def factory(self, cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> sqlite3.Row:
        self.rows += 1
        return sqlite3.Row(cursor, row)


@contextlib.contextmanager
def _metered() -> Iterator[_RowMeter]:
    meter = _RowMeter()
    real_open = open_read_connection

    def traced(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connection.row_factory = meter.factory
        return connection

    original = store_module.open_read_connection  # type: ignore[attr-defined]
    setattr(store_module, "open_read_connection", traced)  # noqa: B010
    try:
        yield meter
    finally:
        setattr(store_module, "open_read_connection", original)  # noqa: B010


def _counts(database: Path) -> dict[str, int]:
    uri = f"file:{database}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ("knowledge_items", "knowledge_relations", "traceability_edges")
        }


def _fan_out(database: Path) -> int:
    """The largest number of stored relation or edge rows naming one node."""
    uri = f"file:{database}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        rows = connection.execute(
            "SELECT MAX(n) FROM (SELECT COUNT(*) n FROM (SELECT source_item_id id FROM "
            "knowledge_relations UNION ALL SELECT target_item_id FROM knowledge_relations "
            "UNION ALL SELECT source_id FROM traceability_edges UNION ALL SELECT target_id "
            "FROM traceability_edges) GROUP BY id)"
        ).fetchone()
    return int(rows[0] or 0)


def _positive_control(database: Path, project: str, item: str) -> None:
    """The meter must count a read whose size is known, before any count is reported."""
    uri = f"file:{database}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        stored = connection.execute(
            "SELECT COUNT(*) FROM knowledge_relations WHERE project_id = ? "
            "AND (source_item_id = ? OR target_item_id = ?)",
            (project, item, item),
        ).fetchone()[0]
    with _metered() as meter, SqliteCanonicalStore(database) as store:
        listed = store.list_relations_by_literal_id(
            RequestContext(project_id=ProjectId(project)), ItemId(item)
        )
    if stored == 0 or meter.rows < stored or len(listed) != stored:
        raise SystemExit(f"positive control failed: stored={stored} meter={meter.rows}")
    print(f"positive control: {item} has {stored} relation rows; the meter counted {meter.rows}")


_SPLIT: Final = (
    "list_relations_by_literal_id",
    "list_traceability_edges",
    "get_item_exact_metadata",
    "walk_record",
)


def _rows_read(
    database: Path, start: str, depth: int, project: str = PROJECT
) -> tuple[int, str, dict[str, Any]]:
    """Rows read, and each ``_SPLIT`` method's rows: the meter's delta across its calls."""
    rows = dict.fromkeys(_SPLIT, 0)
    endpoints: list[str] = []
    real = {name: getattr(SqliteCanonicalStore, name) for name in _SPLIT}
    with _metered() as meter:

        def metering(name: str) -> Any:
            def call(self: SqliteCanonicalStore, *args: Any, **kwargs: Any) -> Any:
                before = meter.rows
                try:
                    return real[name](self, *args, **kwargs)
                finally:
                    rows[name] += meter.rows - before
                    if name == "get_item_exact_metadata":
                        endpoints.append(args[1].value)

            return call

        for name in _SPLIT:
            setattr(SqliteCanonicalStore, name, metering(name))
        try:
            response = _trace(database, start, depth, project)
        finally:
            for name in _SPLIT:
                setattr(SqliteCanonicalStore, name, real[name])
    split = "  ".join(f"{name}={rows[name]}" for name in _SPLIT)
    return (
        meter.rows,
        f"{split}  other={meter.rows - sum(rows.values())}  gate calls={len(endpoints)}  "
        f"distinct endpoint ids={len(set(endpoints))}",
        response,
    )


def _row6_synthetic(scratch: Path) -> None:
    a, b = _synthetic_pair(scratch / "synthetic")
    db_a, db_b = tkt._database(a), tkt._database(b)
    _positive_control(db_a, PROJECT, SYNTH_START)
    for label, db in (("A", db_a), ("B", db_b)):
        print(f"synthetic {label} holds {_counts(db)}  largest fan-out {_fan_out(db)}")
    for depth in (DEFAULT_DEPTH, MAX_DEPTH):
        rows_a, split_a, resp_a = _rows_read(db_a, SYNTH_START, depth)
        rows_b, split_b, resp_b = _rows_read(db_b, SYNTH_START, depth)
        same = json.dumps(resp_a, sort_keys=True) == json.dumps(resp_b, sort_keys=True)
        bound_a, bound_b = MAX_NODES * _fan_out(db_a), MAX_NODES * _fan_out(db_b)
        print(
            f"synthetic depth={depth}: rows read A={rows_a} B={rows_b} diff={rows_a - rows_b}  "
            f"responses identical={same} nodes={len(resp_a['nodes'])} "
            f"edges={len(resp_a['edges'])} relations={len(resp_a['relations'])} "
            f"truncated={resp_a['truncated']}  "
            f"ADR bound 100 x fan-out A={bound_a} B={bound_b}  (MAX_NODES={MAX_NODES} "
            f"MAX_EDGES={MAX_EDGES})"
        )
        print(f"synthetic depth={depth} split A: {split_a}")
        print(f"synthetic depth={depth} split B: {split_b}")


def _row6_dogfood(database: Path, project: str) -> None:
    uri = f"file:{database}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        ids = [
            r[0]
            for r in connection.execute(
                "SELECT item_id FROM knowledge_items WHERE project_id = ? ORDER BY item_id",
                (project,),
            )
        ]
        busiest = connection.execute(
            "SELECT id FROM (SELECT source_item_id id FROM knowledge_relations UNION ALL "
            "SELECT target_item_id FROM knowledge_relations) GROUP BY id "
            "ORDER BY COUNT(*) DESC, id LIMIT 1"
        ).fetchone()
    print(f"dogfood holds {_counts(database)}  largest fan-out {_fan_out(database)}")
    starts = [ids[0], ids[len(ids) // 2], ids[-1]] + ([busiest[0]] if busiest else [])
    context = RequestContext(project_id=ProjectId(project))
    if busiest:
        _positive_control(database, project, busiest[0])
    else:
        print("positive control: the dogfood corpus holds no relation row; see the item read")
        with _metered() as meter, SqliteCanonicalStore(database) as store:
            store.get_item_metadata(context, ItemId(ids[0]))
        if meter.rows < 1:
            raise SystemExit("positive control failed: one item read counted no rows")
        print(f"positive control: one get_item_metadata({ids[0]}) counted {meter.rows} rows")
    for start in starts:
        for depth in (DEFAULT_DEPTH, MAX_DEPTH):
            rows, _, response = _rows_read(database, start, depth, project)
            print(
                f"dogfood start={start} depth={depth}: rows read={rows} "
                f"nodes={len(response['nodes'])} edges={len(response['edges'])} "
                f"relations={len(response['relations'])} truncated={response['truncated']}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--n-direct", type=int, default=1000)
    parser.add_argument("--n-wire", type=int, default=200)
    parser.add_argument("--skip-timing", action="store_true")
    parser.add_argument("--dogfood-db", type=Path)
    parser.add_argument("--dogfood-project")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)  # per-call log output would sit inside the timed region

    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    print(f"commit {commit}  instrument time.perf_counter_ns  warmup {WARMUP} calls per side")

    with tempfile.TemporaryDirectory(prefix="trace-measure-") as raw:
        scratch = Path(raw)
        (scratch / "home").mkdir()
        os.environ["HOME"] = str(scratch / "home")
        os.environ["THEURIAN_DATA_DIR"] = str(scratch / "datadir")
        if not args.skip_timing:
            _row3(scratch, args.n_direct, args.n_wire)
        _row6_synthetic(scratch)
        if args.dogfood_db:
            _row6_dogfood(args.dogfood_db, args.dogfood_project or "demo")


if __name__ == "__main__":
    main()
