"""ADR-0042 *Compliance* item 1's battery, the legs that run before the field exists (#273).

Today's migration schema refuses ``historyDisclosure``, so corpora H and E cannot
be built until D2c. The live pair is H⁻ against E⁻, each with every declaration
removed.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Final

import pytest
from history_corpus_support import (
    ADMITTED_K,
    ALIAS,
    HUB,
    PROJECT,
    ROWS,
    SIDEWAYS,
    WITHHELD,
    A,
    B,
    C,
    CorpusRefusedError,
    F,
    HistoryCorpus,
    build_history_corpus,
    rid,
)

from theurian.domain.context import RequestContext
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore

pytestmark = pytest.mark.integration

REPO: Final = Path(__file__).resolve().parents[4]
S: Final = "supersedes"


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[HistoryCorpus, HistoryCorpus]:
    """(H⁻, E⁻)."""
    base = tmp_path_factory.mktemp("history")
    return (
        build_history_corpus(base / "h-minus", declare=False, withheld=True),
        build_history_corpus(base / "e-minus", declare=False, withheld=False),
    )


# -- the corpora --------------------------------------------------------------

ITEM_ROWS: Final = "SELECT item_id, status, sensitivity, current_revision_id FROM knowledge_items"
REVISION_ROWS: Final = "SELECT item_id, revision_id FROM knowledge_revisions"
RELATION_ROWS: Final = (
    "SELECT source_item_id, relation_type, target_item_id FROM knowledge_relations"
)
#: Rows (a) to (k)'s relations as the ADR words them; row (b) has none.
HELD_RELATIONS: Final = {
    (C, S, "history.a-undeclared"),
    ("history.a-undeclared", S, "history.c-through-a"),
    (C, S, "history.d-inplace"),
    (C, S, "history.d-named"),
    (C, S, "history.e-revision"),
    (C, S, "history.e-inplace"),
    (B, S, "history.e-deprecate"),
    (C, S, F),
    *((C, S, item) for item in ROWS["g"]),
    (SIDEWAYS, "related_to", C),
    *((item, S, B) for item in ROWS["j"]),
    *((HUB, S, item) for item in ROWS["k"]),
}


def _rows(database: Path, sql: str) -> set[tuple[Any, ...]]:
    with closing(sqlite3.connect(database)) as connection:
        return set(connection.execute(sql).fetchall())


def _listed(database: Path, item: str) -> list[tuple[str, str]]:
    """``item``'s relations in listing order as (type, target); an invertible one is
    mirrored onto ``item``."""
    with SqliteCanonicalStore(database) as store:
        return [
            (relation.relation_type.value, relation.target_item_id.value)
            for relation in store.list_relations_by_literal_id(
                RequestContext(project_id=ProjectId(PROJECT)), ItemId(item)
            )
        ]


def test_h_minus_holds_rows_a_to_k_and_e_minus_lacks_exactly_them(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    h, e = (corpus.database for corpus in pair)
    items_h, items_e = _rows(h, ITEM_ROWS), _rows(e, ITEM_ROWS)
    revisions_h, revisions_e = _rows(h, REVISION_ROWS), _rows(e, REVISION_ROWS)

    chain = {
        (A, "deprecated", "internal", rid(A, 2)),
        (B, "superseded", "internal", rid(B, 2)),
        (C, "approved", "internal", rid(C, 1)),
    }
    edges = "SELECT source_id, target_id FROM traceability_edges"

    assert chain <= items_e < items_h
    assert {row[:3] for row in items_h - items_e} == {
        (item, status, "confidential" if item == F else "internal")
        for item, status in WITHHELD.items()
    }
    assert revisions_e < revisions_h
    assert revisions_h - revisions_e == {(A, rid(A, 1))} | {
        r for r in revisions_h if r[0] in WITHHELD
    }
    assert _rows(h, RELATION_ROWS) - _rows(e, RELATION_ROWS) == HELD_RELATIONS
    assert _rows(e, RELATION_ROWS) == {(B, S, A), (C, S, B), *((HUB, S, k) for k in ADMITTED_K)}
    assert _rows(h, "SELECT alias, item_id FROM knowledge_aliases") == {(ALIAS, "history.b-bare")}
    assert not _rows(e, "SELECT alias, item_id FROM knowledge_aliases")
    assert (
        _rows(h, edges) == _rows(e, edges) == {("src/history.py", C), ("src/history.py", SIDEWAYS)}
    )


def test_row_j_lists_ahead_of_bs_successor_and_row_k_interleaves_the_admitted_set(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    successors = [far for kind, far in _listed(pair[0].database, B) if kind == "superseded_by"]
    hub = [far for _, far in _listed(pair[0].database, HUB)]

    assert successors == [*sorted(ROWS["j"]), C]
    assert [far in ADMITTED_K for far in hub] == [True, False, True, False, True, False, True]


_SCHEMA: Final = json.loads(
    (REPO / "schemas/migrations/migration.schema.json").read_text(encoding="utf-8")
)["$defs"]


@pytest.mark.xfail(
    not all(
        "historyDisclosure" in _SCHEMA[op]["properties"]
        for op in ("opDeprecateItem", "opUpsertRevision")
    ),
    strict=True,
    raises=CorpusRefusedError,
    reason="ADR-0042 Compliance 1: the field lands in D2c",
)
def test_corpus_h_builds_with_its_declarations(tmp_path: Path) -> None:
    try:
        corpus = build_history_corpus(tmp_path, declare=True, withheld=True)
    except CorpusRefusedError as refused:
        if " is invalid at operations/" not in str(refused):
            pytest.fail(f"refused by something other than the migration loader: {refused}")
        raise

    assert {row[:2] for row in _rows(corpus.database, ITEM_ROWS) if row[0] in WITHHELD} == set(
        WITHHELD.items()
    )
