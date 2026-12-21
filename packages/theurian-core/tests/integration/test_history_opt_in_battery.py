"""ADR-0042 *Compliance* item 1's opt-in and declared legs (#273), strict xfails until D2c.

Each leg builds H, E or both with their declarations, which today's migration schema
refuses, so each xfails on that refusal. If D2c lands ``historyDisclosure`` before the
opt-in, D2c's first PR splits the marker: ``test_corpus_h_builds_with_its_declarations``
keeps ``UNTIL_THE_FIELD`` and goes live, and these legs take their own, keyed on
``includeSuperseded`` in the ``knowledge.get`` and ``knowledge.trace`` input schemas, with
a ``raises=`` for that state. Re-keyed with ``raises=CorpusRefusedError`` kept, every leg
fails, since none then raises it. Check 5 is D2c's review round's.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from history_corpus_support import (
    ADMITTED_K,
    BUILT_AT,
    ITEMS,
    PROJECT,
    ROWS,
    SIDEWAYS,
    UNTIL_THE_FIELD,
    WITHHELD,
    WITHHELD_SUCCESSORS,
    A,
    B,
    C,
    F,
    HistoryCorpus,
    apply_step,
    build_declared_corpus,
    build_history_corpus,
    cli,
    rid,
)
from label_inheritance_support import EVIDENCE
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from tool_result import structured_payload

from theurian.daemon.runner import build_server
from theurian.domain.enums import RelationType
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.domain.knowledge import KnowledgeRelation
from theurian.infrastructure.sqlite.connection import write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter
from theurian.mcp import tools, trace
from theurian.security.content_secrets import MAX_FINDINGS

sys.path.append(str(Path(__file__).parent))
from test_history_two_corpora import (
    GET_CALLS,
    HELD_REVISIONS,
    IDS,
    NO_ITEM_CALLS,
    REFUSED,
    ROW_K_CALLS,
    SEARCH_CALLS,
    TRACE_CALLS,
    Call,
    S,
    _alike,
    _answers,
    _bundle,
    _drafts,
    _expected_surfaceable,
    _Frozen,
    _frozen,  # noqa: F401 -- autouse: the fixed clock for knowledge.get's freshness
    _indexed,
    _listed,
    _refused,
)

pytestmark = [pytest.mark.integration, UNTIL_THE_FIELD]

#: Decision 2.4's walk limit, lowered through this seam; D2c re-keys it to the name it records.
WALK_LIMIT: Final = "theurian.mcp.history.WALK_LIMIT"
ITEM_READS: Final = ("get_item_exact_metadata", "get_item_metadata", "get_item_exact", "get_item")
BARE: Final = "history.b-bare"

type Corpora = tuple[HistoryCorpus, HistoryCorpus, HistoryCorpus]


def _get(item: str) -> Call:
    return ("knowledge.get", {"projectId": PROJECT, "itemId": item})


def _trace(start: str, depth: int) -> Call:
    return ("knowledge.trace", {"projectId": PROJECT, "startId": start, "depth": depth})


def _opted(call: Call, value: bool = True) -> Call:
    tool, arguments = call
    return tool, {**arguments, "includeSuperseded": value}


def _only(answers: dict[str, str], tool: str, value: bool) -> dict[str, str]:
    flag = f'"includeSuperseded": {json.dumps(value)}'
    return {key: answer for key, answer in answers.items() if key.startswith(tool) and flag in key}


def _leaves(node: Any) -> list[Any]:
    if isinstance(node, dict):
        node = list(node.values())
    if isinstance(node, list):
        return [leaf for value in node for leaf in _leaves(value)]
    return [node]


def _dates(node: Any) -> set[datetime]:
    """Every ISO 8601 leaf ``node`` carries, whatever field D2c names it."""
    found = set()
    for leaf in _leaves(node):
        with contextlib.suppress(TypeError, ValueError):
            found.add(datetime.fromisoformat(leaf))
    return found


def _ids(node: Any) -> set[str]:
    return {leaf for leaf in _leaves(node) if leaf in ITEMS}


def _on(day: int) -> datetime:
    """Step ``day``'s migration ``createdAt``."""
    return datetime(2026, 8, day, 10, tzinfo=UTC)


