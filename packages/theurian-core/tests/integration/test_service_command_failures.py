"""#1177, #1194: a refused restart, stop, deregistration or install is not reported as done.

The real adapters over a fake runner, and ``FakeService`` where the method
itself raises. ``SubprocessRunner.run`` is refused for every test here, so a
patch that misses fails the test instead of reaching ``launchctl`` (#1184).
"""

from __future__ import annotations

import asyncio
import errno
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, override

import pytest
from fakes.setup import FakeService
from typer.testing import CliRunner

from theurian.application.setup_service import SetupRequest, SetupService
from theurian.cli.main import app
from theurian.domain.ports.daemon_manager import DaemonManager, ServiceCommandError
from theurian.domain.setup import SetupState, StepId, StepOutcome, StepStatus
from theurian.infrastructure.secrets.file_store import TOKEN_KEY
from theurian.infrastructure.services import detect_manager
from theurian.infrastructure.services.launchagent import LaunchAgentManager
from theurian.infrastructure.services.runner import CommandResult, SubprocessRunner
from theurian.infrastructure.services.systemd_user import SystemdUserManager
from theurian.security.tokens import describe

sys.path.append(str(Path(__file__).parent))
from test_setup_partial_failure import _context

pytestmark = pytest.mark.integration

_REFUSAL = "Input/output error"
_REFUSED = CommandResult(exit_code=5, stderr=_REFUSAL)

#: How a running service answers `launchctl print` and `systemctl is-active`.
_RUNNING = {
    "launchctl print": CommandResult(exit_code=0, stdout="pid = 4242"),
    "is-active": CommandResult(exit_code=0, stdout="active"),
}

Adapter = type[LaunchAgentManager] | type[SystemdUserManager]


class _Runner:
    """Answers from ``replies`` by command fragment, else from ``_RUNNING``, else exit 0."""

    def __init__(self, replies: Mapping[str, CommandResult]) -> None:
        self._replies = replies
        self.ran: list[str] = []

    def run(
        self,
        args: Sequence[str],
        *,
        timeout: float = 20.0,  # noqa: ARG002 - part of the CommandRunner protocol
        env: Mapping[str, str] | None = None,  # noqa: ARG002
    ) -> CommandResult:
        command = " ".join(args)
        self.ran.append(command)
        for table in (self._replies, _RUNNING):
            for fragment, reply in table.items():
                if fragment in command:
                    return reply
        return CommandResult(exit_code=0)

    def which(self, executable: str) -> str | None:
        return f"/usr/bin/{executable}"


def _refuse(*_: object, **__: object) -> CommandResult:
    raise AssertionError("a test reached a real service manager (#1184)")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(SubprocessRunner, "run", _refuse)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("theurian.daemon.instance.probe_health", lambda **_: None)
    monkeypatch.setattr("theurian.cli.auth_commands.probe_health", lambda **_: None)
    return tmp_path


def _definition(manager: LaunchAgentManager | SystemdUserManager) -> Path:
    return manager.plist_path if isinstance(manager, LaunchAgentManager) else manager.unit_path


def _registered(
    adapter: Adapter, home: Path, runner: _Runner, *, definition: bool = True
) -> LaunchAgentManager | SystemdUserManager:
    manager = adapter(executable="/x/theurian", home=home, runner=runner)
    if not definition:
        return manager
    _definition(manager).parent.mkdir(parents=True)
    _definition(manager).touch()
    return manager


def _serve(monkeypatch: pytest.MonkeyPatch, service: DaemonManager | None) -> None:
    for site in (
        "theurian.infrastructure.services.detect_manager",
        "theurian.cli.auth_commands.detect_manager",
        "theurian.cli.setup_commands.detect_manager",
    ):
        monkeypatch.setattr(site, lambda **_: service)


@pytest.mark.parametrize(
    ("adapter", "failing"),
    [(LaunchAgentManager, "launchctl kickstart -k"), (SystemdUserManager, "--user restart")],
    ids=["launchagent", "systemd"],
)
def test_a_refused_restart_answers_not_restarted_and_names_the_restart(
    home: Path, monkeypatch: pytest.MonkeyPatch, adapter: Adapter, failing: str
) -> None:
    runner = _Runner({failing: _REFUSED})
    _serve(monkeypatch, _registered(adapter, home, runner))
    monkeypatch.setattr("theurian.cli.auth_commands.probe_health", lambda **_: object())

    result = CliRunner().invoke(app, ["auth", "rotate", "--json", "--port", "7420"])

    assert result.exit_code == 0, result.stderr
    assert any(failing in command for command in runner.ran)
    payload = json.loads(result.stdout)
    assert payload["rotated"] is True
    assert payload["daemonRestarted"] is False
    assert payload["nextSteps"][0].startswith("Restart the daemon")


