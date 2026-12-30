"""`knowledge.trace`: its gate, two-corpora equality at every hop, and its bounds (#1034).

ADR-0040 decisions 6-9. Corpus A holds a draft item W and the relations naming
it; corpus B never held W. Both are built by the real CLI and then handed the
same recorded edges, alias and walk record by direct writes: decision 3(b) makes
those a function of Git alone, so writing them identically is what "both share
one Git history" means for every field a trace publishes.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final, NoReturn

import pytest
from git_harness import commit_migrations
from jsonschema import Draft202012Validator
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from mcp.types import CallToolResult, TextContent
from migration_fixtures import body_pin
from tool_result import structured_payload
from typer.testing import CliRunner

from theurian.application.project_service import (
    ProjectPaths,
    ProjectRegistry,
    read_active_state,
    write_active_state,
)
from theurian.cli.main import app
from theurian.daemon.runner import build_server
from theurian.domain.context import RequestContext
from theurian.domain.enums import (
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    TraceNodeType,
    TrustLevel,
)
from theurian.domain.identifiers import EdgeId, ItemId, MigrationId, ProjectId, RevisionId
from theurian.domain.knowledge import (
    KnowledgeAlias,
    KnowledgeItem,
    KnowledgeRevision,
    RevisionMetadata,
    SourceAnchor,
)
from theurian.domain.migration import MIGRATION_ENGINE_VERSION
from theurian.domain.project import Project
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.domain.values import MARKDOWN, ValidityPeriod
from theurian.infrastructure.determinism import SystemClock
from theurian.infrastructure.sqlite.connection import create_database, write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter
from theurian.mcp.tools import _trace_gates
from theurian.mcp.trace import (
    MAX_DEPTH,
    MAX_START_ID_CHARS,
    MAX_VOCABULARY_CHARS,
    TraceDirection,
    run_trace,
)

from mcp_wire_session import headers, mcp_session, open_client, payload  # isort: skip

pytestmark = pytest.mark.integration

PROJECT: Final = "demo"
START: Final = "architecture.start"
PEER: Final = "architecture.peer"
BEYOND: Final = "architecture.beyond"
W: Final = "architecture.withheld"
ALIAS: Final = "architecture.old-start"
HUB_UNDER, HUB_OVER, HUB_EDGES, HUB_EDGES_OVER = (
    f"architecture.{slug}" for slug in ("hub-under", "hub-over", "hub-edges", "hub-edges-over")
)
#: In every title and body, and in no id, so a response carrying either is found by search.
SENTINEL: Final = "sentinel-5c1e"
NOW: Final = datetime(2026, 9, 1, tzinfo=UTC)
#: walk_commit, shallow_digest, depth_bounded, budget_bounded, capped_digest.
WALK: Final = ("c" * 40, "d" * 64, True, False, None)
#: Every field set, and a path git would quote, so a field dropped or re-encoded shows.
ANCHOR: Final = SourceAnchor(
    provider="git",
    source_uri="git://demo/src/署名付きトークンを持つ.py",
    repository="demo",
    commit_sha="e" * 40,
    blob_sha="f" * 40,
    file_path="src/署名付きトークンを持つ.py",
    line_start=3,
    line_end=7,
    external_id="ext-1",
)
#: Not representable in fewer digits, so any rounding on the way out changes it.
CONFIDENCE: Final = 0.1 + 0.2

runner = CliRunner()


def _item(slug: str, index: int, status: str = "approved", sensitivity: str | None = None) -> str:
    ceiling = "" if sensitivity is None else f"      sensitivity: {sensitivity}\n"
    trust = "reviewed" if status == "approved" else "inferred"
    return f"""  - op: createItem
    itemId: architecture.{slug}
    kind: architecture
    namespace: backend
    owner: platform-team
  - op: upsertRevision
    itemId: architecture.{slug}
    revisionId: 01K1REV{index:019d}
    contentFile: ../knowledge/architecture/{slug}.md
    contentSha256: {body_pin(_body(slug))}
    metadata:
      title: {slug} {SENTINEL}
      contentType: text/markdown
      kind: architecture
      namespace: backend
      status: {status}
      owner: platform-team
      trustLevel: {trust}
{ceiling}      sourceAnchors:
        - provider: git
          sourceUri: git://demo/{slug}.md
"""


def _body(slug: str) -> str:
    return f"# {slug}\n\n{SENTINEL} body.\n"


def _relation(source: str, relation_type: str, target: str, note: str | None = None) -> str:
    noted = "" if note is None else f'    note: "{note}"\n'
    return (
        f"  - op: addRelation\n    sourceItemId: {source}\n"
        f"    relationType: {relation_type}\n    targetItemId: {target}\n{noted}"
    )


def _migration(migration_id: str, operations: str) -> str:
    return f"""apiVersion: theurian.dev/v1