@pytest.fixture(scope="module")
def corpora(tmp_path_factory: pytest.TempPathFactory) -> Corpora:
    """(H, E, H⁻), asserting check 3's positive half first: with the field admitted and no
    opt-in, the equalities between them held (measured), so a leg on them fails until
    the opt-in serves A and B."""
    base = tmp_path_factory.mktemp("opt-in")
    built = (
        build_declared_corpus(base / "h", withheld=True),
        build_declared_corpus(base / "e", withheld=False),
        build_history_corpus(base / "h-minus", declare=False, withheld=True),
    )
    for corpus in built[:2]:
        served = _answers(corpus, [_opted(_get(A)), _opted(_get(B))])
        assert not _refused(served, "itemId"), "positive control: the opt-in refuses A or B"
    return built


@pytest.fixture(scope="module")
def opted(corpora: Corpora) -> tuple[dict[str, str], dict[str, str]]:
    """Check 2's answers on (H, E), under the fixed clock."""
    calls = [_opted(call, value) for call in (*GET_CALLS, *TRACE_CALLS) for value in (True, False)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tools, "datetime", _Frozen)
        return _answers(corpora[0], calls), _answers(corpora[1], calls)


@pytest.fixture
def fresh(tmp_path: Path) -> HistoryCorpus:
    """An H of its own, for a leg that writes to it."""
    return build_declared_corpus(tmp_path, withheld=True)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Counter[tuple[str, str]]:
    """Item reads counted by (method, id) as ``test_knowledge_trace.py``'s ``reads``
    counts them, and the two revision reads beside them."""
    counted: Counter[tuple[str, str]] = Counter()
    for name in (*ITEM_READS, "get_revision", "list_revisions"):
        real = getattr(SqliteCanonicalStore, name)

        def counting(self: Any, context: Any, key: Any, *, _n: str = name, _r: Any = real) -> Any:
            counted[_n, key.value] += 1
            return _r(self, context, key)

        monkeypatch.setattr(SqliteCanonicalStore, name, counting)
    return counted


# -- checks 1 and 7, H's leg: the default path ----------------------------------


def test_check_1_every_default_call_answers_alike_on_h_e_and_h_minus(corpora: Corpora) -> None:
    _alike(
        corpora,
        [
            *GET_CALLS,
            *TRACE_CALLS,
            *SEARCH_CALLS,
            *NO_ITEM_CALLS,
            ("knowledge.status", {"projectId": PROJECT}),
        ],
    )


def test_check_7_the_index_the_export_and_the_persisted_count_are_alike_on_h_e_and_h_minus(
    corpora: Corpora,
) -> None:
    h, e, h_minus = corpora

    assert _indexed(h) == _indexed(e) == _indexed(h_minus)
    assert _bundle(h) == _bundle(e) == _bundle(h_minus)
    assert _expected_surfaceable(h) == _expected_surfaceable(e) == _expected_surfaceable(h_minus)


# -- checks 2 and 3: the opt-in path -------------------------------------------


def test_check_2_every_opt_in_call_answers_alike_on_h_and_e(
    opted: tuple[dict[str, str], dict[str, str]],
) -> None:
    """Decision 1 consults the history predicate for an endpoint of a ``supersedes``
    relation and does not say whether a trace may start from a history row, so the trace
    half leaves A and B open."""
    h, e = opted
    traced = _refused(_only(h, "knowledge.trace", True), "startId")

    assert h == e
    assert [_refused(_only(h, "knowledge.get", value), "itemId") for value in (True, False)] == [
        REFUSED - {A, B},
        REFUSED,
    ]
    assert _refused(_only(h, "knowledge.trace", False), "startId") == REFUSED
    assert REFUSED >= traced >= REFUSED - {A, B}


