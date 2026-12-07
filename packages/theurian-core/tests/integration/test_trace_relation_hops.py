"""``run_trace``'s relation hop on a real store, its gates bound as ``knowledge.trace`` binds them.

``tests/integration/`` is not on ``sys.path`` (``test_okf_export_batteries.py``'s
docstring), so it is appended here: the corpus and the alias poisoning are
``test_okf_export``'s and ``test_alias_item_id_collision``'s, not re-spelled.
"""

from __future__ import annotations

import sys
from functools import partial
from pathlib import Path
from typing import Any, NoReturn

import pytest

from theurian.domain.context import RequestContext
from theurian.domain.enums import RelationType, TraceNodeType
from theurian.domain.identifiers import ItemId
from theurian.domain.knowledge import KnowledgeItem
from theurian.domain.specification import TraceNode
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore
from theurian.mcp import trace
from theurian.mcp.tools import _gated_endpoint, _relation_is_visible
from theurian.mcp.trace import TraceDirection, run_trace

sys.path.append(str(Path(__file__).parent))
from test_alias_item_id_collision import _insert_alias
from test_okf_export import PROJECT, VISIBLE, Edge, Row, corpus

pytestmark = pytest.mark.integration

CONTEXT = RequestContext(project_id=PROJECT)
SUPERSEDES = Edge("newer", "older", RelationType.SUPERSEDES)


def _refused() -> NoReturn:
    raise AssertionError("the trace refused its start")


def _trace(store: SqliteCanonicalStore, start: str, depth: int) -> dict[str, Any]:
    verdicts: dict[ItemId, KnowledgeItem | None] = {}
    return run_trace(
        store,
        CONTEXT,
        start=TraceNode(TraceNodeType.KNOWLEDGE, start),
        direction=TraceDirection.BOTH,
        edge_type=None,
        depth=depth,
        verdicts=verdicts,
        read_endpoint=partial(
            _gated_endpoint,
            store,
            CONTEXT,
            include_unapproved=False,
            visible_sensitivities=VISIBLE,
        ),
        relation_visible=lambda relation: _relation_is_visible(
            store,
            CONTEXT,
            relation,
            include_unapproved=False,
            visible_sensitivities=VISIBLE,
            memo=verdicts,
        ),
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
