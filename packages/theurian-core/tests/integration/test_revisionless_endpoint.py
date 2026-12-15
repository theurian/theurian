"""A relation to an item with no current revision is withheld like one to an absent id (#1034).

``createItem`` then ``restoreItem`` leaves an item approved with a NULL
``current_revision_id``, a state ``schema.py`` records as legal. Before 18a132b9,
``knowledge.get`` refused that id in the words that refuse an absent one while
publishing a relation to it from a visible item: one gate, two answers about one id.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, override

import pytest
from git_harness import commit_migrations
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from mcp.types import CallToolResult, TextContent
from migration_fixtures import body_pin
from tool_result import structured_payload
from typer.testing import CliRunner

from theurian.application.project_service import ProjectPaths, ProjectRegistry, read_active_state
from theurian.cli.main import app
from theurian.daemon.runner import build_server
from theurian.domain.context import RequestContext
from theurian.domain.enums import RelationType, Sensitivity, TraceNodeType
from theurian.domain.identifiers import EdgeId, ItemId, ProjectId
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.infrastructure.sqlite.connection import write_transaction
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter
from theurian.mcp import tools
from theurian.mcp.tools import _gated_endpoint

pytestmark = pytest.mark.integration

PROJECT: Final = "demo"
CONTEXT: Final = RequestContext(project_id=ProjectId(PROJECT))
SOURCE: Final = "architecture.auth-policy"
PEER: Final = "architecture.token-rotation"
GHOST: Final = "architecture.ghost"
NOTE: Final = "points at a revisionless item"
NOW: Final = datetime(2026, 9, 1, tzinfo=UTC)

runner = CliRunner()


def _item(slug: str, revision_id: str) -> str:
    return f"""  - op: createItem
    itemId: architecture.{slug}
    kind: architecture
    namespace: backend
    owner: platform-team
  - op: upsertRevision
    itemId: architecture.{slug}
    revisionId: {revision_id}
    contentFile: ../knowledge/architecture/{slug}.md
    contentSha256: {body_pin(_body(slug))}
    metadata:
      title: {slug}
      contentType: text/markdown
      kind: architecture
      namespace: backend
      status: approved
      owner: platform-team
      trustLevel: reviewed
      sourceAnchors:
        - provider: git
          sourceUri: git://demo/{slug}.md
"""


def _body(slug: str) -> str:
    return f"# {slug}\n\nA visible item.\n"


def _migration(migration_id: str, operations: str) -> str:
    return f"""apiVersion: theurian.dev/v1
id: {migration_id}
createdAt: 2026-08-02T12:00:00+09:00
author: engineer@example.com
operations:
{operations}"""


SHARED: Final = _migration(
    "01K1AAAAAA01234567890ABCDE",
    _item("auth-policy", "01K1AAAREV01234567890ABCDE")
    + _item("token-rotation", "01K1BBBREV01234567890ABCDE")
    + f"""  - op: addRelation
    sourceItemId: {SOURCE}
    relationType: related_to
    targetItemId: {PEER}
""",
)

#: The orchestrator's reproduction: an approved item that never had a revision.
REVISIONLESS: Final = f"""  - op: createItem
    itemId: {GHOST}
    kind: architecture
    namespace: backend
    owner: platform-team
  - op: restoreItem
    itemId: {GHOST}
"""

RELATION: Final = f"""  - op: addRelation
    sourceItemId: {SOURCE}
    relationType: related_to
    targetItemId: {GHOST}
    note: "{NOTE}"
"""


def _run(*args: str) -> None:
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.stdout + (result.stderr or "")


def _project(base: Path, ghost_operations: str) -> ProjectRegistry:
    root = base / PROJECT
    root.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(base / "home"))
        patch.setenv("THEURIAN_DATA_DIR", str(base / "datadir"))
        patch.chdir(root)
        subprocess.run(["git", "init", "-q", "-b", "main"], check=True, capture_output=True)  # noqa: S607
        _run("init")
        knowledge = root / ".theurian/knowledge/architecture"
        for slug in ("auth-policy", "token-rotation"):
            (knowledge / f"{slug}.md").write_text(_body(slug), encoding="utf-8")
        migrations = root / ".theurian/migrations"
        (migrations / "01K1AAAAAA01234567890ABCDE-shared.yaml").write_text(SHARED)
        (migrations / "01K1ZAAAAA01234567890ABCDE-ghost.yaml").write_text(
            _migration("01K1ZAAAAA01234567890ABCDE", ghost_operations)
        )
        _run("project", "register")
        commit_migrations(root)
        _run("migrate", "apply")
    return ProjectRegistry.default(base / "datadir")


@pytest.fixture(scope="module")
def corpora(tmp_path_factory: pytest.TempPathFactory) -> tuple[ProjectRegistry, ProjectRegistry]:
    """One project whose relation names a revisionless item, one where it names an absent id."""
    base = tmp_path_factory.mktemp("revisionless")
    return (
        _project(base / "revisionless", REVISIONLESS + RELATION),
        _project(base / "absent", RELATION),
    )


def _database(registry: ProjectRegistry) -> Path:
    paths = ProjectPaths.of(Path(registry.load()[PROJECT]["rootPath"]))
    active = read_active_state(paths)
    assert active is not None, "the project built no canonical state"
    return paths.state / active.database_filename


def _canonical(registry: ProjectRegistry) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    with contextlib.closing(sqlite3.connect(_database(registry))) as connection:
        edges = connection.execute(
            "SELECT source_item_id, relation_type, target_item_id, note "
            "FROM knowledge_relations ORDER BY source_item_id, relation_type, target_item_id"
        ).fetchall()
        ghost = connection.execute(
            "SELECT status, current_revision_id FROM knowledge_items WHERE item_id = ?", (GHOST,)
        ).fetchall()
    return edges, ghost


class _Frozen(datetime):
    @override
    @classmethod
    def now(cls, tz: Any = None) -> _Frozen:
        return cls.fromtimestamp(NOW.timestamp(), tz)


async def _get(registry: ProjectRegistry) -> tuple[dict[str, Any], str]:
    result = await build_server(registry).call_tool(
        "knowledge.get", {"projectId": PROJECT, "itemId": SOURCE}
    )
    payload = structured_payload(result)
    assert isinstance(result, CallToolResult)
    [block] = result.content
    assert isinstance(block, TextContent)
    return payload, block.text


def test_the_two_corpora_differ_only_in_the_revisionless_row(
    corpora: tuple[ProjectRegistry, ProjectRegistry],
) -> None:
    """Both corpora store the edge to the ghost id; only one stores the ghost's row."""
    revisionless, absent = corpora
    edges = [(SOURCE, "related_to", GHOST, NOTE), (SOURCE, "related_to", PEER, None)]

    assert _canonical(revisionless) == (edges, [("approved", None)])
    assert _canonical(absent) == (edges, [])


