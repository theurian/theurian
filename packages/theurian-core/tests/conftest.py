"""Test configuration.

Puts this directory on ``sys.path`` so ``fakes`` is importable as a top-level
package. The suite runs under ``--import-mode=importlib``, which does not add
test directories to the path automatically.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from theurian.infrastructure.git import environment

_TESTS_ROOT = Path(__file__).parent
if str(_TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_TESTS_ROOT))


@pytest.fixture(params=["git_honours_no_lazy_fetch", "git_below_2_45"])
def lazy_fetch_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a partial-clone case as git 2.45+ behaves, then as an older git does (#981)."""
    from git_isolation_fixtures import git_version

    major, minor = git_version()
    if request.param == "git_honours_no_lazy_fetch" and (major, minor) < (2, 45):
        pytest.skip(
            f"git {major}.{minor} is below 2.45, where honouring GIT_NO_LAZY_FETCH is not assumed"
        )
    if request.param == "git_below_2_45":
        # child_environment reads the forced set at call time; simulates a git that ignores the key.
        forced = {k: v for k, v in environment._FORCED.items() if k != "GIT_NO_LAZY_FETCH"}
        monkeypatch.setattr(environment, "_FORCED", forced)
    return str(request.param)


SERVICE_MANAGERS = ("launchctl", "systemctl")


@pytest.fixture(scope="session", autouse=True)
def service_manager_stubs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Resolve launchctl/systemctl to refusing stubs for the session (#1184).

    Under a mutant of the not-installed guard, tests restarted the resident dogfood
    daemon through a real launchctl, from a child process a per-test fake cannot
    reach; a child inheriting os.environ resolves the stubs too. Only programs found
    on the starting PATH are stubbed, and the stub exits 1, not the 127 that
    ``SystemdUserManager.is_supported`` reads as absent, so its answers are as before.
    """
    stub_dir = tmp_path_factory.mktemp("service-manager-stubs")
    for name in SERVICE_MANAGERS:
        if shutil.which(name) is None:
            continue
        stub = stub_dir / name
        stub.write_text(
            "#!/bin/sh\necho 'theurian #1184: the test suite refuses real service managers' >&2\nexit 1\n"
        )
        stub.chmod(0o755)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        yield stub_dir
