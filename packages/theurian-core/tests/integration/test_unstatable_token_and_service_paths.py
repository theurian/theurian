"""A path the OS will not stat is not read as absent (#1042, ADR-0011, SEC-18).

On CPython 3.14 ``Path.exists``/``is_file`` answer ``False`` for every
``OSError``, and each answer pinned here is acted on: ``get``'s ``None`` mints
over a stored token, ``NOT_INSTALLED`` plans an install, ``""`` means "already
matches" and publishes the step as satisfied, and ``back_up``'s ``None`` says
there is no config yet; ``install`` runs its removal unless ``back_up`` raises
(``mcp_config.py``).

The adapters get a runner that fails the test on any command, so no
``launchctl``, ``systemctl`` or ``claude`` is ever asked for.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import json
import os
import signal
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final, cast, override

import pytest
from setup_migrations import state_hash_from_the_loader, unchecked_migrations

from theurian.application.setup_context import SetupContext
from theurian.application.setup_service import SetupRequest, SetupService
from theurian.application.setup_steps import (
    Step,
    apply_mcp_connection,
    apply_token,
    probe_mcp_connection,
)
from theurian.daemon.runner import ensure_token
from theurian.domain.setup import StepId
from theurian.infrastructure.claude.mcp_config import ClaudeCodeMcpConfig, ConnectionSpec
from theurian.infrastructure.secrets.file_store import (
    TOKEN_KEY,
    FileSecretStore,
    SecretPathIsASymbolicLinkError,
)
from theurian.infrastructure.services.launchagent import LaunchAgentManager
from theurian.infrastructure.services.runner import CommandResult
from theurian.infrastructure.services.systemd_user import SystemdUserManager

pytestmark = pytest.mark.integration

_NEEDS_MODES = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="root and Windows are not refused by a mode",
)
_NEEDS_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks need privileges on Windows"
)

#: Longer than NAME_MAX (255), so a stat beneath it raises ENAMETOOLONG.
_OVER_LONG: Final = "h" * 300
_ORIGINAL: Final = "o" * 43

Manager = LaunchAgentManager | SystemdUserManager


class _NoCommandRunner:
    def run(
        self,
        args: Sequence[str],
        *,
        timeout: float = 20.0,  # noqa: ARG002 - part of the CommandRunner protocol
        env: Mapping[str, str] | None = None,  # noqa: ARG002
    ) -> CommandResult:
        pytest.fail(f"a command was asked for: {list(args)}")

    def which(self, executable: str) -> str | None:
        pytest.fail(f"a command was looked up: {executable}")


class _ClaudeOnPathRunner(_NoCommandRunner):
    """``claude`` is found, so the step goes on to read the config; no command runs."""

    @override
    def which(self, executable: str) -> str | None:
        return "/usr/local/bin/claude"


@contextmanager
def _mode(path: Path, mode: int) -> Iterator[None]:
    original = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(original)


def _setup_context(tmp_path: Path, home: Path | None = None) -> SetupContext:
    home = home or tmp_path / "home"
    data = tmp_path / "data"
    return SetupContext(
        home=home,
        data_dir=data,
        port=7420,
        project_root=None,
        connection=ConnectionSpec(port=7420),
        mcp_config=ClaudeCodeMcpConfig(home=home, runner=_ClaudeOnPathRunner()),
        secrets=FileSecretStore(data),
        health=lambda: None,
        service=None,
        executable="",
        check_migrations=unchecked_migrations,
        current_state_hash=state_hash_from_the_loader,
    )


# -- The token store ---------------------------------------------------------


@contextmanager
def _unstatable_token(tmp_path: Path, shape: str) -> Iterator[tuple[Path, int]]:
    """A data directory whose token cannot be stat'ed, and the errno that says why."""
    if shape == "over-long-data-dir":
        yield tmp_path / _OVER_LONG, errno.ENAMETOOLONG
        return
    data = tmp_path / "data"
    asyncio.run(FileSecretStore(data).set(TOKEN_KEY, _ORIGINAL))
    with _mode(data / "auth", 0o000 if shape == "auth-000" else 0o600):
        yield data, errno.EACCES


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("auth-000", marks=_NEEDS_MODES),
        pytest.param("auth-0600", marks=_NEEDS_MODES),
        "over-long-data-dir",
    ],
)
def test_a_token_the_os_will_not_stat_is_not_read_as_no_token(tmp_path: Path, shape: str) -> None:
    """``None`` is "no secret yet", the answer both minting routes mint on."""
    with _unstatable_token(tmp_path, shape) as (data, expected), pytest.raises(OSError) as raised:
        asyncio.run(FileSecretStore(data).get(TOKEN_KEY))

    assert raised.value.errno == expected