id: {migration_id}
createdAt: 2026-08-02T12:00:00+09:00
author: engineer@example.com
operations:
{operations}"""


SHARED_SLUGS: Final = (
    "start",
    "peer",
    "beyond",
    "hub-under",
    "hub-over",
    "hub-edges",
    "hub-edges-over",
)
SHARED: Final = _migration(
    "01K1AAAAAA01234567890ABCDE",
    "".join(_item(slug, index) for index, slug in enumerate(SHARED_SLUGS))
    + _relation(START, "related_to", PEER, "a visible note"),
)
#: An approved item that never had a revision (`test_revisionless_endpoint.REVISIONLESS`).
REVISIONLESS_W: Final = f"""  - op: createItem
    itemId: {W}
    kind: architecture
    namespace: backend
    owner: platform-team
  - op: restoreItem
    itemId: {W}
"""
#: Why W is withheld: its status, a sensitivity above the default `internal` ceiling, or no
#: revision to read. Each is a different axis of the one gate.
W_ITEMS: Final = {
    "draft": _item("withheld", 99, "draft"),
    "confidential": _item("withheld", 99, sensitivity="confidential"),
    "revisionless": REVISIONLESS_W,
}


def _withheld(item: str) -> str:
    return _migration(
        "01K1ZAAAAA01234567890ABCDE",
        item
        + _relation(START, "depends_on", W, "names the withheld item")
        + _relation(W, "related_to", BEYOND)
        + _relation(HUB_UNDER, "related_to", W),
    )


#: Corpus A's alone: W, and every relation naming it.
WITHHELD: Final = _withheld(W_ITEMS["draft"])


def _code(path: str) -> TraceNode:
    return TraceNode(TraceNodeType.CODE, path)


def _knowledge(item_id: str) -> TraceNode:
    return TraceNode(TraceNodeType.KNOWLEDGE, item_id)


def _edge(
    number: int,
    source: TraceNode,
    target: TraceNode,
    *,
    evidence: tuple[SourceAnchor, ...] = (),
    confidence: float = 1.0,
) -> TraceabilityEdge:
    return TraceabilityEdge(
        EdgeId(f"01K1TRACE{number:017d}"),
        ProjectId(PROJECT),
        source,
        RelationType.RELATED_TO,
        target,
        evidence,
        confidence,
        NOW,
        "a" * 40,
    )


def _fan(first: int, count: int, source: TraceNode | None, target: str) -> list[TraceabilityEdge]:
    """``count`` edges into ``target``: from one ``source``, or from a code node each."""
    return [
        _edge(first + n, source or _code(f"src/{target}/{n:03d}.py"), _knowledge(target))
        for n in range(count)
    ]


EDGES: Final = (
    _edge(1, _code("src/start.py"), _knowledge(START), evidence=(ANCHOR,), confidence=CONFIDENCE),
    _edge(2, _code("src/start.py"), _knowledge(W)),
    _edge(3, _code("src/other.py"), _knowledge(W)),
    _edge(4, _knowledge(START), _knowledge(PEER)),
    _edge(5, _knowledge(START), _knowledge(W)),
    _edge(6, _code("src/a.py"), _code("src/b.py")),
    _edge(7, _code("src/chain.py"), _knowledge(BEYOND)),
    _edge(8, _knowledge(BEYOND), _code("src/mid.py")),
    _edge(9, _code("src/mid.py"), _knowledge(PEER)),
    _edge(10, _code("src/other.py"), _knowledge(PEER)),
    _edge(11, _knowledge(HUB_UNDER), _knowledge(W)),
    *_fan(100, 10, _knowledge(HUB_EDGES), W),
    *_fan(1_000, 99, None, HUB_UNDER),
    *_fan(2_000, 100, None, HUB_OVER),
    *_fan(3_000, 500, _code("src/parallel.py"), HUB_EDGES),
    *_fan(4_000, 501, _code("src/parallel.py"), HUB_EDGES_OVER),
)


def _run(*args: str) -> None:
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.stdout + (result.stderr or "")


def _database(registry: ProjectRegistry) -> Path:
    paths = ProjectPaths.of(Path(registry.load()[PROJECT]["rootPath"]))
    active = read_active_state(paths)
    assert active is not None, "the project built no canonical state"
    return paths.state / active.database_filename


@contextlib.contextmanager
def _cli(base: Path) -> Iterator[Path]:
    """Inside ``base``'s project root, with its own ``HOME`` and data directory."""
    root = base / PROJECT
    root.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(base / "home"))
        patch.setenv("THEURIAN_DATA_DIR", str(base / "datadir"))
        patch.chdir(root)
        yield root


