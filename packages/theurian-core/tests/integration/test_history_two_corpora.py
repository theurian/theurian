"""ADR-0042 *Compliance* item 1's battery, the legs that run before the field exists (#273).

Today's migration schema refuses ``historyDisclosure``, so corpora H and E cannot
be built until D2c. The live pair is H⁻ against E⁻, each with every declaration
removed, built with the index last, with it built between steps 3 and 4 (#1282
round 1, adversarial M-4), and with it built after step 4 (#1287 round 1, F1); each
default call below answers byte-identically on the two outside :data:`EXCLUDED` and
:data:`AT_ACCEPTANCE`, under a fixed clock. The opt-in and declared
legs are ``test_history_opt_in_battery.py``'s, but for the build of H, which stays here
as a strict xfail; check 5 is not here.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, override

import pytest
import review_candidate_fixtures as review
from fakes.clock import FrozenClock
from history_corpus_support import (
    ABSENT,
    ADMITTED_K,
    ALIAS,
    BORN_WITHHELD,
    HUB,
    ITEMS,
    PROJECT,
    ROWS,
    SECRET,
    SIDEWAYS,
    UNTIL_THE_FIELD,
    WITHHELD,
    A,
    B,
    C,
    F,
    HistoryCorpus,
    build_declared_corpus,
    build_history_corpus,
    rid,
)
from label_inheritance_support import EVIDENCE
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from tool_result import structured_payload
from write_intent_population import registered_write_intent_names

from theurian.application.project_service import (
    ProjectPaths,
    ProjectRegistry,
    read_active_index_pointer,
)
from theurian.daemon.runner import build_server
from theurian.domain.context import RequestContext
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore
from theurian.mcp import tools, trace
from theurian.mcp.search import _NO_DRAFTS_INDEXED, _NOT_BUILT, _ranked_note

sys.path.append(str(Path(__file__).parent))
from test_input_schema_agreement import UNREAD_CONTEXT_KEYS, _derived, _effective_properties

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
#: The ADR's "Also excluded at acceptance": the second field only where it is one of
#: :data:`RANKED_NOTES`, keyed as the ADR spells them; any other note stays compared.
AT_ACCEPTANCE: Final = ("knowledge.search", "retrieval.stale", "retrieval.note")
RANKED_NOTES: Final = {f"_ranked_note(stale={s})": _ranked_note(stale=s) for s in (True, False)}
#: The ADR's `rootPath` sits on each record of `project.list`'s `projects`.
_AT: Final = {"rootPath": "projects.rootPath"}
_ADR_TEXT: Final = ADR.read_text(encoding="utf-8")
_TRACE_FIELDS: Final = json.loads(
    (REPO / "schemas/mcp/knowledge-trace-response.schema.json").read_text(encoding="utf-8")
)["properties"]
#: The ADR's "Every other field is compared, including …", its `recordedEdges*` expanded.
COMPARED: Final = [
    *re.findall(r"`(\w+)`", _ADR_TEXT[_ADR_TEXT.index("Every other field") :].split(".")[0]),
    *(f for f in _TRACE_FIELDS if f.startswith("recordedEdges") and f != "recordedEdgesCommit"),
]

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
        key: _masked(value, frozenset(p[1:] for p in paths if len(p) > 1 and p[0] == key))
        for key, value in node.items()
        if (key,) not in paths
    }


def _wire(tool: str, payload: dict[str, Any]) -> str:
    fields = EXCLUDED.get(tool, ())
    searched, stale, note = AT_ACCEPTANCE
    if tool == searched:
        head, _, leaf = note.partition(".")
        ranked = payload.get(head, {}).get(leaf) in RANKED_NOTES.values()
        fields = (*fields, stale, *([note] if ranked else []))
    paths = frozenset(tuple(_AT.get(f, f).split(".")) for f in fields)
    return json.dumps(_masked(payload, paths))


def _shaped(path: str, value: object) -> Any:
    """``{"a": [{"b": value}]}`` for ``a[].b``."""
    head, _, rest = path.partition(".")
    inner = _shaped(rest, value) if rest else value
    return {head[:-2]: [inner]} if head.endswith("[]") else {head: inner}


def _answers(corpus: HistoryCorpus, calls: list[Call], *, masked: bool = True) -> dict[str, str]:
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
                payload = structured_payload(result)
                answers[key] = _wire(tool, payload) if masked else json.dumps(payload)
        return answers

    return asyncio.run(run())


def _alike(corpora: tuple[HistoryCorpus, ...], calls: list[Call]) -> dict[str, str]:
    first, *rest = (_answers(corpus, calls) for corpus in corpora)
    for other in rest:
        assert other == first
    return first


def _refused(answers: dict[str, str], argument: str) -> set[str]:
    return {
        json.loads(key.split(" ", 1)[1])[argument]
        for key, answer in answers.items()
        if answer.startswith("refused: ")
    }


def _pair(base: Path, *, index_after: int | None) -> tuple[HistoryCorpus, HistoryCorpus]:
    """(H⁻, E⁻)."""
    build = partial(build_history_corpus, declare=False, index_after=index_after)
    return build(base / "h-minus", withheld=True), build(base / "e-minus", withheld=False)


@pytest.fixture(scope="module")
def built_last(tmp_path_factory: pytest.TempPathFactory) -> tuple[HistoryCorpus, HistoryCorpus]:
    return _pair(tmp_path_factory.mktemp("built-last"), index_after=None)


@pytest.fixture(scope="module")
def built_between(tmp_path_factory: pytest.TempPathFactory) -> tuple[HistoryCorpus, HistoryCorpus]:
    return _pair(tmp_path_factory.mktemp("built-between"), index_after=3)


@pytest.fixture(scope="module")
def built_after_shared(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[HistoryCorpus, HistoryCorpus]:
    """#1287 round 1's F1 order: the index is built after step 4, E⁻'s last."""
    return _pair(tmp_path_factory.mktemp("built-after-shared"), index_after=4)


