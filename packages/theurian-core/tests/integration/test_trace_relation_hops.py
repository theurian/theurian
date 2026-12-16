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
from theurian.domain.enums import KnowledgeStatus, RelationType, Sensitivity, TraceNodeType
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


#: A gate read is counted beside the two listings: a withheld row read after the limit is the
#: observable `knowledge.trace`'s own response cannot show.
LISTINGS = ("list_traceability_edges", "list_relations_by_literal_id", "get_item_exact_metadata")


def _code(path: str) -> TraceNode:
    return TraceNode(TraceNodeType.CODE, path)


def _knowledge(item: str) -> TraceNode:
    return TraceNode(TraceNodeType.KNOWLEDGE, item)


def _edge(
    number: int,
    source: TraceNode,
    target: TraceNode,
    relation_type: RelationType = RelationType.RELATED_TO,
) -> TraceabilityEdge:
    return TraceabilityEdge(
        EdgeId(f"01K1TRACE{number:017d}"),
        PROJECT,
        source,
        relation_type,
        target,
        (),
        1.0,
        NOW,
        "a" * 40,
    )


def _record(database: Path, tmp_path: Path, edges: list[TraceabilityEdge]) -> None:
    with write_transaction(database, tmp_path / "runtime" / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for edge in edges:
            writer.add_traceability_edge(edge)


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
    _record(
        database,
        tmp_path,
        [_edge(i, _code(f"src/{i}.py"), _knowledge("hub")) for i in range(3)],
    )
    return database


def _logged(
    database: Path, monkeypatch: pytest.MonkeyPatch, start: str, *, max_nodes: int
) -> tuple[dict[str, Any], list[str]]:
    """The response and every listing and gate read, in order, with ``truncated`` entered
    once at the first admission that sets it."""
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
        return _trace(store, start, MAX_DEPTH), log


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
def test_nothing_is_read_or_listed_once_a_trace_is_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_nodes: int
) -> None:
    """A truncated response holds what was admitted before the limit
    (`docs/protocol/mcp-tools.md`), so no listing and no endpoint gate read may follow it:
    each is work and a read of a row the response cannot show (f008cbdd, security LOW on
    #1136). Dropping `expand`'s early return lists the unexpanded frontier."""
    response, log = _logged(_hub(tmp_path), monkeypatch, "hub", max_nodes=max_nodes)

    assert response["truncated"] is True
    at = log.index("truncated")
    assert log[at + 1 :] == []
    assert log[:at], "positive control: the walk listed before it truncated"


def _loop_corpus(tmp_path: Path, loop: str) -> Path:
    """``hub``, with its rows in the order the cap trips inside one loop (``MAX_NODES`` 2).

    Past the row that trips it: a row to ``w``, a draft the gate withholds, and a row
    back to the node already admitted, which admission alone would publish.
    """
    rows = [Row("hub", 1), Row("n1", 2), Row("n2", 3), Row("w", 4, status=KnowledgeStatus.DRAFT)]
    if loop == "relations":
        return corpus(
            tmp_path,
            rows,
            [
                Edge("hub", "n1", RelationType.DEPENDS_ON),
                Edge("hub", "n2", RelationType.DEPENDS_ON),
                Edge("hub", "w", RelationType.DEPENDS_ON),
                Edge("hub", "n1", RelationType.RELATED_TO),
            ],
        )
    database = corpus(tmp_path, rows)
    _record(
        database,
        tmp_path,
        [
            _edge(0, _code("src/0.py"), _knowledge("hub")),
            _edge(1, _code("src/1.py"), _knowledge("hub")),
            _edge(2, _knowledge("w"), _knowledge("hub")),
            _edge(3, _code("src/0.py"), _knowledge("hub"), RelationType.DEPENDS_ON),
        ],
    )
    return database


@pytest.mark.parametrize(
    ("loop", "published"),
    [
        ("edges", {"nodes": ["hub", "src/0.py"], "edges": 1, "relations": 0}),
        ("relations", {"nodes": ["hub", "n1"], "edges": 0, "relations": 1}),
    ],
)
def test_a_trace_truncated_inside_a_nodes_listing_ends_at_the_row_that_tripped_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loop: str, published: dict[str, Any]
) -> None:
    """Adversarial HIGH on #1140: the loop went on past the refusal, reading the withheld
    `w` and publishing a later row whose far end was already admitted, so what the response
    held depended on which loop tripped the cap. Dropping either loop's `break` reddens the
    case for that loop."""
    response, log = _logged(_loop_corpus(tmp_path, loop), monkeypatch, "hub", max_nodes=2)

    assert response["truncated"] is True
    assert {
        "nodes": [n["nodeId"] for n in response["nodes"]],
        "edges": len(response["edges"]),
        "relations": len(response["relations"]),
    } == published
    assert "get_item_exact_metadata" in log[: log.index("truncated")], "positive control"
    assert log[log.index("truncated") + 1 :] == []


