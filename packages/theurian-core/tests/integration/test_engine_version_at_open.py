"""A state database another engine built is refused at open (ADR-0007, ADR-0041 Compliance 11).

``schema_metadata.engine_version`` was written at creation and never read, so a
build served from a state whose migration semantics it does not implement.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from pathlib import Path
from typing import Any, Final

import pytest
from label_inheritance_support import (
    BODY,
    EVIDENCE,
    ITEM_ID,
    ROOT_MIGRATION_ID,
    ROOT_REVISION_ID,
    LabelledProject,
    cli,
    cli_ok,
    labelled_project,
)

from theurian.application.project_service import ProjectPaths, read_active_state
from theurian.daemon.runner import build_server
from theurian.domain.migration import MIGRATION_ENGINE_VERSION
from theurian.domain.state import state_inputs_from
from theurian.infrastructure.sqlite.connection import (
    EngineVersionMismatchError,
    SchemaVersionMismatchError,
    create_database,
    open_read_connection,
    write_transaction,
)

from mcp_wire_session import mcp_session  # isort: skip

pytestmark = pytest.mark.integration

OTHER_ENGINES: Final = (MIGRATION_ENGINE_VERSION - 1, MIGRATION_ENGINE_VERSION + 1)
ABSENT: Final = "architecture.nothing-here"
PROPOSE: Final = {
    "itemId": ITEM_ID,
    "title": "Authentication policy",
    "kind": "architecture",
    "owner": "platform-team",
    "author": "platform-team@example.com",
    "description": "Tighten the token lifetime.",
    "body": "# Authentication policy\n\nTokens live one hour.\n",
    "contentType": "text/markdown",
    "evidence": EVIDENCE,
    "sourceAnchors": [{"provider": "git", "sourceUri": "git://demo/auth-policy.md"}],
    "expectedRevision": ROOT_REVISION_ID,
}
#: (tool, arguments, needs an index): search is asked on both retrieval paths.
TOOLS: Final[tuple[tuple[str, dict[str, Any], bool], ...]] = (
    ("knowledge.search", {"query": "signed token"}, True),
    ("knowledge.search", {"query": "zzzzqqqq"}, True),
    ("knowledge.search", {"query": "signed token"}, False),
    ("knowledge.get", {"itemId": ITEM_ID}, False),
    ("knowledge.trace", {"startId": ITEM_ID}, False),
    ("knowledge.status", {}, False),
    ("knowledge.proposeChange", PROPOSE, False),
)


def _database(project: LabelledProject) -> Path:
    paths = ProjectPaths.of(project.root)
    active = read_active_state(paths)
    assert active is not None
    return paths.state / active.database_filename


def _set_engine(project: LabelledProject, engine: int) -> None:
    connection = sqlite3.connect(_database(project))
    with connection:
        connection.execute("UPDATE schema_metadata SET engine_version = ?", (engine,))
    connection.close()


def _built_by(
    engine: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **labels: Any
) -> LabelledProject:
    """A project whose state another engine built: named by that engine's hash.

    Only the hash is patched, then the stored version is set to match: patching
    the constant would make this build's own openers refuse the database that
    apply has just created.
    """
    with monkeypatch.context() as patch:
        patch.setattr(
            "theurian.application.project_service.state_inputs_from",
            lambda *a, **k: dataclasses.replace(state_inputs_from(*a, **k), engine_version=engine),
        )
        project = labelled_project(tmp_path, monkeypatch, **labels)
    _set_engine(project, engine)
    return project


def _get(project: LabelledProject, tmp_path: Path, item_id: str = ITEM_ID) -> dict[str, Any]:
    return _call(project, tmp_path, "knowledge.get", {"itemId": item_id})


def _call(
    project: LabelledProject, tmp_path: Path, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    with mcp_session(build_server(project.registry), tmp_path / "wire") as call:
        result: dict[str, Any] = call(tool, {"projectId": "demo", **arguments})["result"]
    return result


def _names_the_newer_cure(text: str) -> bool:
    lowered = text.lower()
    return "restart" in lowered and "upgrade" in lowered and "migrate apply" not in lowered


def _is_engine_refusal(result: dict[str, Any]) -> bool:
    text = result["content"][0]["text"]
    leaked = ("Authentication policy", "carries a signed token")
    return (
        result["isError"] is True
        and "engine version" in text
        and not any(c in text for c in leaked)
    )


@pytest.mark.parametrize("opener", ["read", "write"])
@pytest.mark.parametrize("written", [*OTHER_ENGINES, MIGRATION_ENGINE_VERSION])
def test_a_database_another_engine_wrote_is_refused_at_open_by_both_openers(
    tmp_path: Path, opener: str, written: int
) -> None:
    database = tmp_path / "state.sqlite3"
    create_database(database, "0" * 64, written)

    def open_it() -> None:
        if opener == "read":
            open_read_connection(database).close()
        else:
            with write_transaction(database, tmp_path / "lock"):
                pass

    if written == MIGRATION_ENGINE_VERSION:
        open_it()
        return
    with pytest.raises(SchemaVersionMismatchError) as raised:
        open_it()
    assert isinstance(raised.value, EngineVersionMismatchError)
    assert f"engine version {written}" in str(raised.value)
    assert str(MIGRATION_ENGINE_VERSION) in str(raised.value)
    if written > MIGRATION_ENGINE_VERSION:
        assert _names_the_newer_cure(str(raised.value)), str(raised.value)
    else:
        assert str(raised.value) == (
            f"{database.name} was written at engine version {written}, but this build uses "
            f"{MIGRATION_ENGINE_VERSION}. State databases are derived; rebuild with "
            "`theurian migrate apply` rather than migrating this file."
        )


@pytest.mark.parametrize(("tool", "arguments", "index"), TOOLS)
def test_no_tool_serves_from_a_state_another_engine_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    index: bool,
) -> None:
    """The stored engine is edited in place, both ways: an index build cannot run over
    a state this build refuses. The hash-correct pairing is `_built_by`'s."""
    project = labelled_project(tmp_path, monkeypatch)
    if index:
        cli_ok("index", "build")
    healthy = _call(project, tmp_path, tool, arguments)
    assert healthy["isError"] is not True, healthy

    answers = {}
    for engine in OTHER_ENGINES:
        _set_engine(project, engine)
        answers[engine] = _call(project, tmp_path, tool, arguments)

    assert {e: _is_engine_refusal(a) for e, a in answers.items()} == dict.fromkeys(
        OTHER_ENGINES, True
    ), answers
    newer = answers[MIGRATION_ENGINE_VERSION + 1]["content"][0]["text"]
    assert _names_the_newer_cure(newer), newer