@pytest.fixture(scope="module", params=["built_last", "built_between", "built_after_shared"])
def pair(request: pytest.FixtureRequest) -> tuple[HistoryCorpus, HistoryCorpus]:
    chosen: tuple[HistoryCorpus, HistoryCorpus] = request.getfixturevalue(request.param)
    return chosen


@pytest.fixture(autouse=True)
def _frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """``knowledge.get`` prices ``freshness`` on ``datetime.now(UTC)`` itself (``mcp/tools.py``)."""
    monkeypatch.setattr(tools, "datetime", _Frozen)


# -- the comparator -----------------------------------------------------------


def test_the_excluded_fields_and_drafting_tools_are_the_ones_adr_0042_names(
    tmp_path: Path,
) -> None:
    text = _ADR_TEXT
    passage = text[text.index("differ between any two corpora:") : text.index("Every other field")]
    named = [token for token in re.findall(r"`([^`]+)`", passage) if not token.startswith("mcp/")]
    listed = [
        part
        for tool, fields in EXCLUDED.items()
        if tool not in DRAFTING
        for part in (tool, *fields)
    ]
    server = build_server(ProjectRegistry.default(tmp_path))

    assert named == [*listed, *EXCLUDED[DRAFTING[0]]]
    assert len({EXCLUDED[tool] for tool in DRAFTING}) == 1
    assert set(DRAFTING) == registered_write_intent_names(server)
    assert all(f"`{tool}`" in text for tool in DRAFTING)
    assert [field for field in COMPARED if not field.startswith("recordedEdges")] == [
        "itemCount",
        "itemsByStatus",
        "integrity",
        "count",
        "usedTokens",
        "truncated",
    ]
    assert len([field for field in COMPARED if field.startswith("recordedEdges")]) == 6
    assert "the other six `recordedEdges*` fields" in text


def test_the_fields_excluded_at_acceptance_are_the_ones_adr_0042_names() -> None:
    passage = _ADR_TEXT[
        _ADR_TEXT.index("Also excluded at acceptance:") : _ADR_TEXT.index("Derivation, at")
    ]
    named = [token for token in re.findall(r"`([^`]+)`", passage) if not token.startswith("mcp/")]

    assert named == [*AT_ACCEPTANCE, *RANKED_NOTES]


@pytest.mark.parametrize(
    ("notes", "alike"),
    [
        (tuple(RANKED_NOTES.values()), True),
        ((_NOT_BUILT.note, _NO_DRAFTS_INDEXED.note), False),
        ((_ranked_note(stale=False), _NOT_BUILT.note), False),
    ],
    ids=["ranked", "fallback", "ranked-and-fallback"],
)
def test_the_comparator_masks_a_search_note_only_where_it_is_a_ranked_one(
    notes: tuple[str, str], alike: bool
) -> None:
    one, other = (_wire("knowledge.search", _shaped("retrieval.note", note)) for note in notes)

    assert (one == other) is alike