def test_a_restart_that_raises_still_completes_the_rotation(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0011 §8 for a restart that raises ``OSError``: the rotation still completes."""

    class _Unrestartable(FakeService):
        @override
        async def restart(self) -> None:
            raise PermissionError(errno.EPERM, "Operation not permitted")

    _serve(monkeypatch, None)
    token_file = home / "data" / "auth" / TOKEN_KEY
    assert CliRunner().invoke(app, ["auth", "rotate", "--json"]).exit_code == 0
    before = token_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _Unrestartable(installed=True))

    result = CliRunner().invoke(app, ["auth", "rotate", "--json"])

    assert result.exit_code == 0, result.exception
    payload = json.loads(result.stdout)
    assert payload["daemonRestarted"] is False
    after = token_file.read_text(encoding="utf-8")
    assert after != before
    assert payload["token"] == describe(after)


@pytest.mark.parametrize(
    ("adapter", "failing"),
    [(LaunchAgentManager, "launchctl kill SIGTERM"), (SystemdUserManager, "systemctl --user stop")],
    ids=["launchagent", "systemd"],
)
def test_a_refused_stop_is_refused_not_reported_as_stopped(
    home: Path, monkeypatch: pytest.MonkeyPatch, adapter: Adapter, failing: str
) -> None:
    _serve(monkeypatch, _registered(adapter, home, _Runner({failing: _REFUSED})))

    result = CliRunner().invoke(app, ["daemon", "stop", "--json"])

    assert result.exit_code == 1
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert set(payload) == {"error", "remedy"}
    assert f"`{failing}" in payload["error"]
    assert payload["error"].endswith(f"exited 5: {_REFUSAL}")
    assert "run `theurian daemon stop` again" in payload["remedy"]
    assert "`theurian daemon status`" in payload["remedy"]


@pytest.mark.parametrize(
    ("adapter", "failing"),
    [
        (LaunchAgentManager, "launchctl bootout"),
        (SystemdUserManager, "systemctl --user disable --now"),
        (SystemdUserManager, "systemctl --user daemon-reload"),
    ],
    ids=["launchagent", "systemd-disable", "systemd-daemon-reload"],
)
def test_a_refused_deregistration_is_a_warning_and_the_definition_is_still_removed(
    home: Path, monkeypatch: pytest.MonkeyPatch, adapter: Adapter, failing: str
) -> None:
    manager = _registered(adapter, home, _Runner({failing: _REFUSED}))
    _serve(monkeypatch, manager)

    result = CliRunner().invoke(app, ["uninstall", "--json"])

    assert result.exit_code == 0, result.stderr
    [warning] = json.loads(result.stdout)["warnings"]
    assert warning.startswith(f"`{failing}")
    assert warning.endswith(f"exited 5: {_REFUSAL}")
    assert not _definition(manager).exists()


def _expected(
    command: str, manager: LaunchAgentManager | SystemdUserManager, home: Path
) -> dict[str, Any]:
    identifier = (
        "dev.theurian.daemon" if manager.platform_id == "launchagent" else "theurian.service"
    )
    if command == "daemon start":
        return {
            "decision": "start",
            "detail": f"Asked {manager.platform_id} to start {identifier}.",
        }
    if command == "daemon stop":
        return {"service": identifier, "stopped": True}
    if command == "uninstall":
        return {
            "dryRun": False,
            "kept": [
                str(home / "data"),
                "Approved knowledge in your repository, which Theurian never deletes.",
            ],
            "removed": [str(_definition(manager))],
            "serviceOnly": True,
            "warnings": [],
        }
    token_file = home / "data" / "auth" / TOKEN_KEY
    return {
        "daemonRestarted": True,
        "nextSteps": [
            "Open a new shell, or re-source your profile, so $THEURIAN_MCP_TOKEN "
            "picks up the new value."
        ],
        "rotated": True,
        "token": describe(token_file.read_text(encoding="utf-8")),
        "tokenFile": str(token_file),
    }


@pytest.mark.parametrize(
    "adapter", [LaunchAgentManager, SystemdUserManager], ids=["launchagent", "systemd"]
)
@pytest.mark.parametrize("command", ["auth rotate", "daemon start", "daemon stop", "uninstall"])
def test_a_command_the_service_manager_accepts_answers_as_before(
    home: Path, monkeypatch: pytest.MonkeyPatch, adapter: Adapter, command: str
) -> None:
    """The output pinned byte for byte, as 2de1f3e2 printed it."""
    manager = _registered(adapter, home, _Runner({}))
    _serve(monkeypatch, manager)

    result = CliRunner().invoke(app, [*command.split(), "--json"])

    assert result.exit_code == 0, result.stderr
    expected = _expected(command, manager, home)
    assert result.stdout == json.dumps(expected, indent=2, sort_keys=True) + "\n"


#: The exit codes launchd gave a label it had never loaded, measured 2026-12-17.
_UNKNOWN_TO_LAUNCHD = {
    "launchctl print": CommandResult(exit_code=113, stderr="Could not find service"),
    "launchctl bootout": CommandResult(exit_code=3, stderr="Boot-out failed: 3: No such process"),
}

_NO_UNIT = CommandResult(
    exit_code=1, stderr="Failed to disable unit: Unit file theurian.service does not exist."
)


@pytest.mark.parametrize(
    ("adapter", "definition", "replies"),
    [
        (LaunchAgentManager, False, _UNKNOWN_TO_LAUNCHD),
        (LaunchAgentManager, True, _UNKNOWN_TO_LAUNCHD),
        (SystemdUserManager, False, {"disable --now": _NO_UNIT}),
        (SystemdUserManager, False, {"disable --now": _NO_UNIT, "daemon-reload": _REFUSED}),
    ],
    ids=[
        "launchagent-never-set-up",
        "launchagent-plist-not-loaded",
        "systemd-no-unit",
        "systemd-no-unit-reload-refused",
    ],
)
def test_uninstalling_where_no_job_is_loaded_answers_as_before(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter: Adapter,
    definition: bool,
    replies: Mapping[str, CommandResult],
) -> None:
    manager = _registered(adapter, home, _Runner(replies), definition=definition)
    _serve(monkeypatch, manager)

    result = CliRunner().invoke(app, ["uninstall", "--json"])

    assert result.exit_code == 0, result.stderr
    expected = _expected("uninstall", manager, home)
    assert result.stdout == json.dumps(expected, indent=2, sort_keys=True) + "\n"


_STOP = {LaunchAgentManager: "launchctl kill", SystemdUserManager: "systemctl --user stop"}


@pytest.mark.parametrize(
    ("adapter", "stopped"),
    [
        (LaunchAgentManager, {"launchctl print": CommandResult(exit_code=0)}),
        (LaunchAgentManager, _UNKNOWN_TO_LAUNCHD),
        (SystemdUserManager, {"is-active": CommandResult(exit_code=3, stdout="inactive")}),
        (SystemdUserManager, {"is-active": CommandResult(exit_code=3, stdout="failed")}),
    ],
    ids=["launchagent-no-pid", "launchagent-not-loaded", "systemd-inactive", "systemd-failed"],
)
@pytest.mark.parametrize("answer", [CommandResult(exit_code=0), _REFUSED], ids=["ok", "refused"])
def test_stopping_a_stopped_service_answers_as_before(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter: Adapter,
    stopped: Mapping[str, CommandResult],
    answer: CommandResult,
) -> None:
    """The port: a service read as stopped is a no-op to stop, whatever the stop answers."""
    manager = _registered(adapter, home, _Runner({**stopped, _STOP[adapter]: answer}))
    _serve(monkeypatch, manager)

    result = CliRunner().invoke(app, ["daemon", "stop", "--json"])

    assert result.exit_code == 0, result.stderr
    expected = _expected("daemon stop", manager, home)
    assert result.stdout == json.dumps(expected, indent=2, sort_keys=True) + "\n"


_TIMED_OUT = CommandResult(exit_code=124, stderr="timed out after 20.0s")


@pytest.mark.parametrize(
    ("adapter", "probe"),
    [
        (LaunchAgentManager, {"launchctl print": _TIMED_OUT}),
        (SystemdUserManager, {"is-active": CommandResult(exit_code=3, stdout="activating")}),
        (SystemdUserManager, {"is-active": _TIMED_OUT}),
    ],
    ids=["launchagent-print-timed-out", "systemd-activating", "systemd-is-active-timed-out"],
)
def test_a_refused_stop_is_excused_only_by_reading_the_service_as_stopped(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter: Adapter,
    probe: Mapping[str, CommandResult],
) -> None:
    _serve(monkeypatch, _registered(adapter, home, _Runner({**probe, _STOP[adapter]: _REFUSED})))

    result = CliRunner().invoke(app, ["daemon", "stop", "--json"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert json.loads(result.stderr)["error"].endswith(f"exited 5: {_REFUSAL}")


@pytest.mark.parametrize(
    "printed",
    [_TIMED_OUT, CommandResult(exit_code=0)],
    ids=["print-timed-out", "print-loaded-without-a-pid"],
)
def test_a_refused_bootout_is_excused_only_by_reading_the_job_as_not_loaded(
    home: Path, monkeypatch: pytest.MonkeyPatch, printed: CommandResult
) -> None:
    runner = _Runner({"launchctl print": printed, "launchctl bootout": _REFUSED})
    _serve(monkeypatch, _registered(LaunchAgentManager, home, runner))

    result = CliRunner().invoke(app, ["uninstall", "--json"])

    assert result.exit_code == 0, result.stderr
    [warning] = json.loads(result.stdout)["warnings"]
    assert warning.startswith("`launchctl bootout")


_LOADED = _RUNNING["launchctl print"]
_BUS = CommandResult(exit_code=1, stderr="Failed to connect to bus")


def _install(manager: LaunchAgentManager | SystemdUserManager) -> None:
    asyncio.run(manager.install(port=7419, data_directory="/d"))


def _halted_detail(home: Path, adapter: Adapter, replies: Mapping[str, CommandResult]) -> str:
    runner = _Runner(replies)
    service = adapter(executable=str(home / "bin" / "theurian"), home=home / "home", runner=runner)
    report = SetupService(_context(home, service=service)).run(SetupRequest())
    step = report.step(StepId.DAEMON_SERVICE)
    assert report.state is SetupState.HALTED
    assert step is not None
    assert step.outcome is StepOutcome.FAILED
    return step.detail


def test_a_refused_bootstrap_makes_install_raise_naming_the_bootstrap(home: Path) -> None:
    runner = _Runner({"launchctl bootstrap": _REFUSED})
    manager = LaunchAgentManager(executable="/x/theurian", home=home, runner=runner)

    with pytest.raises(
        ServiceCommandError, match=rf"`launchctl bootstrap .*` exited 5: {_REFUSAL}"
    ):
        _install(manager)


def test_setup_halts_on_a_refused_launchd_bootstrap(home: Path) -> None:
    detail = _halted_detail(home, LaunchAgentManager, {"launchctl bootstrap": _REFUSED})

    assert "launchctl bootstrap" in detail
    assert _REFUSAL in detail


@pytest.mark.parametrize("printed", [_LOADED, _TIMED_OUT], ids=["print-loaded", "print-timed-out"])
def test_a_refused_bootout_is_excused_only_by_reading_the_job_as_not_loaded_on_install(
    home: Path, printed: CommandResult
) -> None:
    runner = _Runner({"launchctl bootout": _REFUSED, "launchctl print": printed})
    manager = LaunchAgentManager(executable="/x/theurian", home=home, runner=runner)

    with pytest.raises(ServiceCommandError, match=rf"`launchctl bootout .*` exited 5: {_REFUSAL}"):
        _install(manager)

    assert not any("bootstrap" in command for command in runner.ran)


def test_installing_where_launchd_never_loaded_the_label_runs_bootout_print_bootstrap_kickstart(
    home: Path,
) -> None:
    runner = _Runner(_UNKNOWN_TO_LAUNCHD)
    manager = LaunchAgentManager(executable="/x/theurian", home=home, runner=runner)

    _install(manager)

    verbs = [command.split()[1] for command in runner.ran]
    assert verbs == ["bootout", "print", "bootstrap", "kickstart"]


@pytest.mark.parametrize("failing", ["daemon-reload", "enable"])
def test_a_refused_systemd_registration_step_makes_install_raise_naming_it(
    home: Path, failing: str
) -> None:
    manager = SystemdUserManager(
        executable="/x/theurian", home=home, runner=_Runner({failing: _REFUSED})
    )

    with pytest.raises(ServiceCommandError, match=rf"`systemctl --user {failing}.*` exited 5"):
        _install(manager)


def test_setup_halts_on_a_refused_systemd_enable(home: Path) -> None:
    detail = _halted_detail(home, SystemdUserManager, {"enable": _BUS})

    assert "systemctl --user enable" in detail
    assert "Failed to connect to bus" in detail


def test_setup_on_a_linux_host_with_no_user_manager_reaches_mcp_connection(home: Path) -> None:
    """A host answering `offline` gets no manager from `detect_manager`, so
    daemon-service is not applicable and the run reaches mcp-connection (#1223)."""
    runner = _Runner(
        {
            "is-system-running": CommandResult(exit_code=1, stdout="offline\n"),
            "systemctl": CommandResult(
                exit_code=1, stderr="Failed to connect to bus: No medium found"
            ),
        }
    )
    service = detect_manager(
        executable=str(home / "bin" / "theurian"),
        home=home / "home",
        runner=runner,
        platform="linux",
    )

    report = SetupService(_context(home, service=service)).run(SetupRequest())

    daemon = report.step(StepId.DAEMON_SERVICE)
    mcp = report.step(StepId.MCP_CONNECTION)
    assert report.state is not SetupState.HALTED
    assert daemon is not None and daemon.status is StepStatus.NOT_APPLICABLE
    assert mcp is not None and mcp.outcome is StepOutcome.CHANGED
