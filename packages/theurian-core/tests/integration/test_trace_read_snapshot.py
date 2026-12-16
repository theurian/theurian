"""`knowledge.trace` reads one state: an apply landing mid-walk is invisible (#1034).

ADR-0040 decision 9, row 8. A trace makes eleven reads on the corpus below, and
before ``run_trace`` held them in one ``read_snapshot`` an apply committing
between two of them gave a response pairing one state's edges with another's walk
record. Each test commits an apply after one chosen read and holds the response to
what tracing each state with no writer returns.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Final

import pytest

from theurian.domain.context import RequestContext
from theurian.domain.enums import KnowledgeStatus, RelationType, TraceNodeType
from theurian.domain.identifiers import EdgeId
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.infrastructure.sqlite.connection import open_read_connection, write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter
from theurian.mcp.tools import _trace_gates
from theurian.mcp.trace import TraceDirection, run_trace

sys.path.append(str(Path(__file__).parent))
from test_okf_export import NOW, PROJECT, VISIBLE, Row, corpus

pytestmark = pytest.mark.integration

CTX: Final = RequestContext(project_id=PROJECT)
KNOWLEDGE: Final = TraceNodeType.KNOWLEDGE
CODE: Final = TraceNodeType.CODE
OLD_WALK: Final = "a" * 40
NEW_WALK: Final = "b" * 40

#: Every store read one trace of ``p`` makes here, in order, measured by
#: :func:`test_the_trace_makes_the_reads_this_file_races_against`.
READS: Final = (
    "get_item_exact_metadata",
    "list_traceability_edges",
    "list_traceability_edges",
    "list_relations_by_literal_id",
    "list_traceability_edges",
    "list_traceability_edges",
    "get_item_exact_metadata",
    "list_traceability_edges",
    "list_traceability_edges",
    "list_relations_by_literal_id",
    "walk_record",
)


class Refused(Exception):  # noqa: N818 -- the start's refusal, as a value to compare
    pass


def _edge(n: int, path: str, target: str) -> TraceabilityEdge:
    return TraceabilityEdge(
        EdgeId(f"01K1RACE{n:018d}"),
        PROJECT,
        TraceNode(CODE, path),
        RelationType.RELATED_TO,
        TraceNode(KNOWLEDGE, target),
        (),
        1.0,
        NOW,
        "a" * 40,
    )


def _old(connection: sqlite3.Connection) -> None:
    writer = SqliteWriter(connection)
    writer.replace_traceability_edges([_edge(1, "src/old.py", "p"), _edge(2, "src/old.py", "q")])
    writer.record_walk(OLD_WALK, None, False, False, None)


def _rewalked(connection: sqlite3.Connection) -> None:
    writer = SqliteWriter(connection)
    writer.replace_traceability_edges([_edge(3, "src/new.py", "p"), _edge(4, "src/new.py", "q")])
    writer.record_walk(NEW_WALK, None, False, False, None)


def _rewalked_and_withdrawn(connection: sqlite3.Connection) -> None:
    _rewalked(connection)
    connection.execute(
        "UPDATE knowledge_items SET status = ? WHERE item_id = ?",
        (KnowledgeStatus.DRAFT.value, "p"),
    )


APPLIES: Final[dict[str, Callable[[sqlite3.Connection], None]]] = {
    "rewalked": _rewalked,
    "rewalked-and-withdrawn": _rewalked_and_withdrawn,
}


def _database(base: Path, *states: Callable[[sqlite3.Connection], None]) -> Path:
    root = Path(tempfile.mkdtemp(dir=base))
    database = corpus(root, [Row("p", 1), Row("q", 2)], [])
    with write_transaction(database, root / "runtime" / "write.lock") as connection:
        for state in states:
            state(connection)
    return database


def _recording(
    name: str, real: Callable[..., Any], reads: list[str], after_read: Callable[[int], None] | None
) -> Callable[..., Any]:
    def recording(*args: Any, **kw: Any) -> Any:
        out = real(*args, **kw)
        reads.append(name)
        if after_read is not None:
            after_read(len(reads))
        return out

    return recording


def _trace(
    database: Path, after_read: Callable[[int], None] | None = None
) -> tuple[dict[str, Any] | str, list[str]]:
    """The response (or ``"refused"``) and the reads made, firing ``after_read`` per read."""
    reads: list[str] = []
    with SqliteCanonicalStore(database) as store:
        for name in set(READS):
            setattr(store, name, _recording(name, getattr(store, name), reads, after_read))
        verdicts, read_endpoint, relation_visible = _trace_gates(store, CTX, VISIBLE)

        def refuse() -> Any:
            raise Refused

        try:
            response = run_trace(
                store,
                CTX,
                start=TraceNode(KNOWLEDGE, "p"),
                direction=TraceDirection.BOTH,
                edge_type=None,
                depth=3,
                verdicts=verdicts,
                read_endpoint=read_endpoint,
                relation_visible=relation_visible,
                refuse_start=refuse,
            )
        except Refused:
            return "refused", reads
    return response, reads


def test_the_trace_makes_the_reads_this_file_races_against(tmp_path: Path) -> None:
    """The trigger points below are this list; a walk that reads more or less is unraced."""
    _, reads = _trace(_database(tmp_path, _old))

    assert tuple(reads) == READS


@pytest.mark.parametrize("apply_name", APPLIES)
@pytest.mark.parametrize("after", range(1, len(READS) + 1), ids=lambda n: f"after-read-{n}")
def test_an_apply_committing_mid_trace_leaves_the_whole_old_state_in_the_response(
    tmp_path: Path, apply_name: str, after: int
) -> None:
    """A response pairing one state's edges with another's walk record is a false record.

    ADR-0040 decision 9 row 8; AC-8a. Both expectations come from tracing each state
    with no writer, so a literal cannot drift from what a trace returns.
    """
    apply = APPLIES[apply_name]
    old, _ = _trace(_database(tmp_path, _old))
    new, _ = _trace(_database(tmp_path, _old, apply))
    database = _database(tmp_path, _old)
    lock = database.parents[1] / "runtime" / "write.lock"
    landed: list[int] = []

    def commit_after_read(n: int) -> None:
        if n == after:
            with write_transaction(database, lock) as connection:
                apply(connection)
            landed.append(n)

    response, _ = _trace(database, commit_after_read)

    with closing(open_read_connection(database)) as fresh:
        commit_sha = fresh.execute("SELECT walk_commit FROM schema_metadata").fetchone()[0]
    assert landed == [after], "the apply must land at the chosen read, or this races nothing"
    assert commit_sha == NEW_WALK, "a fresh reader must see the new state"
    assert old != new, "the two states must differ, or equality to either proves nothing"
    assert response in (old, new)