@pytest.mark.asyncio
async def test_get_publishes_no_relation_to_a_revisionless_item(
    corpora: tuple[ProjectRegistry, ProjectRegistry], monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-13: an id `knowledge.get` refuses as absent is not named by its relations either.

    One request against two corpora, compared as the bytes a client reads. The
    clock is frozen because `freshness.ageDays` is priced on it.
    """
    revisionless, absent = corpora
    monkeypatch.setattr(tools, "datetime", _Frozen)

    probe, probe_text = await _get(revisionless)
    _, control_text = await _get(absent)

    assert [relation["targetItemId"] for relation in probe["relations"]] == [PEER]
    assert probe_text == control_text


@pytest.mark.parametrize("include_unapproved", [True, False])
def test_the_endpoint_gate_withholds_a_row_with_no_current_revision(
    corpora: tuple[ProjectRegistry, ProjectRegistry], include_unapproved: bool
) -> None:
    """`knowledge.get` refuses a revisionless id; the endpoint gate must too, under either flag."""
    revisionless, _ = corpora

    with SqliteCanonicalStore(_database(revisionless)) as store:
        gated = {
            item_id: _gated_endpoint(
                store,
                CONTEXT,
                ItemId(item_id),
                include_unapproved=include_unapproved,
                visible_sensitivities=frozenset(Sensitivity),
            )
            for item_id in (GHOST, PEER)
        }

    assert gated[GHOST] is None
    assert gated[PEER] is not None, "positive control: an approved, revisioned endpoint clears"


@pytest.fixture(scope="module")
def traced(
    corpora: tuple[ProjectRegistry, ProjectRegistry], tmp_path_factory: pytest.TempPathFactory
) -> tuple[ProjectRegistry, ProjectRegistry]:
    """`corpora`, each given the same recorded edges and walk record, as one Git history gives.

    Written directly, `CODE -> KNOWLEDGE` as decision 1's only edge source writes
    them: one edge reaches SOURCE, the other GHOST.
    """
    lock = tmp_path_factory.mktemp("traced") / "write.lock"
    for registry in corpora:
        with write_transaction(_database(registry), lock) as connection:
            writer = SqliteWriter(connection)
            for number, item_id in enumerate((SOURCE, GHOST)):
                writer.add_traceability_edge(
                    TraceabilityEdge(
                        EdgeId(f"01K1TRACE{number:017d}"),
                        ProjectId(PROJECT),
                        TraceNode(TraceNodeType.CODE, "src/auth.py"),
                        RelationType.RELATED_TO,
                        TraceNode(TraceNodeType.KNOWLEDGE, item_id),
                        (),
                        1.0,
                        NOW,
                        "a" * 40,
                    )
                )
            writer.record_walk("c" * 40, None, False, False, None)
    return corpora


async def _trace(registry: ProjectRegistry, start_id: str) -> str:
    try:
        result = await build_server(registry).call_tool(
            "knowledge.trace", {"projectId": PROJECT, "startId": start_id}
        )
    except SdkToolError as refused:
        return f"refused: {refused}"
    assert isinstance(result, CallToolResult)
    [block] = result.content
    assert isinstance(block, TextContent)
    return block.text


@pytest.mark.asyncio
async def test_a_trace_reaches_a_revisionless_item_by_neither_hop(
    traced: tuple[ProjectRegistry, ProjectRegistry],
) -> None:
    """The trace face: a relation and a recorded edge on SOURCE's walk both name GHOST."""
    revisionless, absent = traced

    probe = await _trace(revisionless, SOURCE)

    assert [node["nodeId"] for node in json.loads(probe)["nodes"]] == [SOURCE, "src/auth.py", PEER]
    assert probe == await _trace(absent, SOURCE)


@pytest.mark.asyncio
async def test_a_trace_started_at_a_revisionless_item_is_refused_as_an_absent_one(
    traced: tuple[ProjectRegistry, ProjectRegistry],
) -> None:
    revisionless, absent = traced

    refused = await _trace(revisionless, GHOST)

    assert refused == await _trace(absent, GHOST)
    assert refused.endswith(f"{GHOST!r} is not present in project {PROJECT!r}.")
