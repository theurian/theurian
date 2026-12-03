"""#1101: ``migrate apply`` keeps a concurrent apply's walk that its own walk cannot see.

The interleaving is deterministic and sleep-free: the wrapped ``walk_first_parent`` returns
A's real walk only after ``during`` (B's commit and full apply) has run, which is exactly
"A walks, B completes, A takes the lock".
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from edge_collection_support import (
    EDGES,
    ITEM,
    _apply,
    _commit,
    _rows,
    committed_project,
    runner,
)
from git_isolation_fixtures import git

from theurian.application.project_service import BuildProvenance
from theurian.cli import commands
from theurian.cli import migration_pipeline as pipeline
from theurian.cli.main import app
from theurian.domain.specification import WalkRecord
from theurian.infrastructure.git.first_parent_walk import (
    FirstParentWalk,
    WalkedCommit,
    walk_first_parent,
)
from theurian.infrastructure.sqlite.schema import DDL
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter

pytestmark = pytest.mark.integration

_STORED: Final = "SELECT walk_commit FROM schema_metadata"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return committed_project(tmp_path, monkeypatch)


def _ref(name: str) -> str:
    return f"change {name}\n\nRefs: {ITEM}\n"


def _interleave(monkeypatch: pytest.MonkeyPatch, during: Callable[[], None]) -> None:
    """Run ``during`` once, inside the next walk, after the real walk has read HEAD."""
    armed = [True]

    def walk(root: Path | None) -> FirstParentWalk:
        mine = walk_first_parent(root)
        if armed and armed.pop():
            during()
        return mine

    monkeypatch.setattr(commands, "walk_first_parent", walk)


def test_a_walk_recorded_meanwhile_by_a_newer_apply_is_not_replaced_by_an_older_one(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1101 AC1/AC5: the stored walk and edges end as the newer apply's, and the apply that
    yielded recorded none, so the stored record names the newer walk and not h1's."""
    _commit(project, "h1.py", _ref("h1"))
    assert _apply()[0].exit_code == 0
    seen: list[Any] = []
    h2 = ["unset"]

    def b() -> None:
        h2[0] = _commit(project, "h2.py", _ref("h2"))
        assert _apply()[0].exit_code == 0
        seen.extend(_rows(project, EDGES))

    _interleave(monkeypatch, b)

    result, payload = _apply()

    assert result.exit_code == 0 and payload["traceability"] is None, payload
    assert h2[0] in {row[0] for row in seen}
    assert _rows(project, _STORED) == [(h2[0],)]
    assert _rows(project, EDGES) == seen