def _project(base: Path, *, holds_w: bool, withheld: str = WITHHELD) -> ProjectRegistry:
    with _cli(base) as root:
        subprocess.run(["git", "init", "-q", "-b", "main"], check=True, capture_output=True)  # noqa: S607
        _run("init")
        for slug in (*SHARED_SLUGS, "withheld"):
            (root / f".theurian/knowledge/architecture/{slug}.md").write_text(_body(slug))
        migrations = root / ".theurian/migrations"
        (migrations / "01K1AAAAAA01234567890ABCDE-shared.yaml").write_text(SHARED)
        if holds_w:
            (migrations / "01K1ZAAAAA01234567890ABCDE-withheld.yaml").write_text(withheld)
        _run("project", "register")
        commit_migrations(root)
        _run("migrate", "apply")
    registry = ProjectRegistry.default(base / "datadir")
    with write_transaction(_database(registry), base / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for edge in EDGES:
            writer.add_traceability_edge(edge)
        writer.add_alias(KnowledgeAlias(ItemId(ALIAS), ItemId(START), ProjectId(PROJECT), NOW))
        writer.record_walk(*WALK)
    return registry


@pytest.fixture(scope="module")
def corpora(tmp_path_factory: pytest.TempPathFactory) -> tuple[ProjectRegistry, ProjectRegistry]:
    """(A, B): A holds W and the relations naming it, B never did."""
    base = tmp_path_factory.mktemp("trace")
    return _project(base / "a", holds_w=True), _project(base / "b", holds_w=False)


@pytest.fixture(scope="module", params=list(W_ITEMS))
def withheld_corpora(
    request: pytest.FixtureRequest,
    corpora: tuple[ProjectRegistry, ProjectRegistry],
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[ProjectRegistry, ProjectRegistry]:
    """(A, B) with W withheld for ``request.param``; B is the shared corpus that never held it."""
    if request.param == "draft":
        return corpora
    base = tmp_path_factory.mktemp(f"trace-{request.param}")
    return _project(base, holds_w=True, withheld=_withheld(W_ITEMS[request.param])), corpora[1]


@pytest.fixture
def a(corpora: tuple[ProjectRegistry, ProjectRegistry]) -> ProjectRegistry:
    return corpora[0]


async def _text(registry: ProjectRegistry, tool: str = "knowledge.trace", **arguments: Any) -> str:
    """What a client reads: the response's one text block, or the refusal's message."""
    try:
        result = await build_server(registry).call_tool(tool, {"projectId": PROJECT, **arguments})
    except SdkToolError as refused:
        return f"refused: {refused}"
    assert isinstance(result, CallToolResult)
    [block] = result.content
    assert isinstance(block, TextContent)
    return block.text


async def _trace(registry: ProjectRegistry, **arguments: Any) -> dict[str, Any]:
    result = await build_server(registry).call_tool(
        "knowledge.trace", {"projectId": PROJECT, **arguments}
    )
    return structured_payload(result)


def _ids(response: dict[str, Any]) -> list[str]:
    return [node["nodeId"] for node in response["nodes"]]


def _canonical(registry: ProjectRegistry) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    with contextlib.closing(sqlite3.connect(_database(registry))) as connection:
        withheld = connection.execute(
            "SELECT status, current_revision_id IS NOT NULL FROM knowledge_items WHERE item_id = ?",
            (W,),
        ).fetchall()
        naming = connection.execute(
            "SELECT source_item_id, target_item_id FROM knowledge_relations "
            "WHERE ? IN (source_item_id, target_item_id) ORDER BY 1, 2",
            (W,),
        ).fetchall()
    return withheld, naming


def test_the_corpora_differ_by_w_and_the_relations_naming_it(
    corpora: tuple[ProjectRegistry, ProjectRegistry],
) -> None:
    a, b = corpora

    assert _canonical(a) == (
        [("draft", 1)],
        [(HUB_UNDER, W), (START, W), (W, BEYOND)],
    ), "W is a draft with a revision, so the status gate alone withholds it"
    assert _canonical(b) == ([], [])


# -- AC1: the start ----------------------------------------------------------


@contextlib.contextmanager
def _damaged(*registries: ProjectRegistry) -> Iterator[None]:
    """Each pointer's migration count one high, so `_measure_integrity` reports, then restored."""
    states = []
    for registry in registries:
        paths = ProjectPaths.of(Path(registry.load()[PROJECT]["rootPath"]))
        active = read_active_state(paths)
        assert active is not None
        states.append((paths, active))
        write_active_state(paths, active.state_hash, active.migration_count + 1, SystemClock())
    try:
        yield
    finally:
        for paths, active in states:
            write_active_state(paths, active.state_hash, active.migration_count, SystemClock())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damaged", "message"),
    [
        (False, f"{W!r} is not present in project {PROJECT!r}."),
        (True, f"Project {PROJECT!r} could not be fully read: its derived state"),
    ],
    ids=["healthy", "damaged"],
)
async def test_a_start_at_w_is_refused_as_an_absent_id_is_and_as_get_refuses_it(
    corpora: tuple[ProjectRegistry, ProjectRegistry], damaged: bool, message: str
) -> None:
    """D7, D9 row 5, SEC-13: equal once the SDK's `Error executing tool {name}: ` is removed."""
    a, b = corpora

    with _damaged(a, b) if damaged else contextlib.nullcontext():
        answers = {
            (tool, corpus): (await _text(registry, tool, **{key: W})).removeprefix(
                f"refused: Error executing tool {tool}: "
            )
            for tool, key in (("knowledge.trace", "startId"), ("knowledge.get", "itemId"))
            for corpus, registry in (("A", a), ("B", b))
        }

    assert len(set(answers.values())) == 1, answers
    assert answers["knowledge.trace", "A"].startswith(message), answers


def _wire_refusal(call: Any, tool: str, arguments: dict[str, Any]) -> str:
    answer = call(tool, {"projectId": PROJECT, **arguments})["result"]
    assert answer["isError"] is True, answer
    return str(answer["content"][0]["text"])


@pytest.mark.parametrize(
    ("value", "trace_says", "get_says"),
    [
        ("", ("schema", "startId", "minLength"), None),
        ("not an id!", "absent", "unusable"),
        ("a\x1b[31mb", "absent", "unusable"),
        ("x" * 201, "absent", ("schema", "itemId", "maxLength")),
        ("x" * 1000, "absent", ("schema", "itemId", "maxLength")),
    ],
    ids=["empty", "space", "control", "201-chars", "1000-chars"],
)
def test_a_malformed_start_is_refused_on_the_wire_as_each_tool_judges_it(
    a: ProjectRegistry,
    tmp_path: Path,
    value: str,
    trace_says: str | tuple[str, str, str],
    get_says: str | tuple[str, str, str] | None,
) -> None:
    """D7, D9 row 5: through the SEC-12 middleware that `call_tool` skips, the answers differ.

    A start within the id's 1-200 characters but not an id is the absent-id refusal
    (`_Walk.item()` turns `InvalidIdentifierError` into `None`, trace.py) where get names
    the identifier unusable; past get's 200-character `maxLength` get is refused by the
    schema (`MISMATCH_REFUSAL`, validation.py) while trace, whose bound is 1000, answers
    absent; an empty start is refused by trace's schema (`minLength`).
    """
    expected = {
        "absent": f"{value!r} is not present in project {PROJECT!r}.",
        "unusable": "`itemId` is not a usable identifier",
    }

    with mcp_session(build_server(a), tmp_path / "data") as call:
        trace = _wire_refusal(call, "knowledge.trace", {"startId": value})
        get = _wire_refusal(call, "knowledge.get", {"itemId": value}) if get_says else None

    for tool, text, says in (
        ("knowledge.trace", trace, trace_says),
        ("knowledge.get", get, get_says),
    ):
        if text is None or says is None:
            continue
        if isinstance(says, tuple):
            assert text.startswith(
                f"'{tool}': the request does not match this tool's published input schema. "
                f"At {says[1]}:"
            ), text
            assert says[2] in text, text
        else:
            assert text.startswith(f"Error executing tool {tool}: "), text
            assert expected[says] in text, text


@pytest.mark.asyncio
async def test_an_alias_at_the_start_answers_as_absent_though_get_resolves_it(
    a: ProjectRegistry,
) -> None:
    """T-21: the start is decided on the row an id literally names, never on its alias target."""
    refused = await _text(a, startId=ALIAS)
    resolved = await _text(a, "knowledge.get", itemId=ALIAS)

    assert refused == (
        f"refused: Error executing tool knowledge.trace: {ALIAS!r} is not present in project "
        f"{PROJECT!r}."
    )
    assert json.loads(resolved)["itemId"] == START


# -- AC2 and decision 2: W in every position ----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"startId": BEYOND, "depth": 2},
        {"startId": "src/other.py", "startType": "code", "depth": 2},
        {"startId": BEYOND, "depth": 1},
        {"startId": "src/other.py", "startType": "code", "depth": 1},
    ],
    ids=[
        "intermediate-via-relation",
        "intermediate-via-edge",
        "endpoint-via-relation",
        "endpoint-via-edge",
    ],
)
async def test_a_withheld_w_anywhere_answers_as_an_absent_id_does(
    withheld_corpora: tuple[ProjectRegistry, ProjectRegistry], arguments: dict[str, Any]
) -> None:
    """D9 rows 1 and 5, recorded decision 2: one query, two corpora, every byte equal, for each
    reason W is withheld. A confidential W reaches the response only if the sensitivity
    ceiling is widened at either gate, which neither the draft nor the revisionless W shows
    (adversarial MEDIUM on #1140).

    From `BEYOND` the relation gate meets W first, and from `src/other.py` the
    edge gate does, so each gate is the one deciding in one pair of cases.
    """
    a, b = withheld_corpora

    in_a, in_b = await _text(a, **arguments), await _text(b, **arguments)

    assert in_a == in_b
    assert len(json.loads(in_a)["nodes"]) > 1, "positive control: the walk reached a visible hop"


