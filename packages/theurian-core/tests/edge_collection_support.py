"""Helpers shared by the edge-collection CLI tests, moved out of
``integration/test_edge_collection_cli.py`` so a second file can import them: sibling test
modules are not importable under ``--import-mode=importlib``."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Final

import pytest
from git_isolation_fixtures import git, new_repo
from label_inheritance_support import BODY, ROOT_MIGRATION_ID, ROOT_REVISION_ID, root_migration
from typer.testing import CliRunner, Result

from theurian.cli.main import app

runner = CliRunner()

ITEM: Final = "architecture.auth-policy"
EDGES: Final = (
    "SELECT source_commit, source_type, source_id, target_type, target_id "
    "FROM traceability_edges ORDER BY 1, 3, 5"
)
#: Commits are dated so two repositories given the same history hold the same shas.
_DATED: Final = {"GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000"}


def _project(
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sensitivity: str | None = None,
    item: bool = True,
) -> Path:
    """An initialised project; its migration, uncommitted, creates :data:`ITEM` if ``item``."""
    root = new_repo(base / "demo")
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(base / "data"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(base))
    monkeypatch.chdir(root)
    assert runner.invoke(app, ["init", "--json"]).exit_code == 0
    if not item:
        return root
    (root / ".theurian/knowledge/architecture/auth-policy.md").write_text(BODY)
    (root / f".theurian/migrations/{ROOT_MIGRATION_ID}-auth.yaml").write_text(
        root_migration(
            item_id=ITEM,
            revision_id=ROOT_REVISION_ID,
            namespace="backend",
            sensitivity=sensitivity,
            trust_level="reviewed",
            status="approved",
        )
    )
    return root


def committed_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """:func:`_project` with its migration committed."""
    root = _project(tmp_path, monkeypatch)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "add the migration", extra_env=_DATED)
    return root


def _commit(root: Path, path: str, message: str) -> str:
    (root / path).write_text(message)
    git(root, "add", path)
    git(root, "commit", "-q", "-m", message, extra_env=_DATED)
    return git(root, "rev-parse", "HEAD").strip()


def _apply(*flags: str) -> tuple[Result, dict[str, Any]]:
    result = runner.invoke(app, ["migrate", "apply", "--json", *flags])
    return result, json.loads(result.stdout if result.exit_code == 0 else result.stderr)


def _rows(root: Path, sql: str) -> list[tuple[Any, ...]]:
    [database] = (root / ".theurian/state").glob("theurian-state-*.sqlite")
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(sql).fetchall()
