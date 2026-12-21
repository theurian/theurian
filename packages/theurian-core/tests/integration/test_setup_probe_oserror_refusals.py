"""``setup``, ``doctor`` and ``uninstall`` refuse a path they cannot examine (#1167).

An ``OSError`` from the repository-root probe or from ``installed_entry()`` ended
each command in a traceback, with no JSON for the plugin command that reads it.
It is the graded refusal ``_fail_an_os_refusal`` prints for #1157: exit 1, one
document on stderr and nothing on stdout, and a cure naming the component the OS
refused (the component ``_refused_component`` finds), by
the path's own spelling and never a link's target. Mode-based faces skip as root.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, override

import pytest
import typer
from fakes.setup import FakeService
from typer.testing import CliRunner

from theurian.cli import commands, setup_commands
from theurian.cli.main import app
from theurian.security import existence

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


def _refused(command: str, extra: list[str] | None = None) -> dict[str, Any]:
    args = _ARGS[command] + (extra or [])
    result = CliRunner().invoke(app, args, catch_exceptions=False)

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    document: dict[str, Any] = json.loads(result.stderr)
    assert set(document) == {"error", "remedy"}
    assert document["remedy"]
    return document


def _ls_arguments(remedy: str) -> list[list[str]]:
    """The argv of every backticked ``ls -ld`` command, split as a shell would."""
    commands_ = (shlex.split(c) for c in re.findall(r"`([^`]*)`", remedy))
    return [argv[2:] for argv in commands_ if argv[:2] == ["ls", "-ld"]]


def _git_link_into(sandbox: Path, target: str) -> tuple[Path, Path]:
    """``proj/.git`` linked into ``sealed-ZQ/<target>``; returns (the link, the sealed dir)."""
    sealed = sandbox / "sealed-ZQ"
    sealed.mkdir()
    git = (sandbox / "outer" / "proj").resolve() / ".git"
    git.symlink_to(sealed / target)
    return git, sealed


@pytest.mark.parametrize("command", ["setup", "doctor", "uninstall"])
def test_a_self_looping_git_entry_is_a_refusal_naming_its_directory(
    sandbox: Path, command: str
) -> None:
    """ELOOP is no permission cure: ``ls -ld`` names the parent, which is the only claim made."""
    proj = (sandbox / "outer" / "proj").resolve()
    (proj / ".git").symlink_to(proj / ".git")

    document = _refused(command)

    assert str(proj / ".git") in document["remedy"]
    assert _ls_arguments(document["remedy"]) == [[str(proj)]]


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
@pytest.mark.parametrize("command", ["setup", "doctor", "uninstall"])
def test_a_git_link_into_an_unsearchable_directory_is_refused_as_a_link_never_naming_its_target(
    sandbox: Path, command: str
) -> None:
    """The target of a link is text its author chose; the cure names the link the user gave."""
    git, sealed = _git_link_into(sandbox, "TARGETMARK")

    with _unsearchable(sealed):
        document = _refused(command)

    assert "is a link" in document["remedy"]
    assert _ls_arguments(document["remedy"]) == [[str(git)]]
    assert "TARGETMARK" not in json.dumps(document)
    assert "sealed-ZQ" not in json.dumps(document)


def test_uninstall_refuses_a_self_looping_claude_config(sandbox: Path) -> None:
    """ELOOP from ``installed_entry()``: the file's directory is the claim, not a mode."""
    home = sandbox / "home"
    (home / ".claude.json").symlink_to(home / ".claude.json")

    document = _refused("uninstall")

    assert _ls_arguments(document["remedy"]) == [[str(home)]]


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_uninstall_names_an_unreadable_claude_config_not_its_searchable_directory(
    sandbox: Path,
) -> None:
    """A leaf that stats but cannot be read is named by its own mode."""
    config = sandbox / "home" / ".claude.json"
    config.write_text("{}")
    config.chmod(0o000)

    try:
        document = _refused("uninstall")
    finally:
        config.chmod(0o600)

    assert _ls_arguments(document["remedy"]) == [[str(config)]]


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_uninstall_names_the_unsearchable_ancestor_above_the_claude_config_directory(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused component is ``h1``, two levels above the file, not the file's parent."""
    h1 = sandbox / "h1"
    home = h1 / "home"
    home.mkdir(parents=True)
    (home / ".claude.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))

    with _unsearchable(h1):
        document = _refused("uninstall")

    assert _ls_arguments(document["remedy"]) == [[str(h1)]]


def test_a_missing_ancestor_is_never_named_unsearchable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``os.access`` calls a missing directory unsearchable; the parent cure must stand."""
    plist = tmp_path / "Library" / "LaunchAgents" / "dev.theurian.daemon.plist"
    exc = PermissionError(errno.EACCES, "Permission denied", str(plist))

    with pytest.raises(typer.Exit):
        commands._fail_an_os_refusal(exc, failure="X", rerun="theurian x", as_json=True)

    remedy = json.loads(capsys.readouterr().err)["remedy"]
    assert _ls_arguments(remedy) == [[str(plist.parent)]]


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
@pytest.mark.parametrize("command", ["setup", "doctor", "uninstall"])
def test_a_working_directory_the_os_cannot_report_gets_a_cd_cure_not_doctor(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """``os.getcwd()`` raises with no filename, and `theurian doctor` shares that probe."""
    above = sandbox / "above"
    (above / "below").mkdir(parents=True)
    monkeypatch.chdir(above / "below")

    with _unsearchable(above):
        document = _refused(command)

    assert re.search(r"`cd` to a directory you can read", document["remedy"])
    assert "once the cause is resolved" not in document["remedy"]


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_a_report_refusal_carries_no_path_and_points_to_the_unredacted_doctor(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``doctor --report`` is shared with others; a client's repository path must not leave it."""
    home = sandbox / "home"
    project = home / "clients" / "northwind-acquisition" / "api"
    project.mkdir(parents=True)
    sealed = home / "sealed-ZQ"
    sealed.mkdir()
    (project / ".git").symlink_to(sealed / "x")
    monkeypatch.chdir(project)

    with _unsearchable(sealed):
        result = CliRunner().invoke(
            app, ["doctor", "--report", "--json", "--port", "7420"], catch_exceptions=False
        )

    everything = result.stdout + result.stderr
    assert result.exit_code == 1
    assert str(home) not in everything
    assert "northwind" not in everything
    assert "Run `theurian doctor` without `--report`" in json.loads(result.stderr)["remedy"]


def test_a_path_with_shell_syntax_is_one_argument_in_every_command_the_remedy_prints(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remedy is pasted into a shell; a crafted directory name must not become a command."""
    evil = sandbox / "x;touch PWNED $(id)"
    evil.mkdir()
    (evil / ".git").symlink_to(evil / ".git")
    monkeypatch.chdir(evil)

    document = _refused("setup")

    mentioning = [
        shlex.split(c) for c in re.findall(r"`([^`]*)`", document["remedy"]) if "PWNED" in c
    ]
    assert mentioning
    for argv in mentioning:
        assert [a for a in argv if "PWNED" in a] == [str(evil.resolve())]


def test_uninstall_refuses_a_claude_config_it_cannot_read_before_the_service_is_unregistered(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A real (non-dry-run) uninstall that cannot read the config must change nothing.

    The fake manager records ``uninstall``; ``launchctl`` and ``systemctl`` resolve
    to recorders (the only entries on ``PATH``), so no real manager is reachable.
    """
    stubs = tmp_path_factory.mktemp("recording-managers")
    log = stubs / "calls"
    for name in ("launchctl", "systemctl"):
        stub = stubs / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 1\n')
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stubs))
    fake = FakeService()
    monkeypatch.setattr(setup_commands, "detect_manager", lambda **_: fake)
    config = sandbox / "home" / ".claude.json"
    config.symlink_to(config)

    result = CliRunner().invoke(
        app, ["uninstall", "--port", "7420", "--json"], catch_exceptions=False
    )

    assert result.exit_code == 1
    assert "Traceback" not in result.stderr
    assert fake.uninstalled is False
    assert not log.exists()


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_a_service_probe_that_stats_a_linked_plist_is_refused_as_a_link(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``_service_status`` face: the plist linked into a directory that cannot be searched."""
    home = sandbox / "home"
    plist = home / "Library" / "LaunchAgents" / "dev.theurian.daemon.plist"
    plist.parent.mkdir(parents=True)
    sealed = sandbox / "sealed-ZQ"
    sealed.mkdir()
    plist.symlink_to(sealed / "TARGETMARK")

    class _Statting(FakeService):
        @override
        async def status(self) -> Any:
            plist.stat()

    monkeypatch.setattr("theurian.infrastructure.services.detect_manager", lambda **_: _Statting())
    monkeypatch.setattr("theurian.daemon.instance.probe_health", lambda **_: None)

    with _unsearchable(sealed):
        result = CliRunner().invoke(app, ["daemon", "status", "--port", "7420", "--json"])

    document = json.loads(result.stderr)
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "is a link" in document["remedy"]
    assert _ls_arguments(document["remedy"]) == [[str(plist)]]
    assert "TARGETMARK" not in json.dumps(document)


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="root is never refused by a mode")
def test_uninstall_names_a_refusing_ancestor_link_as_spelled_never_its_target(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A home below a link into a sealed directory: the link is the component the user can fix.

    Before #1263 round two the walk stopped at the link's parent and named
    ``lnk/home``; the target is text the link's author chose.
    """
    locked = sandbox / "sealed-ZQ"
    (locked / "TARGETMARK" / "home").mkdir(parents=True)
    (locked / "TARGETMARK" / "home" / ".claude.json").write_text("{}")
    link = sandbox / "lnk"
    link.symlink_to(locked / "TARGETMARK")
    monkeypatch.setenv("HOME", str(link / "home"))

    with _unsearchable(locked):
        document = _refused("uninstall")

    assert "is a link" in document["remedy"]
    assert "on the way to it" in document["remedy"]
    assert _ls_arguments(document["remedy"]) == [[str(link)]]
    assert "sealed-ZQ" not in json.dumps(document)
    assert "TARGETMARK" not in json.dumps(document)


def test_uninstall_gives_the_doctor_cure_for_a_config_read_error_that_names_no_file(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EIO carries no filename; blaming the working directory sends the user to `cd` for nothing.

    ``installed_entry()`` sits outside the ``build_context`` handler that owns the
    `cd` cure, and the refusal precedes any service call (the fake refuses all).
    """
    config = sandbox / "home" / ".claude.json"
    config.write_text("{}")
    real_read_text = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == config:
            raise OSError(errno.EIO, "Input/output error")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    document = _refused("uninstall")

    assert "theurian doctor" in document["remedy"]
    assert "directory you ran it in" not in document["remedy"]
    assert "`cd`" not in document["remedy"]


def _refusing_is_dir(refused: Path) -> Any:
    real_is_dir = existence.is_dir

    def is_dir(path: Path) -> bool:
        if path == refused:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_is_dir(path)

    return is_dir


def test_an_ancestor_the_os_refuses_to_classify_is_named_as_a_search_cure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a link, but ``is_dir`` raises: the walk names it, not the parent the leaf sits in."""
    ancestor = tmp_path / "A"
    (ancestor / "x").mkdir(parents=True)
    monkeypatch.setattr("theurian.cli.commands.is_dir", _refusing_is_dir(ancestor))

    remedy = commands._refused_component(ancestor / "x" / "file")

    assert _ls_arguments(remedy) == [[str(ancestor)]]
    assert "is a link" not in remedy


def test_an_ancestor_whose_classification_and_lstat_both_fail_is_named_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk runs on an error path; a second ``OSError`` must not replace the refusal."""
    ancestor = tmp_path / "A"
    (ancestor / "x").mkdir(parents=True)
    monkeypatch.setattr("theurian.cli.commands.is_dir", _refusing_is_dir(ancestor))
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == ancestor:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("theurian.cli.commands.os.lstat", lstat)

    remedy = commands._refused_component(ancestor / "x" / "file")

    assert _ls_arguments(remedy) == [[str(ancestor)]]


def test_a_redacted_refusal_with_no_path_points_to_the_cause_not_a_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``doctor --report`` text must not promise a path the error never carried."""
    with pytest.raises(typer.Exit):
        commands._fail_an_os_refusal(
            OSError(errno.EIO, "Input/output error"),
            failure="X",
            rerun="theurian x",
            as_json=True,
            redact=True,
        )

    remedy = json.loads(capsys.readouterr().err)["remedy"]
    assert "to see the cause;" in remedy
    assert "which path" not in remedy