# -- AC3 and AC6: one non-resolving, body-free read per endpoint per request --


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Counter[tuple[str, str]]:
    """The four item reads, counted by (method, id): the gate's and the three it must not make."""
    counted: Counter[tuple[str, str]] = Counter()
    for name in ("get_item_exact_metadata", "get_item_metadata", "get_item_exact", "get_item"):
        real = getattr(SqliteCanonicalStore, name)

        def counting(
            self: Any, context: Any, item_id: ItemId, *, _n: str = name, _r: Any = real
        ) -> Any:
            counted[_n, item_id.value] += 1
            return _r(self, context, item_id)

        monkeypatch.setattr(SqliteCanonicalStore, name, counting)
    return counted


MID: Final = {"startId": "src/mid.py", "startType": "code"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "judged"),
    [
        ({"startId": START}, {START, PEER, W, BEYOND}),
        ({**MID, "direction": "outgoing"}, {PEER, START, W}),
        ({**MID, "direction": "incoming"}, {BEYOND, W}),
        ({**MID, "direction": "both"}, {START, PEER, W, BEYOND}),
    ],
    ids=["knowledge-start", "code-start-outgoing", "code-start-incoming", "code-start-both"],
)
async def test_every_endpoint_is_read_once_through_the_literal_metadata_read(
    a: ProjectRegistry,
    reads: Counter[tuple[str, str]],
    start: dict[str, str],
    judged: set[str],
) -> None:
    """T-21, T-26, D7: never resolving, never joining the body, never twice in a request.

    From `START`, W is met by an edge and by a relation, and `START` and `PEER` by
    both kinds of hop several times over.
    """
    await _trace(a, depth=MAX_DEPTH, **start)

    assert reads == {("get_item_exact_metadata", item_id): 1 for item_id in judged}