@pytest.mark.parametrize(
    ("tool", "path", "alike"),
    [
        ("knowledge.search", "retrieval.snapshotId", True),
        ("knowledge.search", "retrieval.stale", True),
        ("knowledge.search", "retrieval.staleAgainst", False),
        ("knowledge.search", "results[].revisionId", False),
        ("knowledge.search", "results[].retrieval.snapshotId", False),
        ("project.list", "projects[].rootPath", True),
        ("knowledge.proposeChange", "revisionId", True),
        ("knowledge.proposeChange", "currentItem.revisionId", False),
        ("knowledge.status", "stateHash", True),
        ("knowledge.status", "integrity.stateHash", False),
    ],
)
def test_the_comparator_masks_an_excluded_field_where_the_adr_puts_it_alone(
    tool: str, path: str, alike: bool
) -> None:
    assert (_wire(tool, _shaped(path, 1)) == _wire(tool, _shaped(path, 2))) is alike


@pytest.mark.parametrize("field", COMPARED)
def test_each_field_the_adr_names_as_compared_is_compared_at_any_depth(field: str) -> None:
    for tool in (*EXCLUDED, "knowledge.get"):
        for path in (field, f"results[].{field}"):
            assert _wire(tool, _shaped(path, 1)) != _wire(tool, _shaped(path, 2)), tool


