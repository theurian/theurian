"""``run_trace`` on a real store, its gates bound through ``_trace_gates`` as ``knowledge.trace``
binds them: the relation hop, the filter decision of 2026-12-08 (#1034), and the reads a
truncated walk no longer makes.

``tests/integration/`` is not on ``sys.path`` (``test_okf_export_batteries.py``'s
docstring), so it is appended here: the corpus and the alias poisoning are
``test_okf_export``'s and ``test_alias_item_id_collision``'s, not re-spelled.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, NoReturn

import pytest

from theurian.domain.context import RequestContext
from theurian.domain.enums import RelationType, TraceNodeType
from theurian.domain.identifiers import EdgeId, ItemId
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.infrastructure.sqlite.connection import write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter
from theurian.mcp import trace
from theurian.mcp.tools import _trace_gates
from theurian.mcp.trace import MAX_DEPTH, TraceDirection, run_trace

sys.path.append(str(Path(__file__).parent))
from test_alias_item_id_collision import _insert_alias
from test_okf_export import NOW, PROJECT, VISIBLE, Edge, Row, corpus

pytestmark = pytest.mark.integration

CONTEXT = RequestContext(project_id=PROJECT)
SUPERSEDES = Edge("newer", "older", RelationType.SUPERSEDES)


def _refused() -> NoReturn:
    raise AssertionError("the trace refused its start")


def _trace(
    store: SqliteCanonicalStore,
    start: str,
    depth: int,
    *,
    direction: TraceDirection = TraceDirection.BOTH,
    edge_type: RelationType | None = None,
) -> dict[str, Any]:
    verdicts, read_endpoint, relation_visible = _trace_gates(store, CONTEXT, VISIBLE)
    return run_trace(
        store,
        CONTEXT,
        start=TraceNode(TraceNodeType.KNOWLEDGE, start),
        direction=direction,
        edge_type=edge_type,
        depth=depth,
        verdicts=verdicts,
        read_endpoint=read_endpoint,
        relation_visible=relation_visible,
        refuse_start=_refused,
    )


def _rows(response: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(r["nodeId"], r["relationType"], r["targetItemId"]) for r in response["relations"]]


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("start", ["reader", "writer"])
def test_a_non_invertible_relation_reads_source_to_target_from_either_end(
    tmp_path: Path, start: str, depth: int
) -> None:
    """Code HIGH-1: traced from ``reader``, the row read ``reader -> reader``, a self-edge.

    ``knowledge.get``'s face of the same rendering is #812.
    """
    database = corpus(
        tmp_path,
        [Row("writer", 1), Row("reader", 2)],
        [Edge("writer", "reader", RelationType.DEPENDS_ON)],
    )

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, start, depth)

    assert _rows(response) == [("writer", "depends_on", "reader")]


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("start", ["newer", "older"])
@pytest.mark.parametrize(
    "stored",
    [[SUPERSEDES], [SUPERSEDES, Edge("older", "newer", RelationType.SUPERSEDED_BY)]],
    ids=["one-orientation", "both-orientations"],
)
def test_an_invertible_relation_is_one_row_and_one_edge_unit_from_either_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: list[Edge], start: str, depth: int
) -> None:
    """Each end lists the relation mirrored onto itself; keyed on that, the far end
    published it a second time and spent a second ``MAX_EDGES`` unit.

    The cap is one unit, so a second claim on it shows as ``truncated``.
    """
    monkeypatch.setattr(trace, "MAX_EDGES", 1)
    database = corpus(tmp_path, [Row("newer", 1), Row("older", 2)], stored)
    reached_first = {
        "newer": ("newer", "supersedes", "older"),
        "older": ("older", "superseded_by", "newer"),
    }

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, start, depth)

    assert (_rows(response), response["truncated"]) == ([reached_first[start]], False)


@pytest.fixture
def poisoned(tmp_path: Path) -> Path:
    """An alias key ``aliased -> renamed`` that is also a live item id (T-21).

    Authoring refuses this state; a database written before that guard holds it.
    """
    database = corpus(
        tmp_path,
        [Row("aliased", 1), Row("renamed", 2), Row("far", 3), Row("own", 4)],
        [
            Edge("renamed", "far", RelationType.DEPENDS_ON),
            Edge("aliased", "own", RelationType.DEPENDS_ON),
        ],
    )
    _insert_alias(database, alias="aliased", item_id="renamed")
    with SqliteCanonicalStore(database) as store:
        resolved = store.list_relations(CONTEXT, ItemId("aliased"))
    assert [(r.source_item_id.value, r.target_item_id.value) for r in resolved] == [
        ("renamed", "far")
    ], "the alias does not resolve, so the poisoned state is not reached"
    return database


def test_a_trace_publishes_the_relations_an_aliased_id_literally_holds(poisoned: Path) -> None:
    """Code HIGH-2: read through the resolving query, ``aliased`` lost its own row and
    published ``renamed``'s -- PR #809's rule, ``store.py``'s ``list_relations_by_literal_id``.
    """
    with SqliteCanonicalStore(poisoned) as store:
        response = _trace(store, "aliased", 1)

    assert _rows(response) == [("aliased", "depends_on", "own")]


def test_the_relation_hop_never_reads_the_alias_resolving_list_relations(
    poisoned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``test_okf_export``'s walk pin, for trace: a hop that also read ``list_relations``
    and filtered out what it returned would pass the test above."""

    def resolving(*_: object) -> NoReturn:
        raise AssertionError("the relation hop read the alias-resolving list_relations")

    with SqliteCanonicalStore(poisoned) as store:
        monkeypatch.setattr(store, "list_relations", resolving)
        response = _trace(store, "aliased", 2)

    assert _rows(response) == [("aliased", "depends_on", "own")]