def _ensure_token(tmp_path: Path) -> str:
    return asyncio.run(ensure_token(tmp_path / "data"))


def _apply_token(tmp_path: Path) -> None:
    apply_token(_setup_context(tmp_path))


#: The calls minting on ``get``'s answer. Key: a ``generate_token()`` call
#: preceded by a ``get(TOKEN_KEY)`` test. `git grep -n "generate_token()" --
#: packages/theurian-core/src` at 2e638ad1 (2026-12-16) found these two, `auth
#: rotate` (reads nothing) and the definition.
_MINTING_ROUTES: Final[dict[str, Callable[[Path], object]]] = {
    "ensure_token": _ensure_token,
    "apply_token": _apply_token,
}


@_NEEDS_MODES
@pytest.mark.parametrize("mode", [0o000, 0o600], ids=["auth-000", "auth-0600"])
@pytest.mark.parametrize("route", sorted(_MINTING_ROUTES))
def test_an_unsearchable_token_directory_is_never_re_minted(
    tmp_path: Path, route: str, mode: int
) -> None:
    """ADR-0011: an existing token is never regenerated -- that breaks every client at once.

    ``FileSecretStore.set`` also re-tightens ``auth/`` to ``0700``, so the mode is
    the second witness that nothing was written.
    """
    auth = tmp_path / "data" / "auth"
    asyncio.run(FileSecretStore(tmp_path / "data").set(TOKEN_KEY, _ORIGINAL))

    raised: int | None = None
    with _mode(auth, mode):
        try:
            _MINTING_ROUTES[route](tmp_path)
        except OSError as exc:
            raised = exc.errno
        mode_after = stat.S_IMODE(auth.stat().st_mode)

    unchanged = (auth / TOKEN_KEY).read_text(encoding="utf-8") == _ORIGINAL
    assert unchanged, f"{route} replaced the stored token"
    assert oct(mode_after) == oct(mode)
    assert raised == errno.EACCES


@_NEEDS_SYMLINKS
def test_a_looping_link_at_the_token_name_is_refused_as_a_link(tmp_path: Path) -> None:
    """``set`` refuses this link as a link; ``get`` refuses it the same way.

    At 39425e32 ``get`` raised a bare ``ELOOP`` here, which names no cure.
    """
    auth = tmp_path / "auth"
    auth.mkdir(mode=0o700)
    (auth / TOKEN_KEY).symlink_to(TOKEN_KEY)

    with pytest.raises(SecretPathIsASymbolicLinkError):
        asyncio.run(FileSecretStore(tmp_path).get(TOKEN_KEY))


@_NEEDS_SYMLINKS
def test_a_dangling_link_at_the_token_name_is_no_token(tmp_path: Path) -> None:
    """Nothing was stored and nothing is read, so absent; ``set``'s open refuses the link."""
    auth = tmp_path / "auth"
    auth.mkdir(mode=0o700)
    (auth / TOKEN_KEY).symlink_to("nowhere")

    assert asyncio.run(FileSecretStore(tmp_path).get(TOKEN_KEY)) is None


