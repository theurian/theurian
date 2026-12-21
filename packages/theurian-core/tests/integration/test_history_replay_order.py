"""ADR-0042 *Context*'s amendment at acceptance: replay order does not differ between clones."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from history_corpus_support import PROJECT, A, _cli, _database, _Script, _session
from review_candidate_project import commit_one, git

pytestmark = pytest.mark.integration


def _clone(base: Path, *phases: tuple[int, ...]) -> tuple[list[dict[str, Any]], set[Any]]:
    """Each phase's steps land as migrations, then ``migrate apply``; its reports and the
    item statuses it ends with."""
    script = _Script(declare=False, withheld=True)
    script.at(1, held=False)
    script.create(A)
    script.revise(A, 1, "approved")
    script.at(2, held=False)
    script.restore(A)
    script.at(3, held=False)
    script.deprecate(A)
    (base / PROJECT).mkdir(parents=True)
    with _session(base) as root:
        git(root, "init", "-q", "-b", "main")
        commit_one(root, "README", "x\n", "init")
        _cli("init")
        knowledge = root / ".theurian/knowledge/history"
        knowledge.mkdir(parents=True)
        for revision, body in script.bodies.items():
            (knowledge / f"{revision}.md").write_text(body)
        _cli("project", "register", "--project-id", PROJECT)
        reports = []
        for phase in phases:
            for name, text in script.documents(phase.__contains__).items():
                (root / ".theurian/migrations" / name).write_text(text)
            reports.append(_cli("migrate", "apply"))
        with closing(sqlite3.connect(_database(root))) as connection:
            statuses = set(connection.execute("SELECT item_id, status FROM knowledge_items"))
    return reports, statuses


def test_an_existing_clone_given_an_earlier_id_replays_the_set_as_a_fresh_clone_does(
    tmp_path: Path,
) -> None:
    """Before its amendment, *Context*'s bullet predicted that the existing clone applies the
    earlier-id restore after the deprecation it already holds, ending ``approved`` where a
    fresh clone ends ``deprecated``."""
    (first, second), existing = _clone(tmp_path / "existing", (1, 3), (2,))
    [fresh], fresh_statuses = _clone(tmp_path / "fresh", (1, 2, 3))
    replayed = fresh["applied"]

    assert first["applied"] == [replayed[0], replayed[2]]
    assert replayed == sorted(replayed)
    assert (second["databaseCreated"], second["applied"]) == (True, replayed)
    assert second["stateHash"] == fresh["stateHash"]
    assert existing == fresh_statuses == {(A, "deprecated")}