@pytest.mark.parametrize(
    ("start", "direction"),
    [("reader", TraceDirection.OUTGOING), ("writer", TraceDirection.INCOMING)],
)
def test_direction_scopes_recorded_edges_only_so_a_relation_is_followed_from_either_end(
    tmp_path: Path, start: str, direction: TraceDirection
) -> None:
    """Decision (a): ADR-0040 D7 names relation rows without a direction, and either end of an
    invertible type can state one, so "outgoing" has no stable meaning on a relation."""
    database = corpus(
        tmp_path,
        [Row("writer", 1), Row("reader", 2)],
        [Edge("writer", "reader", RelationType.DEPENDS_ON)],
    )

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, start, 1, direction=direction)

    assert _rows(response) == [("writer", "depends_on", "reader")]


@pytest.mark.parametrize(
    ("edge_type", "published"),
    [
        (RelationType.SUPERSEDES, [("newer", "supersedes", "older")]),
        (RelationType.SUPERSEDED_BY, [("older", "superseded_by", "newer")]),
        (RelationType.RELATED_TO, []),
    ],
    ids=["supersedes", "superseded_by", "no-match"],
)
@pytest.mark.parametrize("start", ["newer", "older"])
@pytest.mark.parametrize(
    "stored",
    [[SUPERSEDES], [SUPERSEDES, Edge("older", "newer", RelationType.SUPERSEDED_BY)]],
    ids=["one-orientation", "both-orientations"],
)
def test_edge_type_matches_either_form_of_a_relation_and_publishes_the_form_it_names(
    tmp_path: Path,
    stored: list[Edge],
    start: str,
    edge_type: RelationType,
    published: list[tuple[str, str, str]],
) -> None:
    """Decision (b): filtered on the stored form alone, ``supersedes`` from ``older`` published
    nothing, as ``older`` lists the row mirrored (d162aead)."""
    database = corpus(tmp_path, [Row("newer", 1), Row("older", 2)], stored)

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, start, 1, edge_type=edge_type)

    assert _rows(response) == published


LISTINGS = ("list_traceability_edges", "list_relations_by_literal_id")


def _hub(tmp_path: Path) -> Path:
    """``hub`` reached by three code edges and relating to ``n1``..``n6``; ``n1`` to two more."""
    database = corpus(
        tmp_path,
        [
            Row(item, n)
            for n, item in enumerate(("hub", *(f"n{i}" for i in range(1, 7)), "m1", "m2"))
        ],
        [*(Edge("hub", f"n{i}") for i in range(1, 7)), Edge("n1", "m1"), Edge("n1", "m2")],
    )
    with write_transaction(database, tmp_path / "runtime" / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for i in range(3):
            writer.add_traceability_edge(
                TraceabilityEdge(
                    EdgeId(f"01K1TRACE{i:017d}"),
                    PROJECT,
                    TraceNode(TraceNodeType.CODE, f"src/{i}.py"),
                    RelationType.RELATED_TO,
                    TraceNode(TraceNodeType.KNOWLEDGE, "hub"),
                    (),
                    1.0,
                    NOW,
                    "a" * 40,
                )
            )
    return database


@pytest.mark.parametrize(
    "max_nodes",
    [
        # The second code edge into `hub` truncates, before `hub` lists its relations.
        2,
        # One past the ten depth 1 reaches: `n1`'s second relation truncates, with
        # `n2`..`n6` still on the frontier.
        11,
    ],
    ids=["inside-a-nodes-own-expansion", "with-the-frontier-unexpanded"],
)
def test_nothing_is_listed_once_a_trace_is_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_nodes: int
) -> None:
    """Security LOW on #1136: a truncated walk went on listing and gating the rest of its
    frontier, reads no published field could use (f008cbdd)."""
    database = _hub(tmp_path)
    monkeypatch.setattr(trace, "MAX_NODES", max_nodes)
    log: list[str] = []
    admit = trace._Walk._admit

    def watched(walk: Any, node: TraceNode, added: list[TraceNode]) -> bool:
        admitted = admit(walk, node, added)
        if walk.truncated and "truncated" not in log:
            log.append("truncated")
        return admitted

    monkeypatch.setattr(trace._Walk, "_admit", watched)

    def counting(name: str, real: Any) -> Any:
        def counted(*args: Any, **kwargs: Any) -> Any:
            log.append(name)
            return real(*args, **kwargs)

        return counted

    with SqliteCanonicalStore(database) as store:
        for name in LISTINGS:
            monkeypatch.setattr(store, name, counting(name, getattr(store, name)))
        response = _trace(store, "hub", MAX_DEPTH)

    assert response["truncated"] is True
    at = log.index("truncated")
    assert log[at + 1 :] == []
    assert log[:at], "positive control: the walk listed before it truncated"
