"""ADR-0042 *Compliance* item 1's battery, the legs that run before the field exists (#273).

Today's migration schema refuses ``historyDisclosure``, so corpora H and E cannot
be built until D2c. The live pair is H⁻ against E⁻, each with every declaration
removed; each default call below answers byte-identically on the two outside
:data:`EXCLUDED`, under a fixed clock. The opt-in and declared legs are D2b-3's;
check 5 is not here.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, override

import pytest
import review_candidate_fixtures as review
from fakes.clock import FrozenClock
from history_corpus_support import (
    ABSENT,
    ADMITTED_K,
    ALIAS,
    HUB,
    ITEMS,
    PROJECT,
    ROWS,
    SECRET,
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
from label_inheritance_support import EVIDENCE
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from tool_result import structured_payload

from theurian.application.project_service import ProjectPaths, read_active_index_pointer
from theurian.daemon.runner import build_server
from theurian.domain.context import RequestContext
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore
from theurian.mcp import tools, trace

pytestmark = pytest.mark.integration

REPO: Final = Path(__file__).resolve().parents[4]
ADR: Final = REPO / "docs/adr/0042-opt-in-historical-access-along-the-supersedes-chain.md"
NOW: Final = datetime(2026, 11, 1, tzinfo=UTC)
IDS: Final = (*ITEMS, ALIAS, ABSENT)
#: The ids ``knowledge.get`` and ``knowledge.trace`` refuse, on both corpora.
REFUSED: Final = {A, B, *WITHHELD, ALIAS, ABSENT}
S: Final = "supersedes"

DRAFTING: Final = (
    "knowledge.proposeChange",
    "knowledge.generateMigrationDraft",
    "review.generateKnowledgeCandidate",
)
#: The fields naming the state, commit, build, location or draft a response came from.
EXCLUDED: Final[dict[str, tuple[str, ...]]] = {
    "knowledge.status": ("stateHash", "appliedMigrations"),
    "knowledge.search": ("retrieval.snapshotId", "retrieval.indexBuildId"),
    "knowledge.trace": ("recordedEdgesCommit",),
    "project.list": ("rootPath",),
    **dict.fromkeys(
        DRAFTING,
        (
            "proposalId",
            "proposalDirectory",
            "migrationId",
            "migrationFile",
            "revisionId",
            "bodyFile",
            "evidenceFile",
            "contentFile",
            "bodyDestination",
        ),
    ),
}

type Call = tuple[str, dict[str, Any]]


class _Frozen(datetime):
    @override
    @classmethod
    def now(cls, tz: Any = None) -> _Frozen:
        return cls.fromtimestamp(NOW.timestamp(), tz)


def _masked(node: Any, paths: frozenset[tuple[str, ...]]) -> Any:
    if isinstance(node, list):
        return [_masked(value, paths) for value in node]
    if not isinstance(node, dict):
        return node
    return {
        key: _masked(value, paths | {p[1:] for p in paths if len(p) > 1 and p[0] == key})
        for key, value in node.items()
        if (key,) not in paths
    }


def _wire(tool: str, payload: dict[str, Any]) -> str:
    paths = frozenset(tuple(field.split(".")) for field in EXCLUDED.get(tool, ()))
    return json.dumps(_masked(payload, paths))


def _answers(corpus: HistoryCorpus, calls: list[Call]) -> dict[str, str]:
    """Each call's response outside :data:`EXCLUDED`, or its refusal, keyed by the call."""

    async def run() -> dict[str, str]:
        server = build_server(corpus.registry, search_clock=FrozenClock(NOW))
        answers: dict[str, str] = {}
        for tool, arguments in calls:
            key = f"{tool} {json.dumps(arguments)}"
            try:
                result = await server.call_tool(tool, arguments)
            except SdkToolError as refused:
                answers[key] = f"refused: {refused}"
            else:
                answers[key] = _wire(tool, structured_payload(result))
        return answers

    return asyncio.run(run())