#: Decision 4's labels: status, the one successor the call admits, and the dates of the
#: current revision and of the live declaration (A's revision is step 2's; B's revision
#: and both declarations are step 4's).
LABELS: Final = {A: ("deprecated", B, {_on(2), _on(4)}), B: ("superseded", C, {_on(4)})}


def test_check_3_the_opt_in_serves_a_and_b_labelled_and_the_default_serves_neither(
    corpora: Corpora,
) -> None:
    """The successor label is read off ``knowledge.trace``'s nodes alone: decision 2.2 makes
    a history row a visible endpoint of its ``supersedes`` relations, so the successor's id
    reaches ``knowledge.get``'s ``relations`` with or without a label."""
    for corpus in corpora[:2]:
        *got, traced = (
            json.loads(answer)
            for answer in _answers(
                corpus, [*(_opted(_get(item)) for item in LABELS), _opted(_trace(C, 2))]
            ).values()
        )
        *refusals, untraced = _answers(
            corpus, [*(_get(item) for item in LABELS), _trace(C, 2)]
        ).values()
        nodes = {node["nodeId"]: node for node in traced["nodes"]}

        assert [(item["status"], item["revisionId"], _dates(item)) for item in got] == [
            (status, rid(item, 2), dates) for item, (status, _, dates) in LABELS.items()
        ]
        assert [
            (_ids(nodes[item]), status in _leaves(nodes[item]), _dates(nodes[item]))
            for item, (status, _, _) in LABELS.items()
        ] == [({item, successor}, True, dates) for item, (_, successor, dates) in LABELS.items()]
        assert [answer.startswith("refused: ") for answer in refusals] == [True] * len(LABELS)
        assert not _ids(json.loads(untraced)["nodes"]) & set(LABELS)


# -- check 4: read discipline ----------------------------------------------------


@pytest.mark.parametrize(
    "call", [_opted(_get(A)), _opted(_trace(C, 4))], ids=["knowledge.get", "knowledge.trace"]
)
def test_check_4_a_withheld_row_is_judged_on_its_pointer_and_never_a_revision(
    corpora: Corpora,
    reads: Counter[tuple[str, str]],
    call: Call,
) -> None:
    """T-26: a withheld row's verdict reads no body. Row (j)'s rows are judged only once
    the walk passes B, which the default never admits."""
    _answers(corpora[0], [call])

    withheld = {(method, key) for method, key in reads if key in WITHHELD}
    revisions = {key for method, key in reads if method == "get_revision"}

    assert set(ROWS["j"]) <= {item for _, item in withheld}
    assert {method for method, _ in withheld} == {"get_item_exact_metadata"}
    assert not revisions & {revision for _, revision in HELD_REVISIONS}


# -- check 6: what a walk reads --------------------------------------------------


def _reach(database: Path, visited: set[str]) -> set[str]:
    """Decision 2.4's bound: the rows a walk visits and the far ends of their relations."""
    return visited | {far for item in visited for _, far in _listed(database, item)}


