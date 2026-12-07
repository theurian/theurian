"""`serve` owns the root log handler before mcp can install Rich on it (#1128).

Rich renders a line in time quadratic in its length, and opentelemetry logs a
caller's whole oversized `_meta.baggage` at WARNING.
"""

from __future__ import annotations

import inspect
import logging
import logging.config
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from mcp.server import MCPServer
from rich.logging import RichHandler

from theurian.application.authorization import AuthorizationGrant
from theurian.application.project_service import ProjectRegistry
from theurian.daemon import runner
from theurian.daemon.instance import InstanceCheck, InstanceLock, StartDecision

pytestmark = pytest.mark.integration


@contextmanager
def _shipped_root_logger() -> Iterator[logging.Logger]:
    """An empty root logger, as `theurian daemon start` meets it.

    Entered in the test body, not a fixture: pytest re-adds its capture handlers
    at the start of the call phase, so the empty root `theurian daemon start`
    meets would never be reproduced.

    Also restores the loggers uvicorn's `dictConfig` touches (`Config(...)` runs
    it), which would otherwise keep handlers bound to a closed capture stream.
    """
    root = logging.getLogger()
    names = ["", "uvicorn.asgi", *uvicorn.config.LOGGING_CONFIG.get("loggers", {})]
    saved = [
        (lg, lg.handlers[:], lg.level, lg.propagate, lg.disabled)
        for lg in map(logging.getLogger, names)
    ]
    others = [
        (lg, lg.disabled)
        for lg in logging.root.manager.loggerDict.values()
        if isinstance(lg, logging.Logger)
    ]
    root.handlers.clear()
    try:
        yield root
    finally:
        for lg, handlers, level, propagate, disabled in saved:
            lg.handlers[:] = handlers
            lg.setLevel(level)
            lg.propagate = propagate
            lg.disabled = disabled
        for lg, disabled in others:
            lg.disabled = disabled


def _serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run: Callable[..., None]
) -> list[logging.Handler]:
    """Run `serve` with no port bound; return root's handlers as `build_server` met them."""
    at_build: list[logging.Handler] = []
    real_build_server = runner.build_server

    def _build_server(registry: ProjectRegistry, grant: AuthorizationGrant | None) -> MCPServer:
        at_build.extend(logging.getLogger().handlers)
        return real_build_server(registry, grant)

    check = InstanceCheck(StartDecision.START, "test")
    lock = InstanceLock(tmp_path / "daemon.lock")
    monkeypatch.setattr(runner, "prepare", lambda *_args: (check, lock, tmp_path))
    monkeypatch.setattr(runner, "build_server", _build_server)
    monkeypatch.setattr("theurian.daemon.runner.uvicorn.run", run)
    runner.serve(tmp_path)
    return at_build


def test_serve_keeps_rich_off_the_root_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shipped_root_logger() as root:
        at_build = _serve(monkeypatch, tmp_path, lambda *_args, **_kwargs: None)
        after, level = root.handlers[:], root.level

    assert not [h for h in after if isinstance(h, RichHandler)], after
    assert at_build, "root had no handler when build_server ran, so mcp's basicConfig owns it"
    mcp_default = inspect.signature(MCPServer.__init__).parameters["log_level"].default
    assert level == logging.getLevelNamesMapping()[mcp_default]


def test_a_warning_after_build_server_still_reaches_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def _run(*_args: Any, **_kwargs: Any) -> None:
        uvicorn.Config(*_args, **_kwargs)  # runs uvicorn's dictConfig, binds nothing
        logging.getLogger("opentelemetry.baggage.propagation").warning("dropped %s", "x" * 10)

    # dictConfig first closes every handler in the process, pytest's `--log-file`
    # included, and nothing reopens them. Private, but stable from 3.2 to 3.14.
    monkeypatch.setattr(logging.config, "_clearExistingHandlers", lambda: None)
    with _shipped_root_logger():
        _serve(monkeypatch, tmp_path, _run)

    assert "WARNING opentelemetry.baggage.propagation: dropped xxxxxxxxxx" in capfd.readouterr().err
