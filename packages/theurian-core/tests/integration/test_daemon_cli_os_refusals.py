"""#1157: an ``OSError`` under a daemon command is a graded refusal, not a traceback.

``service.status()`` raises for EACCES on 3.13 -- ``Path.exists()`` on a plist
or unit whose directory cannot be searched -- and ``serve`` raises from the
token read. The fakes raise directly, so the refusal does not depend on which
interpreter makes ``status()`` raise.
"""

from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any, override

import pytest
from fakes.setup import FakeService
from typer.testing import CliRunner

from theurian.cli.main import app
from theurian.domain.ports.daemon_manager import ServiceStatus
from theurian.infrastructure.secrets.file_store import TOKEN_KEY

pytestmark = pytest.mark.integration


class _UnprobableService(FakeService):
    def __init__(self, exc: OSError) -> None:
        super().__init__()
        self._exc = exc

    @override
    async def status(self) -> ServiceStatus:
        raise self._exc


def _permission_denied(path: Path) -> PermissionError:
    return PermissionError(errno.EACCES, "Permission denied", str(path))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("theurian.daemon.instance.probe_health", lambda **_: None)
    monkeypatch.setattr("theurian.cli.auth_commands.probe_health", lambda **_: None)
    return tmp_path


def _refusal(args: list[str]) -> dict[str, Any]:
    result = CliRunner().invoke(app, args)
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    assert result.stdout == ""
    payload: dict[str, Any] = json.loads(result.stderr)
    assert set(payload) == {"error", "remedy"}
    return payload


@pytest.mark.parametrize(
    "command",
    [["daemon", "status", "--port", "7420"], ["daemon", "stop"], ["daemon", "start"]],
    ids=" ".join,
)
def test_a_status_probe_that_raises_is_refused_with_the_directory_to_search(
    home: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    plist = home / "Library" / "LaunchAgents" / "dev.theurian.daemon.plist"
    service = _UnprobableService(_permission_denied(plist))
    monkeypatch.setattr("theurian.infrastructure.services.detect_manager", lambda **_: service)

    payload = _refusal([*command, "--json"])

    assert "PermissionError" in payload["error"]
    assert str(plist) in payload["remedy"]
    assert f"Check that you can search {plist.parent}: `ls -ld {plist.parent}`" in payload["remedy"]
    assert f"`theurian {command[0]} {command[1]}`" in payload["remedy"]


def test_an_errno_with_no_known_cure_is_named_without_one(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plist = home / "Library" / "LaunchAgents" / "dev.theurian.daemon.plist"
    service = _UnprobableService(OSError(errno.EIO, "Input/output error", str(plist)))
    monkeypatch.setattr("theurian.infrastructure.services.detect_manager", lambda **_: service)

    remedy = _refusal(["daemon", "status", "--json"])["remedy"]

    assert "Input/output error, and no cure for that is known here" in remedy
    assert f"`ls -ld {plist.parent}`" in remedy
    assert "Check that you can" not in remedy


def test_auth_rotate_probes_the_service_before_it_writes_anything(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused with the old token and the env file as they were, not after the write."""
    monkeypatch.setattr("theurian.cli.auth_commands.detect_manager", lambda **_: None)
    assert CliRunner().invoke(app, ["auth", "rotate", "--json"]).exit_code == 0
    token_file = home / "data" / "auth" / TOKEN_KEY
    env_file = home / "data" / "env"
    env_file.write_text("export MINE=1\n", encoding="utf-8")
    token_before, env_before = token_file.read_bytes(), env_file.read_bytes()
    plist = home / "Library" / "LaunchAgents" / "dev.theurian.daemon.plist"
    service = _UnprobableService(_permission_denied(plist))
    monkeypatch.setattr("theurian.cli.auth_commands.detect_manager", lambda **_: service)

    payload = _refusal(["auth", "rotate", "--json"])

    assert token_file.read_bytes() == token_before
    assert env_file.read_bytes() == env_before
    assert payload["error"].startswith("Nothing was rotated")
    assert f"`ls -ld {plist.parent}`" in payload["remedy"]
    assert "`theurian auth rotate`" in payload["remedy"]


def test_auth_rotate_restarts_a_registered_service_after_the_write(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = home / "data" / "auth" / TOKEN_KEY
    written_at_restart: list[bool] = []

    class _Registered(FakeService):
        @override
        async def restart(self) -> None:
            written_at_restart.append(token_file.is_file())

    service = _Registered(installed=True)
    monkeypatch.setattr("theurian.cli.auth_commands.detect_manager", lambda **_: service)

    result = CliRunner().invoke(app, ["auth", "rotate", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["daemonRestarted"] is True
    assert written_at_restart == [True]


def _refuse_a_foreground_start(monkeypatch: pytest.MonkeyPatch, exc: OSError) -> dict[str, Any]:
    def _serve(**_: object) -> None:
        raise exc

    monkeypatch.setattr("theurian.daemon.runner.serve", _serve)
    payload = _refusal(["daemon", "start", "--foreground", "--port", "7420", "--json"])
    assert payload["error"] == f"The daemon could not start ({type(exc).__name__})."
    assert "`theurian daemon start --foreground`" in payload["remedy"]
    return payload


def test_a_foreground_start_refuses_a_token_it_cannot_read_with_the_paths_to_check(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command the installed service runs, reading the token under ``auth/``."""
    auth = home / "data" / "auth"
    exc = _permission_denied(auth / TOKEN_KEY)

    remedy = _refuse_a_foreground_start(monkeypatch, exc)["remedy"]

    assert (
        f"Check that you can search and write {auth}, and read and write {auth / TOKEN_KEY}: "
        f"`ls -ld {auth} {auth / TOKEN_KEY}`"
    ) in remedy


def test_a_foreground_start_refuses_an_oserror_that_names_no_path(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exc = OSError(errno.EADDRINUSE, "Address already in use")

    remedy = _refuse_a_foreground_start(monkeypatch, exc)["remedy"]

    assert remedy.startswith("The operating system answered: Address already in use, and no cure")