@contextmanager
def _leaf_link(tmp_path: Path, shape: str) -> Iterator[tuple[Path, Path]]:
    """A data directory whose token name is a link to a target the OS will not stat.

    Yields the data directory and the link's target as stored.
    """
    data = tmp_path / "data"
    auth = data / "auth"
    auth.mkdir(parents=True, mode=0o700)
    if shape == "over-long-target":
        target = tmp_path / _OVER_LONG / "t"
        (auth / TOKEN_KEY).symlink_to(target)
        yield data, target
        return
    locked = tmp_path / "locked"
    locked.mkdir()
    target = locked / "t"
    target.write_text(_ORIGINAL, encoding="utf-8")
    (auth / TOKEN_KEY).symlink_to(target)
    with _mode(locked, 0o000):
        yield data, target


_LEAF_LINK_SHAPES: Final = (
    pytest.param("target-under-000-dir", marks=[_NEEDS_MODES, _NEEDS_SYMLINKS]),
    pytest.param("over-long-target", marks=_NEEDS_SYMLINKS),
)


@pytest.mark.parametrize("route", ["get", "ensure_token"])
@pytest.mark.parametrize("shape", _LEAF_LINK_SHAPES)
def test_a_link_at_the_token_name_the_os_cannot_follow_is_refused_as_a_link_and_not_minted_over(
    tmp_path: Path, shape: str, route: str
) -> None:
    """ADR-0011: a link at the token's name is refused as a link, whatever its target raises.

    At 740c13cd both routes raised the target's bare ``EACCES`` or
    ``ENAMETOOLONG``, which names no cure; ``ensure_token`` minting here would
    replace a token the operator may have placed on purpose.
    """
    with _leaf_link(tmp_path, shape) as (data, target):
        if route == "get":
            call: Callable[[], object] = lambda: asyncio.run(FileSecretStore(data).get(TOKEN_KEY))  # noqa: E731
        else:
            call = lambda: asyncio.run(ensure_token(data))  # noqa: E731
        with pytest.raises(SecretPathIsASymbolicLinkError):
            call()

    link = data / "auth" / TOKEN_KEY
    assert link.is_symlink()
    assert link.readlink() == target


# -- The service definitions -------------------------------------------------


def _definition(manager: Manager) -> Path:
    return manager.plist_path if isinstance(manager, LaunchAgentManager) else manager.unit_path


@contextmanager
def _unstatable_definition(tmp_path: Path, kind: str, shape: str) -> Iterator[tuple[Manager, int]]:
    """An adapter whose definition path cannot be stat'ed, and the errno a stat raises."""
    home = tmp_path / (_OVER_LONG if shape == "over-long-home" else "home")
    make = LaunchAgentManager if kind == "launchagent" else SystemdUserManager
    manager: Manager = make(executable="/x/theurian", home=home, runner=_NoCommandRunner())
    if shape == "over-long-home":
        yield manager, errno.ENAMETOOLONG
        return
    if shape == "prefix-self-loop":
        home.symlink_to(home.name)
        yield manager, errno.ELOOP
        return
    definition = _definition(manager)
    definition.parent.mkdir(parents=True)
    if shape == "leaf-self-loop":
        definition.symlink_to(definition.name)
        yield manager, errno.ELOOP
        return
    definition.write_text("installed by someone\n", encoding="utf-8")
    with _mode(definition.parent, 0o000):
        yield manager, errno.EACCES


_KINDS: Final = ("launchagent", "systemd")
_DEFINITION_SHAPES: Final = (
    pytest.param("parent-000", marks=_NEEDS_MODES),
    "over-long-home",
    pytest.param("leaf-self-loop", marks=_NEEDS_SYMLINKS),
    pytest.param("prefix-self-loop", marks=_NEEDS_SYMLINKS),
)