def test_the_text_form_names_the_kept_walk_and_the_remedy(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(project, "h1.py", _ref("h1"))
    assert _apply()[0].exit_code == 0
    h2 = ["unset"]

    def b() -> None:
        h2[0] = _commit(project, "h2.py", _ref("h2"))
        assert _apply()[0].exit_code == 0

    _interleave(monkeypatch, b)

    result = runner.invoke(app, ["migrate", "apply"])

    assert result.exit_code == 0, result.stdout
    assert (
        f"traceability: not recorded: walk {h2[0]}, recorded by a concurrent apply and not "
        "among the commits this walk read, is kept. Run `theurian migrate apply` again to "
        "record HEAD's walk." in result.stdout.splitlines()
    )


def test_a_first_apply_that_a_concurrent_first_apply_beats_keeps_the_winners_walk(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token of a database that does not exist yet is the empty record, a real value, so
    a concurrent apply that creates it and records an off-chain commit counts as a change."""
    _commit(project, "h1.py", _ref("h1"))
    h2 = ["unset"]

    def b() -> None:
        h2[0] = _commit(project, "h2.py", _ref("h2"))
        assert _apply()[0].exit_code == 0

    _interleave(monkeypatch, b)

    result, payload = _apply()

    assert result.exit_code == 0 and payload["traceability"] is None, payload
    assert _rows(project, _STORED) == [(h2[0],)]


def test_an_unreadable_token_replaces_rather_than_keeps(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No token is today's behaviour, never a skip: nothing is known about what changed."""
    _commit(project, "h1.py", _ref("h1"))
    assert _apply()[0].exit_code == 0
    h1 = git(project, "rev-parse", "HEAD").strip()

    def unreadable(self: SqliteCanonicalStore) -> WalkRecord:
        raise sqlite3.DatabaseError("planted")

    def b() -> None:
        _commit(project, "h2.py", _ref("h2"))
        assert _apply()[0].exit_code == 0

    _interleave(monkeypatch, b)
    monkeypatch.setattr(SqliteCanonicalStore, "walk_record", unreadable)

    result, payload = _apply()

    assert result.exit_code == 0 and payload["traceability"]["walkCommit"] == h1, payload
    assert _rows(project, _STORED) == [(h1,)]


def test_a_database_that_does_not_exist_reads_as_the_empty_record_not_an_unreadable_one(
    tmp_path: Path,
) -> None:
    """None means unreadable and makes the guard replace; a missing database holds nothing."""
    record = pipeline.walk_recorded_in(tmp_path / "absent.db", built_here=True)

    assert record == WalkRecord(None, None, None, None, None)


def test_the_token_never_takes_a_walk_from_a_state_database_this_installation_did_not_build(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-19: a repository's doctored `.theurian/state/` is discarded under the lock, so its walk
    record must not become the ordering token either."""
    assert _apply()[0].exit_code == 0
    stored = _rows(project, _STORED)
    assert stored != [(None,)]
    BuildProvenance.default().path.unlink()
    tokens: list[WalkRecord | None] = []

    def spy(database: Path, *, built_here: bool) -> WalkRecord | None:
        tokens.append(pipeline.walk_recorded_in(database, built_here=built_here))
        return tokens[-1]

    monkeypatch.setattr(commands, "walk_recorded_in", spy)

    result, payload = _apply()

    assert result.exit_code == 0, payload
    assert tokens == [WalkRecord(None, None, None, None, None)]
    assert _rows(project, _STORED) == stored


def test_a_reset_with_no_concurrent_apply_is_never_stuck_on_the_newer_walk(project: Path) -> None:
    """AC2: a stored commit off HEAD's chain is not a concurrent apply when nothing changed it
    since the token read, so a reset or branch switch is recorded at once."""
    h0 = git(project, "rev-parse", "HEAD").strip()
    _commit(project, "h1.py", _ref("h1"))
    h2 = _commit(project, "h2.py", _ref("h2"))
    assert _apply()[0].exit_code == 0
    assert _rows(project, _STORED) == [(h2,)]
    git(project, "reset", "-q", "--hard", h0)

    result, payload = _apply()

    assert result.exit_code == 0 and payload["traceability"]["walkCommit"] == h0, payload
    assert _rows(project, _STORED) == [(h0,)]
    assert _rows(project, EDGES) == []


def test_a_concurrent_apply_that_recorded_an_ancestor_is_replaced(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: B recording h1, an ancestor of A's walk at h2, after A's token read changes the
    stored commit but leaves nothing A cannot see, so A's newer walk replaces it."""
    h0 = git(project, "rev-parse", "HEAD").strip()
    h1 = _commit(project, "h1.py", _ref("h1"))
    h2 = _commit(project, "h2.py", _ref("h2"))
    git(project, "reset", "-q", "--hard", h0)
    assert _apply()[0].exit_code == 0
    git(project, "reset", "-q", "--hard", h2)

    def b() -> None:
        git(project, "reset", "-q", "--hard", h1)
        assert _apply()[0].exit_code == 0
        assert _rows(project, _STORED) == [(h1,)]
        git(project, "reset", "-q", "--hard", h2)

    _interleave(monkeypatch, b)

    result, payload = _apply()

    assert result.exit_code == 0 and payload["traceability"]["walkCommit"] == h2, payload
    assert _rows(project, _STORED) == [(h2,)]


_H0, _H1, _H2, _OTHER = "0" * 40, "1" * 40, "2" * 40, "f" * 40


def _chain(*shas: str, walk_commit: str | None = None) -> FirstParentWalk:
    commits = tuple(WalkedCommit(s, None, (), b"") for s in shas)
    return FirstParentWalk(
        walk_commit or shas[0], commits, None, depth_bounded=False, budget_bounded=False
    )


@pytest.fixture
def writer_with() -> Iterator[Callable[[str | None], SqliteWriter]]:
    """Builds in-memory writers holding the given stored walk (``None``: no walk), closed after."""
    connections: list[sqlite3.Connection] = []

    def build(stored: str | None) -> SqliteWriter:
        connection = sqlite3.connect(":memory:")
        connections.append(connection)
        connection.row_factory = sqlite3.Row
        connection.executescript(DDL)
        connection.execute(
            "INSERT INTO schema_metadata (id, schema_version, engine_version, state_hash, "
            "created_at) VALUES (1, 5, 1, 'hash', 'now')"
        )
        writer = SqliteWriter(connection)
        if stored is not None:
            writer.record_walk(stored, None, False, False, None)
        return writer

    yield build
    for connection in connections:
        connection.close()


@pytest.mark.parametrize(
    "token", [WalkRecord(None, None, None, None, None), WalkRecord(_H0, *[None] * 4)]
)
def test_no_stored_walk_is_replaced_whatever_the_token(
    token: WalkRecord, writer_with: Callable[[str | None], SqliteWriter]
) -> None:
    assert pipeline._kept_walk(writer_with(None), _chain(_H2, _H1), token) is None


def test_a_depth_one_walk_whose_commits_omit_its_own_commit_replaces_its_own_record(
    writer_with: Callable[[str | None], SqliteWriter],
) -> None:
    """A depth-1 clone's walk holds no commits, so its own commit is named separately."""
    walk = FirstParentWalk(_H2, (), _H1, depth_bounded=False, budget_bounded=False)

    kept = pipeline._kept_walk(writer_with(_H2), walk, WalkRecord(_H0, *[None] * 4))

    assert kept is None


def test_an_off_chain_stored_walk_that_changed_is_the_one_case_kept(
    writer_with: Callable[[str | None], SqliteWriter],
) -> None:
    """The positive control of the table above: the same call, kept."""
    kept = pipeline._kept_walk(writer_with(_OTHER), _chain(_H2, _H1), WalkRecord(_H0, *[None] * 4))

    assert kept == _OTHER