def _alike(pair: tuple[HistoryCorpus, HistoryCorpus], calls: list[Call]) -> dict[str, str]:
    probe, control = (_answers(corpus, calls) for corpus in pair)
    assert probe == control
    return probe


def _refused(answers: dict[str, str], argument: str) -> set[str]:
    return {
        json.loads(key.split(" ", 1)[1])[argument]
        for key, answer in answers.items()
        if answer.startswith("refused: ")
    }


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[HistoryCorpus, HistoryCorpus]:
    """(H⁻, E⁻)."""
    base = tmp_path_factory.mktemp("history")
    return (
        build_history_corpus(base / "h-minus", declare=False, withheld=True),
        build_history_corpus(base / "e-minus", declare=False, withheld=False),
    )


@pytest.fixture(autouse=True)
def _frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """``knowledge.get`` prices ``freshness`` on ``datetime.now(UTC)`` itself (``mcp/tools.py``)."""
    monkeypatch.setattr(tools, "datetime", _Frozen)


# -- the comparator -----------------------------------------------------------


def test_the_excluded_fields_are_the_ones_adr_0042_names() -> None:
    text = ADR.read_text(encoding="utf-8")
    passage = text[text.index("differ between any two corpora:") : text.index("Every other field")]
    named = [token for token in re.findall(r"`([^`]+)`", passage) if not token.startswith("mcp/")]
    listed = [
        part
        for tool, fields in EXCLUDED.items()
        if tool not in DRAFTING
        for part in (tool, *fields)
    ]

    assert named == [*listed, *EXCLUDED[DRAFTING[0]]]
    assert len({EXCLUDED[tool] for tool in DRAFTING}) == 1


@pytest.mark.parametrize(
    ("tool", "left", "right", "alike"),
    [
        (
            "knowledge.search",
            {"retrieval": {"snapshotId": 1}},
            {"retrieval": {"snapshotId": 2}},
            True,
        ),
        (
            "knowledge.search",
            {"retrieval": {"stale": False}},
            {"retrieval": {"stale": True}},
            False,
        ),
        (
            "knowledge.search",
            {"results": [{"revisionId": 1}]},
            {"results": [{"revisionId": 2}]},
            False,
        ),
        (
            "project.list",
            {"projects": [{"rootPath": "/h"}]},
            {"projects": [{"rootPath": "/e"}]},
            True,
        ),
        (
            "project.list",
            {"projects": [{"projectId": "h"}]},
            {"projects": [{"projectId": "e"}]},
            False,
        ),
        ("knowledge.proposeChange", {"revisionId": 1}, {"revisionId": 2}, True),
        (
            "knowledge.status",
            {"stateHash": 1, "itemCount": 1},
            {"stateHash": 2, "itemCount": 2},
            False,
        ),
        (
            "knowledge.status",
            {"itemCount": 1, "schemaVersion": 5},
            {"schemaVersion": 5, "itemCount": 1},
            False,
        ),
    ],
)
def test_the_comparator_masks_the_excluded_fields_and_nothing_else(
    tool: str, left: dict[str, Any], right: dict[str, Any], alike: bool
) -> None:
    """Key order counts: *alike* is byte-identical, not equal as a mapping."""
    assert (_wire(tool, left) == _wire(tool, right)) is alike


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


# -- checks 1 and 7, default path -------------------------------------------------