@pytest.mark.parametrize("shape", _DEFINITION_SHAPES)
@pytest.mark.parametrize("kind", _KINDS)
def test_a_definition_the_os_will_not_stat_is_not_reported_not_installed(
    tmp_path: Path, kind: str, shape: str
) -> None:
    """``NOT_INSTALLED`` is what ``setup`` plans an install over."""
    with (
        _unstatable_definition(tmp_path, kind, shape) as (manager, expected),
        pytest.raises(OSError) as raised,
    ):
        asyncio.run(manager.status())

    assert raised.value.errno == expected


_COMPARISONS: Final[dict[str, Callable[[Manager], object]]] = {
    "differs_from_installed": lambda m: m.differs_from_installed(port=7420, data_directory="/d"),
    "differing_keys": lambda m: m.differing_keys(port=7420, data_directory="/d"),
}


@pytest.mark.parametrize("method", sorted(_COMPARISONS))
@pytest.mark.parametrize("shape", _DEFINITION_SHAPES)
@pytest.mark.parametrize("kind", _KINDS)
def test_a_definition_the_os_will_not_stat_is_not_reported_as_matching(
    tmp_path: Path, kind: str, shape: str, method: str
) -> None:
    """``""`` publishes the step as satisfied; an empty ``DifferingFields`` says no key differs."""
    with (
        _unstatable_definition(tmp_path, kind, shape) as (manager, expected),
        pytest.raises(OSError) as raised,
    ):
        _COMPARISONS[method](manager)

    assert raised.value.errno == expected


# -- Claude Code's config ----------------------------------------------------

#: Differs from what the step would install, and names Serena.
_CONFIG_BODY: Final = json.dumps(
    {"mcpServers": {"theurian": {"type": "http", "url": "http://elsewhere"}, "serena": {}}}
)


@contextmanager
def _unstatable_config(tmp_path: Path, shape: str) -> Iterator[tuple[ClaudeCodeMcpConfig, int]]:
    home = tmp_path / (_OVER_LONG if shape == "over-long-home" else "home")
    config = ClaudeCodeMcpConfig(home=home, runner=_NoCommandRunner())
    if shape == "over-long-home":
        yield config, errno.ENAMETOOLONG
        return
    if shape == "home-self-loop":
        home.symlink_to(home.name)
        yield config, errno.ELOOP
        return
    home.mkdir()
    if shape == "leaf-self-loop":
        config.path.symlink_to(config.path.name)
        yield config, errno.ELOOP
        return
    config.path.write_text(_CONFIG_BODY, encoding="utf-8")
    with _mode(config.path if shape == "file-000" else home, 0o000):
        yield config, errno.EACCES


_CONFIG_SHAPES: Final = (
    pytest.param("home-000", marks=_NEEDS_MODES),
    pytest.param("file-000", marks=_NEEDS_MODES),
    "over-long-home",
    pytest.param("leaf-self-loop", marks=_NEEDS_SYMLINKS),
    pytest.param("home-self-loop", marks=_NEEDS_SYMLINKS),
)


@pytest.mark.parametrize("shape", _CONFIG_SHAPES)
def test_a_config_the_os_will_not_stat_is_not_backed_up_as_absent(
    tmp_path: Path, shape: str
) -> None:
    """SEC-18: ``install`` aborts the removal on ``back_up``'s ``OSError``; ``None`` lets it run."""
    with (
        _unstatable_config(tmp_path, shape) as (config, expected),
        pytest.raises(OSError) as raised,
    ):
        config.back_up()

    assert raised.value.errno == expected


@pytest.mark.parametrize("shape", _CONFIG_SHAPES)
def test_a_config_the_os_will_not_stat_is_not_removed_as_absent(tmp_path: Path, shape: str) -> None:
    """``remove`` returned ``""`` here at 740c13cd, which reads as "nothing to remove"."""
    with (
        _unstatable_config(tmp_path, shape) as (config, expected),
        pytest.raises(OSError) as raised,
    ):
        config.remove()

    assert raised.value.errno == expected