@pytest.mark.parametrize(
    ("start", "limit"),
    [
        pytest.param(A, 1, id="a-chain-longer-than-the-limit"),
        pytest.param(B, None, id="row-j"),
    ],
)
def test_check_6_a_walk_reads_no_row_past_the_relations_of_the_rows_it_visits(
    corpora: Corpora,
    reads: Counter[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    start: str,
    limit: int | None,
) -> None:
    """The bound counts ``start`` and B as visited; under a limit of 1, A's head C lies
    past the limit."""
    if limit is not None:
        monkeypatch.setattr(WALK_LIMIT, limit)

    [answer] = _answers(corpora[0], [_opted(_get(start))]).values()

    read = {item for method, item in reads if method in ITEM_READS}
    assert (answer.startswith("refused: "), B in read) == (limit is not None, True)
    assert read <= _reach(corpora[0].database, {start, B})


def test_check_6_a_supersedes_cycle_ends_the_walk_within_its_rows_relations(
    fresh: HistoryCorpus, reads: Counter[tuple[str, str]]
) -> None:
    """A state built before INV-6's enforcement may hold a cycle, so it is written to the
    state directly: ``migrate apply`` refuses this one (measured)."""
    with write_transaction(fresh.database, fresh.root.parent / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for source, target in ((BARE, SIDEWAYS), (SIDEWAYS, BARE), (C, SIDEWAYS)):
            writer.add_relation(
                KnowledgeRelation(
                    ProjectId(PROJECT),
                    ItemId(source),
                    RelationType.SUPERSEDES,
                    ItemId(target),
                    BUILT_AT,
                )
            )
    successors = [far for kind, far in _listed(fresh.database, SIDEWAYS) if kind == "superseded_by"]
    assert successors == [BARE, C], "the cycle lists ahead of the head"
    reads.clear()

    [answer] = _answers(fresh, [_opted(_get(BARE))]).values()

    assert not answer.startswith("refused: ")
    assert {item for method, item in reads if method in ITEM_READS} <= _reach(
        fresh.database, {BARE, SIDEWAYS}
    )


# -- check 8: a write between two requests ---------------------------------------


async def _served(server: Any, item: str) -> dict[str, Any] | None:
    try:
        return structured_payload(await server.call_tool(*_opted(_get(item))))
    except SdkToolError:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item", "write", "before"),
    [
        pytest.param(A, lambda s: s.deprecate(A), True, id="a-declaration-ended"),
        pytest.param(F, lambda s: s.reclassify(F, "internal"), False, id="a-lowering"),
        pytest.param(BARE, lambda s: s.relate(C, S, BARE), False, id="an-added-successor"),
        pytest.param(
            "history.a-undeclared",
            lambda s: s.deprecate("history.a-undeclared", declared_over=1),
            False,
            id="a-declaring-self-transition",
        ),
    ],
)
async def test_check_8_a_write_between_two_requests_moves_what_the_second_serves(
    fresh: HistoryCorpus, item: str, write: Any, before: bool
) -> None:
    server = build_server(fresh.registry)
    first = await _served(server, item)

    apply_step(fresh, write)
    second = await _served(server, item)

    assert (first is not None, second is not None) == (before, not before)


@pytest.mark.asyncio
async def test_check_8_a_second_declaring_write_dates_the_label_by_its_migration(
    fresh: HistoryCorpus,
) -> None:
    server = build_server(fresh.registry)
    first = await _served(server, A)

    apply_step(fresh, lambda s: s.deprecate(A, declared_over=2))
    second = await _served(server, A)

    assert (_dates(first), _dates(second)) == ({_on(2), _on(4)}, {_on(2), _on(7)})


# -- check 9: the secret scan ------------------------------------------------------

#: A's and B's plants in title, body and source anchor, and the B→A and C→B notes.
DECLARED_PLANTS: Final = 2 * 3 + 2


def test_check_9_the_build_finds_alike_on_h_and_e_and_exactly_the_declared_plants_beyond_h_minus(
    corpora: Corpora,
) -> None:
    """Counts, not a superset: the scan stops at ``MAX_FINDINGS`` (#1287), which H stays under."""
    h, e, h_minus = (corpus.index_build["secretFindings"] for corpus in corpora)

    assert h == e
    assert (len(h) - len(h_minus), len(h) < MAX_FINDINGS) == (DECLARED_PLANTS, True)


def _accept_a_drafted_declaration(
    corpus: HistoryCorpus, item: str, revision: int
) -> tuple[int, bool]:
    """``propose accept``'s exit, and whether its output names the plant's detector."""
    document = {
        "author": "engineer@example.com",
        "description": "Declare its history.",
        "operations": [
            {
                "op": "deprecateItem",
                "itemId": item,
                "expectedRevision": rid(item, revision),
                "historyDisclosure": "disclosable",
            }
        ],
    }
    drafted = structured_payload(
        asyncio.run(
            build_server(corpus.registry).call_tool(
                "knowledge.generateMigrationDraft",
                {"projectId": PROJECT, "document": document, "evidence": EVIDENCE},
            )
        )
    )
    accepted = cli(corpus, "propose", "accept", drafted["proposalId"])
    return accepted.exit_code, "aws-access-key-id" in accepted.output


def test_check_9_accept_under_block_refuses_a_declaration_over_a_planted_body_or_note(
    fresh: HistoryCorpus,
) -> None:
    """Decision 3.7's scan of the body a ``deprecateItem`` covers and of its item's
    ``supersedes`` notes in either direction: today's ``accept`` accepted all five (measured
    with the field admitted). BARE's body, title and anchor are planted; of the admitted (k)
    rows, one carries a planted incoming note, one nothing, one a planted body alone and one
    a planted outgoing note."""
    noted, clean, body, outgoing = ADMITTED_K

    def plant(s: Any) -> None:
        s.relate(C, S, noted)
        s.revise(body, 2, "approved", expected=1, planted="body")
        s.relate(outgoing, S, "history.g-deprecate")

    apply_step(fresh, plant)
    (fresh.root / ".theurian/config.yaml").write_text("security:\n  secretScan: block\n")

    outcomes = {
        item: _accept_a_drafted_declaration(fresh, item, revision)
        for item, revision in ((BARE, 1), (noted, 1), (clean, 1), (body, 2), (outgoing, 1))
    }

    assert outcomes == {
        BARE: (1, True),
        noted: (1, True),
        clean: (0, False),
        body: (1, True),
        outgoing: (1, True),
    }


# -- rows (a) to (k) on the opt-in path -----------------------------------------


@pytest.mark.parametrize("limit", range(1, WITHHELD_SUCCESSORS + 1))
def test_row_j_spends_no_walk_limit_on_the_withheld_successors_listed_first(
    corpora: Corpora,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    """AC5, for every L ≤ N: B's N withheld successors list ahead of C (D2b-2's
    ``test_row_j_lists_ahead_of_bs_successor_and_row_k_interleaves_the_admitted_set``),
    and A's head is two steps away."""
    monkeypatch.setattr(WALK_LIMIT, limit)

    answers = _alike(corpora[:2], [_opted(_get(A)), _opted(_get(B)), _opted(_trace(B, 1))])

    assert _refused(_only(answers, "knowledge.get", True), "itemId") == (
        {A} if limit == 1 else set()
    )


@pytest.mark.parametrize("row", sorted([*ROWS, "h"]))
def test_no_row_a_to_k_reaches_an_opt_in_answer(
    opted: tuple[dict[str, str], dict[str, str]], row: str
) -> None:
    """Row (g)'s endings among them, which only the opt-in path can show (#1282 round 2)."""
    served = "".join(answer for answer in opted[0].values() if not answer.startswith("refused: "))
    named = (
        [json.dumps(rid(A, 1)), "history.a revision 1"]
        if row == "h"
        else [json.dumps(item) for item in ROWS[row]]
    )

    assert [name for name in named if name in served] == []


@pytest.mark.parametrize("limit", ["MAX_NODES", "MAX_EDGES"])
def test_row_k_fills_a_lowered_trace_limit_alike_on_the_opt_in_path(
    corpora: Corpora,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    for value in range(1, len(ADMITTED_K) + 2):
        monkeypatch.setattr(trace, limit, value)
        _alike(corpora[:2], [_opted(call) for call in ROW_K_CALLS])


def test_check_7_the_drafting_tools_answer_alike_on_h_e_and_h_minus(corpora: Corpora) -> None:
    """Defined last: a drafted proposal is written into the corpus it drafts against."""
    _alike(corpora, [call for item in IDS for call in _drafts(item, corpora[0].fix_commit)])
