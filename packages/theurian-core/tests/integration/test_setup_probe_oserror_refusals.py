"""``setup``, ``doctor`` and ``uninstall`` refuse a path they cannot examine (#1167).

An ``OSError`` from the repository-root probe or from ``installed_entry()`` ended
each command in a traceback, with no JSON for the plugin command that reads it.
It is the graded refusal ``_fail_an_os_refusal`` prints for #1157: exit 1, one
document, the path in the remedy. Mode-based faces skip as root.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from theurian.cli import setup_commands
from theurian.cli.main import app

pytestmark = pytest.mark.integration

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0
_ARGS = {
    "setup": ["setup", "--dry-run", "--port", "7420", "--json"],
    "doctor": ["doctor", "--port", "7420", "--json"],
    "uninstall": ["uninstall", "--dry-run", "--port", "7420", "--json"],
}


class _RefusingService:
    """A service manager that fails the test on any call."""

    platform_id = "refusing"

    def __getattr__(self, name: str) -> Any:
        if name in {"plist_path", "unit_path"}:  # `_service_path` reads these as optional
            raise AttributeError(name)
        raise AssertionError(f"the service manager was reached: {name}")


@contextmanager
def _unsearchable(path: Path) -> Iterator[None]:
    mode = path.stat().st_mode & 0o777
    path.chmod(0o000)
    try:
        yield
    finally:
        path.chmod(mode)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "outer" / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(project)
    monkeypatch.setattr(setup_commands, "detect_manager", lambda **_: _RefusingService())
    return tmp_path


def _refused(command: str, *, path: Path) -> None:
    result = CliRunner().invoke(app, _ARGS[command], catch_exceptions=False)

    output = (result.stdout or "") + (result.stderr or "")
    assert result.exit_code == 1
    assert "Traceback" not in output
    document = json.loads(result.stdout or result.stderr)
    assert str(path) in json.dumps(document)


@pytest.mark.parametrize("command", ["setup", "doctor", "uninstall"])
def test_a_self_looping_git_entry_is_a_refusal_naming_it(sandbox: Path, command: str) -> None:
    """ELOOP from the repository-root probe, on every entry point that builds a context."""
    git = (sandbox / "outer" / "proj").resolve() / ".git"
    git.symlink_to(git)

    _refused(command, path=git)


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
@pytest.mark.parametrize("command", ["setup", "doctor", "uninstall"])
def test_a_git_link_into_an_unsearchable_directory_is_a_refusal_naming_it(
    sandbox: Path, command: str
) -> None:
    """EACCES from the repository-root probe, on every entry point that builds a context."""
    locked = sandbox / "locked"
    (locked / "inner").mkdir(parents=True)
    git = (sandbox / "outer" / "proj").resolve() / ".git"
    git.symlink_to(locked / "inner")

    with _unsearchable(locked):
        _refused(command, path=git)


def test_uninstall_refuses_a_self_looping_claude_config_before_any_service_call(
    sandbox: Path,
) -> None:
    """ELOOP from ``installed_entry()``; the stub service raises if it is reached."""
    config = sandbox / "home" / ".claude.json"
    config.symlink_to(config)

    _refused("uninstall", path=config)


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_uninstall_refuses_an_unsearchable_claude_config_directory_before_any_service_call(
    sandbox: Path,
) -> None:
    """EACCES from ``installed_entry()``; the stub service raises if it is reached."""
    home = sandbox / "home"
    (home / ".claude.json").write_text("{}")

    with _unsearchable(home):
        _refused("uninstall", path=home / ".claude.json")