def test_edges_and_relations_spend_one_shared_five_hundred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0040 D7 caps edges and relations together (adversarial MEDIUM on #1140, code MEDIUM
    on round 2). Neither kind reaches 500 alone here, so counting recorded edges only, or
    each kind against its own 500, publishes all 600. The node cap is lifted so only the edge
    cap can bind; edges are walked first, so the relations take what the edges leave."""
    monkeypatch.setattr(trace, "MAX_NODES", 10 * trace.MAX_EDGES)
    each = 300
    database = corpus(
        tmp_path,
        [Row("hub", 1), *(Row(f"n{i:03d}", i + 2) for i in range(each))],
        [Edge("hub", f"n{i:03d}") for i in range(each)],
    )
    _record(
        database,
        tmp_path,
        [_edge(i, _code(f"src/{i:03d}.py"), _knowledge("hub")) for i in range(each)],
    )

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, "hub", 1)

    assert (len(response["edges"]), len(response["relations"])) == (each, trace.MAX_EDGES - each)
    assert response["truncated"] is True


@pytest.mark.parametrize(
    "hidden",
    [
        Row("hidden", 2, status=KnowledgeStatus.DRAFT),
        Row("hidden", 2, sensitivity=Sensitivity.CONFIDENTIAL),
    ],
    ids=["draft", "confidential"],
)
def test_a_withheld_relation_listed_before_the_limit_takes_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hidden: Row
) -> None:
    """ADR-0040 decision 9 row 4: a withheld row spending a ``MAX_EDGES`` unit displaces a
    visible one, so what is published varies with a row the caller may not read.

    ``list_relations_by_literal_id`` orders by source, relation type, then target id, so
    from ``hub`` the row to ``hidden`` is listed first, before the limit of two is reached.
    """
    monkeypatch.setattr(trace, "MAX_EDGES", 2)
    database = corpus(
        tmp_path,
        [Row("hub", 1), hidden, Row("n1", 3), Row("n2", 4)],
        [Edge("hub", "n1"), Edge("hub", "n2"), Edge("hub", "hidden")],
    )

    with SqliteCanonicalStore(database) as store:
        listed = store.list_relations_by_literal_id(CONTEXT, ItemId("hub"))
        response = _trace(store, "hub", 1)

    assert [r.target_item_id.value for r in listed] == ["hidden", "n1", "n2"], "listed first"
    assert (_rows(response), response["truncated"]) == (
        [("hub", "related_to", "n1"), ("hub", "related_to", "n2")],
        False,
    )


EDGE_TYPES = {
    1: RelationType.RELATED_TO,
    2: RelationType.DEPENDS_ON,
    3: RelationType.SUPERSEDES,
}


def _typed_hub(tmp_path: Path) -> Path:
    database = corpus(tmp_path, [Row("hub", 1)])
    _record(
        database,
        tmp_path,
        [_edge(n, _code(f"src/{n}.py"), _knowledge("hub"), kind) for n, kind in EDGE_TYPES.items()],
    )
    return database


@pytest.mark.parametrize(
    ("edge_type", "published"),
    [
        (RelationType.DEPENDS_ON, ["src/2.py"]),
        (RelationType.SUPERSEDES, ["src/3.py"]),
        # Decision (b) applies the inverse rule to relation rows only: no recorded edge is
        # stored as `superseded_by`, so none matches, whichever the stored one inverts to.
        (RelationType.SUPERSEDED_BY, []),
        (None, ["src/1.py", "src/2.py", "src/3.py"]),
    ],
    ids=["depends_on", "supersedes", "an-inverse-matches-nothing", "unfiltered-control"],
)
def test_edge_type_publishes_only_the_recorded_edges_of_that_type(
    tmp_path: Path, edge_type: RelationType | None, published: list[str]
) -> None:
    """Adversarial MEDIUM on #1140: the filter on recorded edges had no pin, and a trace
    ignoring it publishes every edge at the node."""
    with SqliteCanonicalStore(_typed_hub(tmp_path)) as store:
        response = _trace(store, "hub", 1, edge_type=edge_type)

    assert [e["source"]["nodeId"] for e in response["edges"]] == published


def test_a_node_cap_met_exactly_still_publishes_a_row_to_an_admitted_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial MEDIUM on #1140: nothing is refused at exactly ``MAX_NODES``, so a later
    row whose far end is already admitted is published and the walk is not truncated.
    Testing the limit before presence reports a refusal that never happened."""
    monkeypatch.setattr(trace, "MAX_NODES", 3)
    database = corpus(tmp_path, [Row("hub", 1)])
    _record(
        database,
        tmp_path,
        [
            _edge(0, _code("src/0.py"), _knowledge("hub")),
            _edge(1, _code("src/1.py"), _knowledge("hub")),
            _edge(2, _code("src/0.py"), _knowledge("hub"), RelationType.DEPENDS_ON),
        ],
    )

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, "hub", 1)

    assert len(response["nodes"]) == trace.MAX_NODES
    assert (len(response["edges"]), response["truncated"]) == (3, False)


def test_a_row_published_in_its_inverse_form_is_followed_from_its_far_end(
    tmp_path: Path,
) -> None:
    """Adversarial LOW on #1140: from ``a``, ``edgeType`` ``superseded_by`` publishes
    ``b superseded_by a``, held by ``a`` as its *target*; its far end is ``b``. Always taking
    the target admitted ``a`` again and never reached ``b`` or ``c``."""
    database = corpus(
        tmp_path,
        [Row("a", 1), Row("b", 2), Row("c", 3)],
        [Edge("a", "b", RelationType.SUPERSEDES), Edge("b", "c", RelationType.SUPERSEDES)],
    )

    with SqliteCanonicalStore(database) as store:
        response = _trace(store, "a", 2, edge_type=RelationType.SUPERSEDED_BY)

    assert [n["nodeId"] for n in response["nodes"]] == ["a", "b", "c"]
    assert sorted(_rows(response)) == [
        ("b", "superseded_by", "a"),
        ("c", "superseded_by", "b"),
    ]