DEPRECATE_PEER: Final = _migration(
    "01K1ZBBBBB01234567890ABCDE",
    f"  - op: deprecateItem\n    itemId: {PEER}\n    reason: withdrawn between two requests\n",
)


@pytest.mark.asyncio
async def test_an_item_withdrawn_between_two_requests_is_withheld_from_the_second(
    tmp_path: Path,
) -> None:
    """D9 row 8: a trace sees one state whole, so no endpoint verdict outlives its request."""
    registry = _project(tmp_path, holds_w=False)
    server = build_server(registry)
    arguments = {"projectId": PROJECT, "startId": START, "depth": 1}
    first = structured_payload(await server.call_tool("knowledge.trace", arguments))

    with _cli(tmp_path) as root:
        (root / ".theurian/migrations/01K1ZBBBBB01234567890ABCDE-deprecate.yaml").write_text(
            DEPRECATE_PEER
        )
        commit_migrations(root)
        _run("migrate", "apply")
    second = structured_payload(await server.call_tool("knowledge.trace", arguments))

    assert PEER in _ids(first), "positive control: PEER was served before its withdrawal"
    assert PEER not in _ids(second)


# -- Recorded decision 1: an edge's item endpoints are its knowledge nodes ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "nodes", "edges"),
    [
        (
            {"startId": "src/a.py", "startType": "code", "depth": MAX_DEPTH},
            ["src/a.py"],
            [],
        ),
        (
            {"startId": START, "depth": 1},
            [START, PEER, "src/start.py"],
            [(START, PEER), ("src/start.py", START)],
        ),
    ],
    ids=["no-knowledge-endpoint-surfaces-nothing", "two-knowledge-endpoints-judged-on-both"],
)
async def test_an_edge_is_judged_on_its_knowledge_endpoints(
    a: ProjectRegistry, start: dict[str, Any], nodes: list[str], edges: list[tuple[str, str]]
) -> None:
    """`src/a.py -> src/b.py` has none; `START -> W` is withheld on W beside `START -> PEER`."""
    response = await _trace(a, **start)

    assert _ids(response) == nodes
    assert [(e["source"]["nodeId"], e["target"]["nodeId"]) for e in response["edges"]] == edges


