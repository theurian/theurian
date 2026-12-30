"""No migration moves an item out of ``rejected`` (ADR-0041 decisions 1, 3 and 4).

``rejected`` is where a secret that caused the rejection still lives, and
``restoreItem``, ``deprecateItem`` and ``upsertRevision`` could each move an item
out of it (#272).
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from collections.abc import Callable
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

from theurian.domain.state import state_inputs_from

pytestmark = pytest.mark.integration

_REMEDY: Final = (
    "No later migration cures this. Edit the refused migration so it moves no item out of "
    "`rejected`, or remove it if that move is all it does and no migration names it in "
    "`dependsOn`; commit the change, then run `theurian migrate apply`. If that migration was "
    "already applied, the change also trips an applied-migration guard: delete `.theurian/state/` "
    "before that apply, which then rebuilds canonical state from the corrected migrations (FR-K4)."
)

_IN_PLACE_BODY: Final = "in-place.md"

#: Sorts after the root migration and before ``SORTS_BEFORE_A_DRAFT``.
_MERGED_LATER: Final = "01K1AAAAAB01234567890ABCDE"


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

_IN_PLACE_APPROVAL_MIGRATION: Final = _migration(_IN_PLACE_APPROVAL)

#: (operation, the status it would write, the migration that carries it)
_WRITERS: Final = [
    (
        "restoreItem",
        "approved",
        _migration(f"  - op: restoreItem\n    itemId: {ITEM_ID}\n"),
    ),
    ("deprecateItem", "deprecated", deprecation(SORTS_BEFORE_A_DRAFT, ITEM_ID)),
    ("upsertRevision", "approved", _IN_PLACE_APPROVAL_MIGRATION),
]


def _served(root: Path) -> tuple[bytes, bytes]:
    """``active.json`` and the database it names."""
    state = root / ".theurian/state"
    pointer = (state / "active.json").read_bytes()
    return pointer, (state / json.loads(pointer)["databaseFilename"]).read_bytes()


def _rejected_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migration: str, status: str = "rejected"
) -> LabelledProject:
    """An applied project whose item is ``status``, plus one unapplied migration."""
    project = labelled_project(tmp_path, monkeypatch, sensitivity="internal", status=status)
    assert item_row(project.root, ITEM_ID)["status"] == status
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


def _stop_moving_out_of_rejected(project: LabelledProject) -> None:
    """The remedy's edit: ``_IN_PLACE_APPROVAL`` re-declares ``rejected`` instead."""
    migration = project.root / f".theurian/migrations/{SORTS_BEFORE_A_DRAFT}-hand.yaml"
    text = migration.read_text()
    assert text.count("status: approved") == 1, text
    migration.write_text(text.replace("status: approved", "status: rejected"))


def test_editing_an_unapplied_refused_migration_as_the_remedy_says_lets_apply_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _rejected_then(tmp_path, monkeypatch, _IN_PLACE_APPROVAL_MIGRATION)
    code, payload = cli("migrate", "apply")
    assert (code, payload.get("remedy")) == (4, _REMEDY), payload

    _stop_moving_out_of_rejected(project)
    cli_ok("migrate", "apply")

    assert item_row(project.root, ITEM_ID)["status"] == "rejected"


_DEPENDENT: Final = ".theurian/migrations/01K1CCCCCC01234567890ABCDE-hand.yaml"
_UNTIED: Final = _migration(
    f"  - op: changeOwner\n    itemId: {ITEM_ID}\n    owner: sec-team\n"
).replace(SORTS_BEFORE_A_DRAFT, Path(_DEPENDENT).name[:26])
_TIED: Final = f"{_UNTIED}dependsOn: [{SORTS_BEFORE_A_DRAFT}]\n"


def _remove(project: LabelledProject) -> None:
    (project.root / f".theurian/migrations/{SORTS_BEFORE_A_DRAFT}-hand.yaml").unlink()


def test_a_depended_on_removal_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Why the remedy offers removal only when no ``dependsOn`` names the migration."""
    project = _rejected_then(tmp_path, monkeypatch, _IN_PLACE_APPROVAL_MIGRATION)
    (project.root / _DEPENDENT).write_text(_TIED)
    assert cli("migrate", "apply")[1].get("remedy") == _REMEDY

    _remove(project)
    code, payload = cli("migrate", "apply")

    assert code == 4 and "depends on unknown migration" in str(payload.get("error")), payload
    assert item_row(project.root, ITEM_ID)["status"] == "rejected"


@pytest.mark.parametrize("cure", [_stop_moving_out_of_rejected, _remove], ids=["edit", "remove"])
@pytest.mark.parametrize("earlier_build", [True, False], ids=["earlier-build", "race"])
def test_a_refused_migration_that_was_applied_is_cured_by_the_remedy_and_a_state_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    earlier_build: bool,
    cure: Callable[[LabelledProject], None],
) -> None:
    """Either cure alone trips an applied-migration guard, so a remedy stopping there dead-ends.

    The earlier build is engine version 1 with the terminal check off. In the race,
    this build applies the move, then a rejection that sorts before it is merged.
    """
    with monkeypatch.context() as earlier:
        if earlier_build:
            earlier.setattr(
                "theurian.application.project_service.state_inputs_from",
                lambda *a, **k: dataclasses.replace(state_inputs_from(*a, **k), engine_version=1),
            )
            earlier.setattr(
                "theurian.application.migration_engine._refuse_leaving_terminal", lambda *_: None
            )
        status = "rejected" if earlier_build else "approved"
        project = _rejected_then(tmp_path, monkeypatch, _IN_PLACE_APPROVAL_MIGRATION, status)
        if cure is _stop_moving_out_of_rejected:
            (project.root / _DEPENDENT).write_text(_TIED)
        cli_ok("migrate", "apply")
    if not earlier_build:
        rejection = _IN_PLACE_APPROVAL_MIGRATION.replace(SORTS_BEFORE_A_DRAFT, _MERGED_LATER)
        (project.root / f".theurian/migrations/{_MERGED_LATER}-hand.yaml").write_text(
            rejection.replace("status: approved", "status: rejected")
        )
    assert item_row(project.root, ITEM_ID)["status"] == "approved"

    code, payload = cli("migrate", "apply")
    assert (code, payload.get("remedy")) == (4, _REMEDY), payload
    cure(project)
    code, payload = cli("migrate", "apply")
    guard = "no longer present" if cure is _remove else "checksum"
    assert code == 4 and guard in str(payload.get("error")), payload

    shutil.rmtree(project.root / ".theurian/state")
    cli_ok("migrate", "apply")

    assert item_row(project.root, ITEM_ID)["status"] == "rejected"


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
