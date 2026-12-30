"""No migration moves an item out of ``rejected`` (ADR-0041 decisions 1, 3 and 4).

``rejected`` is where a secret that caused the rejection still lives, and
``restoreItem``, ``deprecateItem`` and ``upsertRevision`` could each move an item
out of it (#272).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final

import pytest
from label_inheritance_support import (
    BODY,
    ITEM_ID,
    ROOT_REVISION_ID,
    SORTS_BEFORE_A_DRAFT,
    LabelledProject,
    cli,
    cli_ok,
    deprecation,
    item_row,
    labelled_project,
)
from migration_fixtures import body_pin

pytestmark = pytest.mark.integration

_REMEDY: Final = (
    "No later migration cures this: change the refused migration, or, once it has landed, "
    "amend or rewrite the migration history."
)

_IN_PLACE_BODY: Final = "in-place.md"


def _migration(operation: str) -> str:
    return (
        f"apiVersion: theurian.dev/v1\nid: {SORTS_BEFORE_A_DRAFT}\n"
        "createdAt: 2026-09-30T10:00:00+09:00\nauthor: engineer@example.com\n"
        "operations:\n" + operation
    )


#: ADR-0024 decision 5: the current revision re-declared with another status.
_IN_PLACE_APPROVAL: Final = f"""  - op: upsertRevision
    itemId: {ITEM_ID}
    revisionId: {ROOT_REVISION_ID}
    contentFile: ../knowledge/architecture/{_IN_PLACE_BODY}
    contentSha256: {body_pin(BODY)}
    metadata:
      title: Authentication policy
      contentType: text/markdown
      kind: architecture
      namespace: backend
      status: approved
      owner: platform-team
      trustLevel: reviewed
      sensitivity: internal
      sourceAnchors:
        - provider: git
          sourceUri: git://demo/auth-policy.md
"""

#: (operation, the status it would write, the migration that carries it)
_WRITERS: Final = [
    (
        "restoreItem",
        "approved",
        _migration(f"  - op: restoreItem\n    itemId: {ITEM_ID}\n"),
    ),
    ("deprecateItem", "deprecated", deprecation(SORTS_BEFORE_A_DRAFT, ITEM_ID)),
    ("upsertRevision", "approved", _migration(_IN_PLACE_APPROVAL)),
]


def _served(root: Path) -> tuple[bytes, bytes]:
    """``active.json`` and the database it names."""
    state = root / ".theurian/state"
    pointer = (state / "active.json").read_bytes()
    return pointer, (state / json.loads(pointer)["databaseFilename"]).read_bytes()


def _rejected_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migration: str
) -> LabelledProject:
    """An applied project whose item is ``rejected``, plus one unapplied migration."""
    project = labelled_project(tmp_path, monkeypatch, sensitivity="internal", status="rejected")
    assert item_row(project.root, ITEM_ID)["status"] == "rejected"
    (project.root / f".theurian/knowledge/architecture/{_IN_PLACE_BODY}").write_text(BODY)
    (project.root / f".theurian/migrations/{SORTS_BEFORE_A_DRAFT}-hand.yaml").write_text(migration)
    return project


@pytest.mark.parametrize(("operation", "new", "migration"), _WRITERS, ids=[w[0] for w in _WRITERS])
def test_apply_refuses_a_move_out_of_rejected_and_leaves_the_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, new: str, migration: str
) -> None:
    """The refusal names what to change, and the served state does not move.

    The command's generic remedy, "Fix the migration set, then retry.", reads as
    editing a frozen migration, so the refusal carries its own (decision 3).
    """
    project = _rejected_then(tmp_path, monkeypatch, migration)
    before = _served(project.root)

    code, payload = cli("migrate", "apply")

    assert code == 4, payload
    assert payload.get("error") == (
        f"Migration `{SORTS_BEFORE_A_DRAFT}`: `{operation}` would move `{ITEM_ID}` "
        f"from `rejected` to `{new}`, and no status move leaves `rejected`."
    ), payload
    assert payload.get("remedy") == _REMEDY, payload
    assert _served(project.root) == before


def test_validate_names_the_refused_transition_and_still_calls_the_set_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How validate grades an engine-time refusal is #1056's; this records today's grade."""
    operation, new, migration = _WRITERS[2]
    _rejected_then(tmp_path, monkeypatch, migration)

    payload = cli_ok("migrate", "validate")

    assert payload["valid"] is True
    unavailable = str(payload.get("permissiveMovesUnavailable"))
    named = (SORTS_BEFORE_A_DRAFT, ITEM_ID, "`rejected`", f"`{new}`", operation)
    assert [token for token in named if token not in unavailable] == [], payload