# -- AC4: project scope (#845 M-4) --------------------------------------------


def _withheld_start() -> NoReturn:
    raise AssertionError("the start was refused")


def _direct(store: SqliteCanonicalStore, project: str, start: TraceNode) -> dict[str, Any]:
    """`run_trace` wired through `_trace_gates`, over a store `knowledge.trace` cannot name."""
    context = RequestContext(project_id=ProjectId(project))
    verdicts, read_endpoint, relation_visible = _trace_gates(store, context, frozenset(Sensitivity))
    return run_trace(
        store,
        context,
        start=start,
        direction=TraceDirection.BOTH,
        edge_type=None,
        depth=MAX_DEPTH,
        verdicts=verdicts,
        read_endpoint=read_endpoint,
        relation_visible=relation_visible,
        refuse_start=_withheld_start,
    )


ELSEWHERE: Final = "architecture.elsewhere"


@pytest.fixture
def two_projects(tmp_path: Path) -> Path:
    """`alpha` holds an edge naming `ELSEWHERE`; only `beta` holds that item."""
    database = tmp_path / "state.sqlite"
    create_database(database, state_hash="a" * 64, engine_version=MIGRATION_ENGINE_VERSION)
    revision = KnowledgeRevision.create(
        revision_id=RevisionId("01K1REV00101234567890ABCDE"),
        item_id=ItemId(ELSEWHERE),
        project_id=ProjectId("beta"),
        migration_id=MigrationId("01K1AAAAAA01234567890ABCDE"),
        title="Elsewhere",
        body="Only beta holds this.",
        content_type=MARKDOWN,
        metadata=RevisionMetadata(
            kind=KnowledgeKind.ARCHITECTURE,
            namespace="backend",
            status=KnowledgeStatus.APPROVED,
            trust_level=TrustLevel.REVIEWED,
            sensitivity=Sensitivity.INTERNAL,
            owner="platform-team",
        ),
        validity=ValidityPeriod(valid_from=NOW),
        author="engineer@example.com",
        created_at=NOW,
        source_anchors=(ANCHOR,),
    )
    item = KnowledgeItem(
        item_id=ItemId(ELSEWHERE),
        project_id=ProjectId("beta"),
        namespace="backend",
        kind=KnowledgeKind.ARCHITECTURE,
        status=KnowledgeStatus.DRAFT,
        current_revision_id=None,
        owner="platform-team",
        trust_level=TrustLevel.UNVERIFIED,
        sensitivity=Sensitivity.INTERNAL,
        validity=ValidityPeriod(valid_from=NOW),
    ).with_revision(revision)
    with write_transaction(database, tmp_path / "write.lock") as connection:
        writer = SqliteWriter(connection)
        for project in ("alpha", "beta"):
            writer.register_project(
                Project(
                    project_id=ProjectId(project),
                    root_path=f"/nonexistent/{project}",
                    repository_url=None,
                    default_branch="main",
                    knowledge_directory=PurePosixPath(".theurian"),
                    registered_at=NOW,
                )
            )
        writer.append_revision(revision)
        writer.put_item(item)
        for number, project, path in ((1, "alpha", "src/x.py"), (2, "beta", "src/y.py")):
            edge = _edge(number, _code(path), _knowledge(ELSEWHERE))
            writer.add_traceability_edge(dataclasses.replace(edge, project_id=ProjectId(project)))
    return database


def test_a_trace_from_either_project_surfaces_nothing_of_the_other(two_projects: Path) -> None:
    with SqliteCanonicalStore(two_projects) as store:
        from_alpha = _direct(store, "alpha", _code("src/x.py"))
        from_beta = _direct(store, "beta", _knowledge(ELSEWHERE))

    assert (_ids(from_alpha), from_alpha["edges"]) == (["src/x.py"], [])
    assert _ids(from_beta) == [ELSEWHERE, "src/y.py"], "positive control: beta reaches its own"


# -- AC5: the #856 fence --------------------------------------------------------


def _subtree_keys(node: object) -> set[str]:
    if isinstance(node, dict):
        return set(node) | {key for value in node.values() for key in _subtree_keys(value)}
    if isinstance(node, list):
        return {key for value in node for key in _subtree_keys(value)}
    return set()