def test_a_withheld_id_and_an_absent_id_are_refused_identically_on_a_mismatched_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _built_by(MIGRATION_ENGINE_VERSION + 1, tmp_path, monkeypatch, status="draft")

    withheld = _get(project, tmp_path)
    absent = _get(project, tmp_path, ABSENT)

    assert _is_engine_refusal(withheld), withheld
    assert withheld == absent


def test_a_tool_refusing_a_newer_engines_state_names_restart_and_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1330: after an upgrade, an older daemon's refusal must not name `migrate apply`."""
    project = _built_by(MIGRATION_ENGINE_VERSION + 1, tmp_path, monkeypatch)

    refusal = _get(project, tmp_path)

    assert _is_engine_refusal(refusal), refusal
    assert _names_the_newer_cure(refusal["content"][0]["text"]), refusal


def test_apply_replaces_a_state_another_engine_built_and_the_item_is_served_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`migrate apply` replaces another engine's state, and the item is served again."""
    project = _built_by(MIGRATION_ENGINE_VERSION + 1, tmp_path, monkeypatch)
    assert _is_engine_refusal(_get(project, tmp_path))
    old = _database(project)

    cli_ok("migrate", "apply")

    assert _database(project) != old
    after = _get(project, tmp_path)
    assert after["isError"] is not True, after
    assert BODY.splitlines()[-1] in json.dumps(after)


def test_get_search_status_and_propose_change_refuse_an_older_engines_state_until_apply_rebuilds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the bump owes a state the previous engine built, hash included (ADR-0041 decision 4)."""
    older = MIGRATION_ENGINE_VERSION - 1
    project = _built_by(older, tmp_path, monkeypatch)
    old = _database(project)
    literal = (
        f"{old.name} was written at engine version {older}, but this build uses "
        f"{MIGRATION_ENGINE_VERSION}. State databases are derived; rebuild with "
        "`theurian migrate apply` rather than migrating this file."
    )
    tools: tuple[tuple[str, dict[str, Any]], ...] = (
        ("knowledge.get", {"itemId": ITEM_ID}),
        ("knowledge.search", {"query": "signed token"}),
        ("knowledge.status", {}),
        ("knowledge.proposeChange", PROPOSE),
    )

    for tool, arguments in tools:
        refusal = _call(project, tmp_path, tool, arguments)
        assert _is_engine_refusal(refusal), (tool, refusal)
        assert literal in refusal["content"][0]["text"], (tool, refusal)

    applied = cli_ok("migrate", "apply")

    assert applied["databaseCreated"] is True, applied
    after = _get(project, tmp_path)
    assert after["isError"] is not True, after
    assert BODY.splitlines()[-1] in json.dumps(after)


def test_apply_still_refuses_an_edited_applied_migration_across_an_engine_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FR-K5: another engine's history is still evidence, so a bump does not let an edit through."""
    project = _built_by(MIGRATION_ENGINE_VERSION + 1, tmp_path, monkeypatch)
    old = _database(project)
    migration = project.root / f".theurian/migrations/{ROOT_MIGRATION_ID}-auth.yaml"
    migration.write_text(migration.read_text().replace("platform-team", "other-team", 1))

    code, payload = cli("migrate", "apply")

    assert code != 0 and "checksum" in payload["error"], payload
    assert list(old.parent.glob("theurian-state-*.sqlite")) == [old]