def _mcp_connection_only(context: SetupContext) -> SetupService:
    step = Step(StepId.MCP_CONNECTION, probe_mcp_connection, apply_mcp_connection, critical=False)
    return SetupService(context, steps=(step,))


@pytest.mark.parametrize("shape", _CONFIG_SHAPES)
def test_the_mcp_connection_step_cannot_check_a_config_the_os_will_not_stat(
    tmp_path: Path, shape: str
) -> None:
    """Reading it as no entry made the step ``missing``, and the apply then ran ``claude mcp add`` unasked.

    The config here holds a ``theurian`` entry that differs from the one the
    step would write, so ``conflicting`` is the answer a readable config gives
    and ``missing`` is the answer the unexaminable one must not give.
    """
    with _unstatable_config(tmp_path, shape) as (config, _):
        context = _setup_context(tmp_path, home=config.path.parent)
        report = _mcp_connection_only(context).run(SetupRequest(dry_run=True)).to_json()

    (published,) = cast("list[dict[str, str]]", report["steps"])
    assert (published["status"], published["summary"]) == (
        "conflicting",
        "Could not check mcp-connection.",
    )


@pytest.mark.parametrize("shape", _CONFIG_SHAPES)
def test_an_unexaminable_claude_config_reports_serena_not_detected_not_a_traceback(
    tmp_path: Path, shape: str
) -> None:
    """``SetupService.run`` calls ``serena_detected`` outside any handler, in every report."""
    with _unstatable_config(tmp_path, shape) as (config, _):
        context = _setup_context(tmp_path, home=config.path.parent)
        report = SetupService(context, steps=()).run(SetupRequest(dry_run=True)).to_json()

    assert (report["state"], report["serenaDetected"]) == ("plan-built", False)


class _RecordingRunner(_ClaudeOnPathRunner):
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    @override
    def run(
        self,
        args: Sequence[str],
        *,
        timeout: float = 20.0,  # noqa: ARG002
        env: Mapping[str, str] | None = None,  # noqa: ARG002
    ) -> CommandResult:
        self.commands.append(list(args))
        return CommandResult(exit_code=0, stdout="", stderr="")


@pytest.mark.parametrize("shape", _CONFIG_SHAPES)
def test_a_real_run_over_an_unexaminable_claude_config_awaits_consent_and_asks_claude_nothing(
    tmp_path: Path, shape: str
) -> None:
    """At 2f4b6b69 a 0o000 config file read as no entry: the run was ``degraded`` and ran ``claude mcp add``.

    The consent gate only holds if an unreadable config is ``conflicting``, not ``missing``.
    """
    runner = _RecordingRunner()
    with _unstatable_config(tmp_path, shape) as (config, _):
        context = _setup_context(tmp_path, home=config.path.parent)
        context = dataclasses.replace(
            context, mcp_config=ClaudeCodeMcpConfig(home=config.path.parent, runner=runner)
        )
        report = _mcp_connection_only(context).run(SetupRequest()).to_json()

    assert (report["state"], runner.commands) == ("awaiting-consent", [])


class _Blocked(BaseException):
    """Raised by the alarm: the read waited on a named pipe.

    Not an ``OSError``, so no ``except OSError`` in the code under test swallows it.
    """


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes and SIGALRM")
def test_a_named_pipe_at_the_config_name_is_never_opened(tmp_path: Path) -> None:
    """An open of a FIFO waits for a writer, which hangs ``setup`` on a planted pipe.

    The wait is cut by a ``BaseException`` from ``SIGALRM``: ``TimeoutError`` is
    an ``OSError`` and ``_servers`` would read it as an empty config.
    """
    home = tmp_path / "home"
    home.mkdir()
    config = ClaudeCodeMcpConfig(home=home, runner=_NoCommandRunner())
    os.mkfifo(config.path)

    def _alarm(_signum: int, _frame: object) -> None:
        raise _Blocked

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(5)
    try:
        servers = config._servers()
        detected = config.serena_detected()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    assert (servers, detected) == ({}, False)