def test_the_served_schema_publishes_no_vocabulary(tmp_path: Path) -> None:
    """D8, #856: an `enum` would put every future member on the wire contract."""
    registry = ProjectRegistry(path=tmp_path / "projects.json")

    with open_client(build_server(registry), tmp_path / "data") as (client, session):
        listed = payload(
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                headers=headers(session),
            )
        )

    [schema] = [
        t["inputSchema"] for t in listed["result"]["tools"] if t["name"] == "knowledge.trace"
    ]
    governed = {
        field: schema["properties"][field] for field in ("startType", "direction", "edgeType")
    }
    assert all("enum" not in _subtree_keys(node) for node in governed.values()), governed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "vocabulary"),
    [("startType", TraceNodeType), ("direction", TraceDirection), ("edgeType", RelationType)],
)
async def test_a_value_outside_a_vocabulary_is_refused_naming_the_vocabulary(
    a: ProjectRegistry, field: str, vocabulary: type[Any]
) -> None:
    refused = await _text(a, startId=START, **{field: "zz-not-a-member"})

    assert refused == (
        f"refused: Error executing tool knowledge.trace: `{field}` must be one of: "
        f"{', '.join(member.value for member in vocabulary)}."
    )


# -- AC6: bounds ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "limit"),
    [
        ("startId", MAX_START_ID_CHARS),
        ("startType", MAX_VOCABULARY_CHARS),
        ("direction", MAX_VOCABULARY_CHARS),
        ("edgeType", MAX_VOCABULARY_CHARS),
    ],
)
async def test_a_value_past_its_bound_is_refused_by_its_length_below_the_schema(
    a: ProjectRegistry, field: str, limit: int
) -> None:
    """The enforcing code `test_input_schema_bounds.BOUNDS` names for each trace bound, driven
    past the middleware's `maxLength`: the length is given and the value never quoted."""
    refused = await _text(a, **{"startId": START, field: "z" * (limit + 1)})

    assert refused == (
        f"refused: Error executing tool knowledge.trace: `{field}` is {limit + 1} characters "
        f"long, and a trace accepts at most {limit}. Nothing was traced. Send a shorter "
        f"`{field}`."
    )


def test_a_depth_beyond_four_is_refused_by_the_published_schema(tmp_path: Path) -> None:
    """SEC-12, D7: refused at the middleware, before the handler's own check could answer."""
    registry = ProjectRegistry(path=tmp_path / "projects.json")

    with mcp_session(build_server(registry), tmp_path / "data") as call:
        answer = call("knowledge.trace", {"projectId": PROJECT, "startId": START, "depth": 5})

    assert answer["result"]["isError"] is True, answer
    text = answer["result"]["content"][0]["text"]
    assert "published input schema" in text, text
    assert "depth" in text, text
    assert "maximum" in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [0, -1, 5, 1000])
async def test_a_depth_outside_one_to_four_is_refused_by_the_trace_below_the_middleware(
    a: ProjectRegistry, depth: int
) -> None:
    """Adversarial MEDIUM on #1140: `call_tool` skips the schema middleware, so this reaches
    `run_trace`'s own check, the one a caller bypassing the published schema meets."""
    refused = await _text(a, startId=START, depth=depth)

    assert refused == (
        f"refused: Error executing tool knowledge.trace: `depth` must be between 1 and {MAX_DEPTH}."
    )


@pytest.mark.asyncio
async def test_the_default_depth_is_two(a: ProjectRegistry) -> None:
    chain = {"startId": "src/chain.py", "startType": "code"}

    default = await _trace(a, **chain)

    assert default == await _trace(a, **chain, depth=2)
    assert _ids(default) == ["src/chain.py", BEYOND, "src/mid.py"]
    assert PEER in _ids(await _trace(a, **chain, depth=3)), "control: a third hop exists"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hub", "nodes", "walked", "truncated"),
    [
        (HUB_UNDER, 100, 99, False),
        (HUB_OVER, 100, 99, True),
        (HUB_EDGES, 2, 500, False),
        (HUB_EDGES_OVER, 2, 500, True),
    ],
    ids=["nodes-at-the-limit", "nodes-over-it", "edges-at-the-limit", "edges-over-them"],
)
async def test_the_limits_count_only_what_passed_the_gate(
    a: ProjectRegistry,
    hub: str,
    nodes: int,
    walked: int,
    truncated: bool,
) -> None:
    """D7: 100 nodes, 500 edges; W's withheld hops at the two at-limit hubs take no slot."""
    response = await _trace(a, startId=hub, depth=1)

    assert (len(response["nodes"]), response["recordedEdgesWalked"]) == (nodes, walked)
    assert response["truncated"] is truncated
    assert W not in _ids(response)


