"""The `knowledge.trace` values the mutation sweep found unheld, asserted exactly (#1034).

Before this file, the mutation sweep over ``mcp/trace.py`` found these values
unheld: every ``nodeType`` forced to one constant or swapped between an edge's
ends, ``relationType`` and ``projectId`` replaced by constants, and the walk flags
forced to one polarity or read from each other's columns, all with the suite green.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any, Final

import pytest

from theurian.domain.enums import RelationType
from theurian.domain.identifiers import ProjectId
from theurian.domain.specification import TraceNode
from theurian.infrastructure.sqlite.connection import write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter

sys.path.append(str(Path(__file__).parent))
from test_knowledge_trace import (  # noqa: F401 -- `two_projects` is a fixture, used by name
    ELSEWHERE,
    WALK,
    _code,
    _direct,
    _edge,
    _knowledge,
    two_projects,
)

pytestmark = pytest.mark.integration

KNOWLEDGE: Final = {"nodeType": "knowledge", "nodeId": ELSEWHERE}
CODE_Y: Final = {"nodeType": "code", "nodeId": "src/y.py"}
CODE_Z: Final = {"nodeType": "code", "nodeId": "src/z.py"}


@pytest.fixture
def database(two_projects: Path) -> Path:  # noqa: F811 -- the imported fixture
    """`two_projects`, plus a beta edge pointing the other way with another relation type.

    Beta then holds `src/y.py -related_to-> ELSEWHERE` and
    `ELSEWHERE -implemented_by-> src/z.py`: both node types, an edge each way round,
    two relation types.
    """
    edge = dataclasses.replace(
        _edge(3, _knowledge(ELSEWHERE), _code("src/z.py")),
        project_id=ProjectId("beta"),
        relation_type=RelationType.IMPLEMENTED_BY,
    )
    with write_transaction(two_projects, two_projects.parent / "write.lock") as connection:
        SqliteWriter(connection).add_traceability_edge(edge)
    return two_projects


def _beta(database: Path) -> dict[str, Any]:
    with SqliteCanonicalStore(database) as store:
        return _direct(store, "beta", _knowledge(ELSEWHERE))


def test_every_node_publishes_its_own_node_type(database: Path) -> None:
    response = _beta(database)

    assert response["nodes"] == [KNOWLEDGE, CODE_Z, CODE_Y]


def test_every_edge_publishes_its_own_endpoints_and_relation_type(database: Path) -> None:
    """Decision 8: the schema publishes no vocabulary, so only this holds `relationType`."""
    response = _beta(database)

    assert [(e["source"], e["relationType"], e["target"]) for e in response["edges"]] == [
        (KNOWLEDGE, "implemented_by", CODE_Z),
        (CODE_Y, "related_to", KNOWLEDGE),
    ]


@pytest.mark.parametrize(
    ("project", "start"),
    [("alpha", _code("src/x.py")), ("beta", _knowledge(ELSEWHERE))],
    ids=["alpha", "beta"],
)
def test_the_response_echoes_the_requested_project(
    database: Path, project: str, start: TraceNode
) -> None:
    """Two projects, so a constant equal to either one's id fails on the other."""
    with SqliteCanonicalStore(database) as store:
        response = _direct(store, project, start)

    assert response["projectId"] == project


#: Across these four records each flag takes both values and no flag's pattern equals
#: another's or its negation, so a flag reading a constant or another flag's column,
#: negated or not, fails on at least one. Three records pair shallow with not-capped
#: and depth with not-budget, so a negated cross-wiring passed them.
@pytest.mark.parametrize(
    ("walk", "flags"),
    [
        (WALK, (True, True, False, False)),
        (("e" * 40, None, False, True, "f" * 64), (False, False, True, True)),
        (("a" * 40, "b" * 64, False, True, None), (True, False, True, False)),
        (("1" * 40, "2" * 64, True, True, "3" * 64), (True, True, True, True)),
    ],
    ids=["shallow-and-depth", "budget-and-capped", "shallow-and-budget", "every-flag"],
)
def test_each_walk_flag_reads_its_own_stored_column(
    database: Path, walk: tuple[Any, ...], flags: tuple[bool, bool, bool, bool]
) -> None:
    with write_transaction(database, database.parent / "write.lock") as connection:
        SqliteWriter(connection).record_walk(*walk)
    expected = {
        "recordedEdgesCommit": walk[0],
        "recordedEdgesHistoryShallow": flags[0],
        "recordedEdgesDepthBounded": flags[1],
        "recordedEdgesBudgetBounded": flags[2],
        "recordedEdgesCapped": flags[3],
    }

    response = _beta(database)

    assert {key: response[key] for key in expected} == expected