def test_alike_is_byte_identical_so_key_order_counts() -> None:
    assert _wire("knowledge.status", {"a": 1, "b": 2}) != _wire(
        "knowledge.status", {"b": 2, "a": 1}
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
#: Withheld items written more than one revision, and how many; the last is current.
REVISIONS: Final = {
    "history.e-revision": 2,
    "history.g-upsert": 3,
    "history.g-approved": 3,
    "history.g-inplace": 2,
    "history.g-reordered": 2,
}
HELD_REVISIONS: Final = {(A, rid(A, 1))} | {
    (item, rid(item, n)) for item in WITHHELD for n in range(1, REVISIONS.get(item, 1) + 1)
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
    assert items_h - items_e == {
        (
            item,
            status,
            "confidential" if item == F else "internal",
            rid(item, REVISIONS.get(item, 1)),
        )
        for item, status in WITHHELD.items()
    }
    assert revisions_e < revisions_h
    assert revisions_h - revisions_e == HELD_REVISIONS
    assert _rows(h, RELATION_ROWS) - _rows(e, RELATION_ROWS) == HELD_RELATIONS
    assert _rows(e, RELATION_ROWS) == {(B, S, A), (C, S, B), *((HUB, S, k) for k in ADMITTED_K)}
    assert _rows(h, "SELECT alias, item_id FROM knowledge_aliases") == {(ALIAS, "history.b-bare")}
    assert not _rows(e, "SELECT alias, item_id FROM knowledge_aliases")
    assert _rows(e, edges) == {("src/history.py", C)}
    assert _rows(h, edges) == {("src/history.py", C), ("src/history.py", SIDEWAYS)}


def test_every_withheld_revision_and_relation_note_carries_the_plant(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """Check 9's equality bites only through these plants."""
    h = pair[0].database
    revisions = _rows(
        h,
        "SELECT r.item_id, r.revision_id, r.title, r.body, a.source_uri "
        "FROM knowledge_revisions r JOIN source_anchors a USING (revision_id)",
    )
    notes = "SELECT source_item_id, relation_type, target_item_id, note FROM knowledge_relations"
    held = [row for row in revisions if row[:2] in HELD_REVISIONS]
    held_notes = [row[3] for row in _rows(h, notes) if row[:3] in HELD_RELATIONS]

    assert len(held) == len(HELD_REVISIONS)
    assert all(SECRET in text for row in held for text in row[2:])
    assert len(held_notes) == len(HELD_RELATIONS)
    assert all(SECRET in note for note in held_notes)


def test_row_j_lists_ahead_of_bs_successor_and_row_k_interleaves_the_admitted_set(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    successors = [far for kind, far in _listed(pair[0].database, B) if kind == "superseded_by"]
    hub = [far for _, far in _listed(pair[0].database, HUB)]

    assert successors == [*sorted(ROWS["j"]), C]
    assert [far in ADMITTED_K for far in hub] == [True, False, True, False, True, False, True]


@UNTIL_THE_FIELD
def test_corpus_h_builds_with_its_declarations(tmp_path: Path) -> None:
    corpus = build_declared_corpus(tmp_path, withheld=True)

    assert {row[:2] for row in _rows(corpus.database, ITEM_ROWS) if row[0] in WITHHELD} == set(
        WITHHELD.items()
    )


# -- checks 1 and 7, default path -------------------------------------------------


GET_CALLS: Final[list[Call]] = [
    ("knowledge.get", {"projectId": PROJECT, "itemId": item, "includeUnapproved": flag})
    for item in IDS
    for flag in (False, True)
]


def test_knowledge_get_answers_alike_on_every_id_under_either_flag(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    answers = _alike(pair, GET_CALLS)

    assert _refused(answers, "itemId") == REFUSED


EDGE_TYPES: Final[tuple[dict[str, str], ...]] = (
    {},
    {"edgeType": "supersedes"},
    {"edgeType": "superseded_by"},
)
TRACE_CALLS: Final[list[Call]] = [
    ("knowledge.trace", {"projectId": PROJECT, **start, "depth": depth, **edge})
    for start in [
        *({"startId": item} for item in IDS),
        *(
            {"startId": "src/history.py", "startType": "code", "direction": way}
            for way in ("outgoing", "incoming", "both")
        ),
    ]
    for depth in range(1, 5)
    for edge in EDGE_TYPES
]
ROW_K_CALLS: Final[list[Call]] = [
    ("knowledge.trace", {"projectId": PROJECT, "startId": HUB, "depth": depth, **edge})
    for depth in (1, 4)
    for edge in EDGE_TYPES
]


def test_knowledge_trace_answers_alike_from_every_id(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    answers = _alike(pair, TRACE_CALLS)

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

    _alike(pair, ROW_K_CALLS)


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
    {"asOf": "2026-10-01T00:00:00Z"},
)
SEARCH_CALLS: Final[list[Call]] = [
    ("knowledge.search", {"projectId": PROJECT, "query": query, **flags})
    for query in SEARCH_QUERIES
    for flags in SEARCH_FLAGS
]


@pytest.mark.parametrize(
    "calls",
    [SEARCH_CALLS, GET_CALLS, TRACE_CALLS],
    ids=["knowledge.search", "knowledge.get", "knowledge.trace"],
)
def test_the_battery_sends_every_input_its_schema_offers(calls: list[Call], tmp_path: Path) -> None:
    """Of the unread context keys, only those this tool's own handler does not read are
    left out, so a new context key and a handler that starts reading one both go RED."""
    [tool] = {tool for tool, _ in calls}
    by_id = {
        document["$id"]: document
        for document in (
            json.loads(path.read_text(encoding="utf-8"))
            for path in (REPO / "schemas/mcp").glob("*.json")
        )
    }
    schema = by_id[f"https://theurian.dev/schemas/mcp/{tool.replace('.', '-')}-input.schema.json"]
    read = set(_derived(build_server(ProjectRegistry.default(tmp_path)), tool)["properties"])
    offered = (
        set(_effective_properties(schema, by_id)) - {"projectId"} - (UNREAD_CONTEXT_KEYS - read)
    )

    assert {key for _, arguments in calls for key in arguments} - {"projectId"} == offered


def test_knowledge_search_answers_alike_under_every_flag(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    answers = _alike(pair, SEARCH_CALLS)

    served = json.loads(answers[f"knowledge.search {json.dumps(SEARCH_CALLS[0][1])}"])
    assert {result["itemId"] for result in served["results"]} == {C, HUB, *ADMITTED_K}
    assert "integrity" not in served


def test_after_the_last_shared_write_unmasked_search_differs_in_stale_and_its_note(
    built_after_shared: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """The order reaches the exclusion: the leg above is alike only through it."""
    unmasked = [
        json.loads(answer)["retrieval"]
        for corpus in built_after_shared
        for answer in _answers(corpus, SEARCH_CALLS[:1], masked=False).values()
    ]

    assert [(r["stale"], r["note"]) for r in unmasked] == [
        (stale, _ranked_note(stale=stale)) for stale in (True, False)
    ]


#: From one served result to all six. Pricing the envelope on the note sent left at least
#: two of these budgets between the stale and the fresh corpus's cut, at every cut (#1296
#: round 1, security HIGH-1).
BUDGET_CALLS: Final[list[Call]] = [
    ("knowledge.search", {"projectId": PROJECT, "query": "history", "limit": 50, "maxTokens": n})
    for n in range(100, 2401, 20)
]


def test_knowledge_search_answers_alike_at_every_budget_across_the_result_boundary(
    built_after_shared: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    answers = [json.loads(answer) for answer in _alike(built_after_shared, BUDGET_CALLS).values()]

    assert {a["count"] for a in answers} == set(range(1, 7))


def test_stale_compares_the_published_build_state_with_the_canonical_state(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """ADR-0042's derivation for excluding it, which the mask cannot see (#1296 round 1,
    code-review M-1)."""
    calls: list[Call] = [("knowledge.status", {"projectId": PROJECT}), SEARCH_CALLS[0]]
    for corpus in pair:
        status, search = (json.loads(a) for a in _answers(corpus, calls, masked=False).values())

        assert search["retrieval"]["stale"] is (
            _published(corpus, "stateHash") != status["stateHash"]
        )


def test_knowledge_status_answers_alike(pair: tuple[HistoryCorpus, HistoryCorpus]) -> None:
    """Equal ``integrity`` on both would also hold with both reporting damage."""
    [answer] = _alike(pair, [("knowledge.status", {"projectId": PROJECT})]).values()
    status = json.loads(answer)

    assert status["itemsByStatus"] == {"approved": 2 + len(ADMITTED_K)}
    assert "integrity" not in status


def _published(corpus: HistoryCorpus, field: str = "indexBuildId") -> str:
    build = read_active_index_pointer(ProjectPaths.of(corpus.root)).payload
    assert build is not None, "the corpus published no index"
    return str(build[field])


def _indexed(corpus: HistoryCorpus, build: str | None = None) -> list[tuple[Any, ...]]:
    index = ProjectPaths.of(corpus.root).index_for(build or _published(corpus))
    with closing(sqlite3.connect(index)) as connection:
        return connection.execute(
            "SELECT item_id, revision_id, ordinal, text FROM chunks ORDER BY 1, 2, 3"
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
    built_last: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """Check 9's equal half: no withheld row's plant reaches the count."""
    h, e = (corpus.index_build["secretFindings"] for corpus in built_last)

    assert h == e
    assert h
    assert all(finding.startswith(f"{C}:") for finding in h)


def test_a_build_between_withdrawals_indexes_the_rows_steps_4_to_6_withdraw(
    built_between: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """The fixture reaches the purge: the step-3 build indexed each withheld row then
    ``approved``, except ``confidential`` F.

    Check 9's findings differ under this order by construction: they are the step-3
    build's, which name A's plant in both corpora and withheld rows' plants in H⁻ alone.
    They stop at ``MAX_FINDINGS``, short of the whole item set, so this leg reads the
    build's own file, which the purge copies forward rather than edits.
    """
    h, e = ({row[0] for row in _indexed(c, c.index_build["indexBuildId"])} for c in built_between)
    shared = {A, B, C, HUB, *ADMITTED_K}

    assert (h, e) == (shared | (set(WITHHELD) - BORN_WITHHELD - {F}), shared)


def test_a_build_between_withdrawals_publishes_the_purge_and_no_rebuild(
    built_between: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    """The final index rows' equality, which ``pair`` runs under every order, is the
    purge's only while the purge published the final index: a rebuild after the second
    apply hid a purge that kept ``deprecated`` rows (#1287 round 1)."""
    assert [(c.index_purge["published"], c.index_purge["indexBuildId"]) for c in built_between] == [
        (True, _published(c)) for c in built_between
    ]


NO_ITEM_CALLS: Final[list[Call]] = [
    ("project.list", {}),
    ("system.capabilities", {}),
    ("review.findings", {"projectId": PROJECT}),
    ("review.search", {"projectId": PROJECT}),
]


def test_the_tools_that_name_no_item_answer_alike(
    pair: tuple[HistoryCorpus, HistoryCorpus],
) -> None:
    _alike(pair, NO_ITEM_CALLS)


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
    """Defined last, so it runs last of each order's ``pair`` legs: a drafted proposal is
    written into the corpus it drafts against.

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
