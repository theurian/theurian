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
import errno
import json
import os
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest
from setup_migrations import state_hash_from_the_loader, unchecked_migrations

from theurian.application.setup_context import SetupContext
from theurian.application.setup_service import SetupRequest, SetupService
from theurian.application.setup_steps import apply_token
from theurian.daemon.runner import ensure_token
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


@contextmanager
def _mode(path: Path, mode: int) -> Iterator[None]:
    original = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(original)


def _setup_context(tmp_path: Path) -> SetupContext:
    home = tmp_path / "home"
    data = tmp_path / "data"
    return SetupContext(
        home=home,
        data_dir=data,
        port=7420,
        project_root=None,
        connection=ConnectionSpec(port=7420),
        mcp_config=ClaudeCodeMcpConfig(home=home, runner=_NoCommandRunner()),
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
    """``set`` refuses this link as a link; a bare ``ELOOP`` from ``get`` carries no cure."""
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


@contextmanager
def _unstatable_config(tmp_path: Path, shape: str) -> Iterator[tuple[ClaudeCodeMcpConfig, int]]:
    home = tmp_path / (_OVER_LONG if shape == "over-long-home" else "home")
    config = ClaudeCodeMcpConfig(home=home, runner=_NoCommandRunner())
    if shape == "over-long-home":
        yield config, errno.ENAMETOOLONG
        return
    home.mkdir()
    if shape == "leaf-self-loop":
        config.path.symlink_to(config.path.name)
        yield config, errno.ELOOP
        return
    config.path.write_text('{"mcpServers": {}}', encoding="utf-8")
    with _mode(home, 0o000):
        yield config, errno.EACCES


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("home-000", marks=_NEEDS_MODES),
        "over-long-home",
        pytest.param("leaf-self-loop", marks=_NEEDS_SYMLINKS),
    ],
)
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


@_NEEDS_MODES
def test_an_unreadable_claude_config_reads_as_no_servers_not_a_traceback(tmp_path: Path) -> None:
    """``SetupService.run`` calls ``serena_detected`` outside any handler, in every report."""
    context = _setup_context(tmp_path)
    context.home.mkdir()
    (context.home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"serena": {}}}), encoding="utf-8"
    )

    with _mode(context.home, 0o000):
        report = SetupService(context, steps=()).run(SetupRequest(dry_run=True))

    published = report.to_json()
    assert (published["state"], published["serenaDetected"]) == ("plan-built", False)