@pytest.mark.asyncio
async def test_a_cycle_is_walked_once(a: ProjectRegistry) -> None:
    """START and PEER reach each other by an edge and by a relation, in both directions."""
    response = await _trace(a, startId=START, depth=MAX_DEPTH)

    assert _ids(response) == [
        START,
        PEER,
        "src/start.py",
        "src/mid.py",
        "src/other.py",
        BEYOND,
        "src/chain.py",
    ]
    assert [edge["edgeId"] for edge in response["edges"]] == [
        f"01K1TRACE{number:017d}" for number in (4, 1, 9, 10, 8, 7)
    ]
    assert [(r["nodeId"], r["targetItemId"]) for r in response["relations"]] == [(START, PEER)]


# -- AC7 and AC8: the fields ---------------------------------------------------


def _schema(name: str) -> dict[str, Any]:
    path = Path(__file__).resolve().parents[4] / f"schemas/mcp/{name}.schema.json"
    schema: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return schema


RESPONSE_SCHEMA: Final = _schema("knowledge-trace-response")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [{"startId": START, "depth": MAX_DEPTH}, {"startId": "src/start.py", "startType": "code"}],
    ids=["knowledge-start", "code-start"],
)
async def test_the_response_holds_its_schema_the_walk_record_and_no_item_content(
    a: ProjectRegistry, arguments: dict[str, Any]
) -> None:
    """D7, Phase C *Risks*, AC8, SEC-15: `recordedEdges*` from the stored walk, no title or body.

    `walk_depth_bounded = 1` is stored, so `recordedEdgesDepthBounded` is true.
    """
    text = await _text(a, **arguments)

    response = json.loads(text)
    Draft202012Validator(RESPONSE_SCHEMA).validate(response)
    assert {key: value for key, value in response.items() if key.startswith("recorded")} == {
        "recordedEdgesCommit": WALK[0],
        "recordedEdgesWalked": len(response["edges"]),
        "recordedEdgesHistoryShallow": True,
        "recordedEdgesDepthBounded": True,
        "recordedEdgesBudgetBounded": False,
        "recordedEdgesCapped": False,
        "recordedEdgesCoverage": "not-claimed",
    }
    assert response["edges"], "positive control: edges were walked"
    assert SENTINEL not in text


@pytest.mark.asyncio
async def test_a_stored_edges_evidence_and_confidence_pass_through_unchanged(
    a: ProjectRegistry,
) -> None:
    """FR-T2: evidence and confidence are read back as stored, not re-derived."""
    response = await _trace(a, startId=START, depth=1)

    [edge] = [e for e in response["edges"] if e["edgeId"] == EDGES[0].edge_id.value]
    assert edge["confidence"] == CONFIDENCE
    assert edge["evidence"] == [
        {
            "provider": ANCHOR.provider,
            "sourceUri": ANCHOR.source_uri,
            "repository": ANCHOR.repository,
            "commitSha": ANCHOR.commit_sha,
            "blobSha": ANCHOR.blob_sha,
            "filePath": ANCHOR.file_path,
            "lineStart": ANCHOR.line_start,
            "lineEnd": ANCHOR.line_end,
            "externalId": ANCHOR.external_id,
        }
    ]


@pytest.mark.asyncio
async def test_a_relation_hop_publishes_nothing_get_withholds(a: ProjectRegistry) -> None:
    """D7, D9 row 7: each relation row is one `knowledge.get` publishes for its own node."""
    relations = (await _trace(a, startId=BEYOND, depth=MAX_DEPTH))["relations"]

    assert relations, "positive control: a relation hop was taken"
    for relation in relations:
        published = json.loads(await _text(a, "knowledge.get", itemId=relation["nodeId"]))
        assert {key: relation[key] for key in relation if key != "nodeId"} in published["relations"]


# -- AC9: the capabilities claim -------------------------------------------------

CAPABILITY: Final = (
    "Whether `knowledge.trace` serves a bounded traversal of the recorded traceability edges "
    "and knowledge relations around one node. It does not claim FR-T3's questions — which "
    "code implements a spec, which tests verify one — and no edge a build never recorded is "
    "implied: every `knowledge.trace` response says so itself in `recordedEdgesCoverage`."
)


@pytest.mark.asyncio
async def test_traceability_is_published_true_with_a_sentence_claiming_only_the_trace(
    a: ProjectRegistry,
) -> None:
    """F11: the sentence `true` replaced read "answers FR-T3's questions", which no tool does."""
    schema = _schema("system-capabilities-response")["properties"]["capabilities"]

    served = structured_payload(await build_server(a).call_tool("system.capabilities", {}))

    assert served["capabilities"]["traceability"] is True
    assert schema["properties"]["traceability"]["description"] == CAPABILITY