def test_knowledge_get_answers_alike_on_every_id_under_either_flag(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    calls = [
        ("knowledge.get", {"projectId": PROJECT, "itemId": item, "includeUnapproved": flag})
        for item in IDS
        for flag in (False, True)
    ]

    answers = _alike(pair, calls)

    assert _refused(answers, "itemId") == REFUSED


EDGE_TYPES: Final[tuple[dict[str, str], ...]] = (
    {},
    {"edgeType": "supersedes"},
    {"edgeType": "superseded_by"},
)


def test_knowledge_trace_answers_alike_from_every_id(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    calls = [
        ("knowledge.trace", {"projectId": PROJECT, "startId": item, "depth": depth, **edge})
        for item in IDS
        for depth in range(1, 5)
        for edge in EDGE_TYPES
    ]

    answers = _alike(pair, calls)

    from_c = json.loads(
        answers[f"knowledge.trace {json.dumps({'projectId': PROJECT, 'startId': C, 'depth': 2})}"]
    )
    assert _refused(answers, "startId") == REFUSED
    assert [edge["source"]["nodeId"] for edge in from_c["edges"]] == ["src/history.py"]
    assert {"nodeType": "code", "nodeId": "src/history.py"} in from_c["nodes"]


@pytest.mark.parametrize("limit", ["MAX_NODES", "MAX_EDGES"])
@pytest.mark.parametrize("value", range(1, len(ADMITTED_K) + 2))
def test_row_k_fills_a_lowered_trace_limit_alike(
    pair: tuple[HistoryCorpus, HistoryCorpus],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    value: int,
) -> None:
    monkeypatch.setattr(trace, limit, value)
    calls = [
        ("knowledge.trace", {"projectId": PROJECT, "startId": HUB, "depth": depth, **edge})
        for depth in (1, 4)
        for edge in EDGE_TYPES
    ]

    _alike(pair, calls)


def test_a_lowered_node_limit_stops_row_k_past_a_withheld_row(
    pair: tuple[HistoryCorpus, HistoryCorpus], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture reaches the branch: H⁻'s ``history.k-02`` is listed before the limit."""
    monkeypatch.setattr(trace, "MAX_NODES", 3)

    [answer] = _answers(
        pair[0], [("knowledge.trace", {"projectId": PROJECT, "startId": HUB, "depth": 1})]
    ).values()
    response = json.loads(answer)

    assert ([node["nodeId"] for node in response["nodes"]], response["truncated"]) == (
        [HUB, "history.k-01", "history.k-03"],
        True,
    )


SEARCH_QUERIES: Final = ("history", SECRET, "history.g-restore", "revision 2")
SEARCH_FLAGS: Final[tuple[dict[str, Any], ...]] = (
    {},
    {"includeUnapproved": True},
    {"useDense": True},
    {"includeUnapproved": True, "useDense": True},
    {"limit": 50, "maxTokens": 32000},
    {"limit": 1, "maxTokens": 1},
    {"asOf": "2026-08-15T00:00:00Z"},
    {"asOf": "2026-10-01T00:00:00Z"},
)


def test_the_search_battery_sends_every_flag_its_input_schema_offers() -> None:
    schema = json.loads(
        (REPO / "schemas/mcp/knowledge-search-input.schema.json").read_text(encoding="utf-8")
    )

    assert {flag for flags in SEARCH_FLAGS for flag in flags} == set(schema["properties"]) - {
        "query"
    }


def test_knowledge_search_answers_alike_under_every_flag(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    calls = [
        ("knowledge.search", {"projectId": PROJECT, "query": query, **flags})
        for query in SEARCH_QUERIES
        for flags in SEARCH_FLAGS
    ]

    answers = _alike(pair, calls)

    served = json.loads(answers[f"knowledge.search {json.dumps(calls[0][1])}"])
    assert {result["itemId"] for result in served["results"]} == {C, HUB, *ADMITTED_K}


def test_knowledge_status_answers_alike(pair: tuple[HistoryCorpus, HistoryCorpus]) -> None:
    [answer] = _alike(pair, [("knowledge.status", {"projectId": PROJECT})]).values()

    assert json.loads(answer)["itemsByStatus"] == {"approved": 2 + len(ADMITTED_K)}


def _indexed(corpus: HistoryCorpus) -> list[tuple[Any, ...]]:
    paths = ProjectPaths.of(corpus.root)
    build = read_active_index_pointer(paths).payload
    assert build is not None, "the corpus published no index"
    with closing(sqlite3.connect(paths.index_for(str(build["indexBuildId"])))) as connection:
        return connection.execute(
            "SELECT item_id, revision_id, ordinal, text FROM chunks ORDER BY 1, 3"
        ).fetchall()


def _bundle(corpus: HistoryCorpus) -> dict[str, bytes]:
    return {
        path.relative_to(corpus.export).as_posix(): path.read_bytes()
        for path in sorted(corpus.export.rglob("*"))
        if path.is_file()
    }


def _expected_surfaceable(corpus: HistoryCorpus) -> int | None:
    with SqliteCanonicalStore(corpus.database) as store:
        return store.expected_surfaceable_count(ProjectId(PROJECT))


def test_the_index_the_export_and_the_persisted_count_hold_the_same_rows(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    h, e = pair

    assert _indexed(h) == _indexed(e)
    assert {row[0] for row in _indexed(h)} == {C, HUB, *ADMITTED_K}
    assert _bundle(h) == _bundle(e)
    assert _expected_surfaceable(h) == _expected_surfaceable(e) == 2 + len(ADMITTED_K)


def test_the_index_builds_secret_scan_finds_alike_and_finds_the_served_plant(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """Check 9's equal half: no withheld row's plant reaches the count."""
    h, e = (corpus.index_build["secretFindings"] for corpus in pair)

    assert h == e
    assert h
    assert all(finding.startswith(f"{C}:") for finding in h)


def test_the_tools_that_name_no_item_answer_alike(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    _alike(
        pair,
        [
            ("project.list", {}),
            ("system.capabilities", {}),
            ("review.findings", {"projectId": PROJECT}),
            ("review.search", {"projectId": PROJECT}),
        ],
    )


def _drafts(item: str, fix_commit: str) -> list[Call]:
    named = {
        "projectId": PROJECT,
        "itemId": item,
        "title": "Drafted",
        "kind": "architecture",
        "owner": "platform-team",
        "author": "engineer@example.com",
        "description": "A draft naming a history row.",
        "body": "# Drafted\n\nA body.\n",
        "evidence": EVIDENCE,
        "sourceAnchors": [
            {
                "provider": "github",
                "sourceUri": f"https://github.com/{review.REPOSITORY}/pull/1#discussion_r1",
                "repository": review.REPOSITORY,
                "filePath": review.FILE_PATH,
            }
        ],
    }
    return [
        ("knowledge.proposeChange", {**named, "contentType": "text/markdown"}),
        (
            "knowledge.generateMigrationDraft",
            {
                "projectId": PROJECT,
                "document": {
                    "author": "engineer@example.com",
                    "description": "Retire it.",
                    "operations": [{"op": "deprecateItem", "itemId": item}],
                },
                "evidence": EVIDENCE,
            },
        ),
        (
            "review.generateKnowledgeCandidate",
            {
                **named,
                "repository": review.REPOSITORY,
                "recordKey": review.THREAD_SATISFYING,
                "fixCommit": fix_commit,
                "category": "reliability-rule",
            },
        ),
    ]


def test_the_drafting_tools_answer_alike_naming_every_id(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """Last in the module: a drafted proposal is written into the corpus it drafts against.

    An id the caller may not read drafts as a first revision, as an absent one does
    (ADR-0032 decision 6); an id it may read is refused as an unguarded update.
    """
    h, e = pair
    assert h.fix_commit == e.fix_commit

    answers = _alike(pair, [call for item in IDS for call in _drafts(item, h.fix_commit)])

    for tool, refused in (
        ("knowledge.proposeChange", {C, HUB, *ADMITTED_K}),
        ("knowledge.generateMigrationDraft", set()),
        ("review.generateKnowledgeCandidate", {C, HUB, *ADMITTED_K}),
    ):
        drafted = {key: answer for key, answer in answers.items() if key.startswith(f"{tool} ")}
        assert _refused(drafted, "itemId") == refused, tool
