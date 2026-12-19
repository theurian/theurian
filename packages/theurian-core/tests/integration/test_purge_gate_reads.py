"""The withdrawal purge's provenance gate must not read a fault as "not built here" (#1244).

`_purge_withdrawal` skips the purge, benignly, for a source build this install did not
record. `BuildProvenance._load` answers `{}` for an unreadable file too, so one transient
EIO read as "not built here": the purge was skipped, the pointer stayed untainted, and
once the fault cleared the serve path published the build still holding the withdrawn row
(T-17a's channel). A fault ends the purge failed and taints the pointer; only a readable
record that lacks the build is benign.
"""

from __future__ import annotations

import errno
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.append(str(Path(__file__).parent))

from test_withdrawal_purge import (
    BUILD_ID,
    EVERY_SENSITIVITY,
    PROJECT,
    _deprecated_candidates,
    _paths,
    _publish_source,
)

from theurian.application import project_service
from theurian.application.project_service import (
    BuildProvenance,
    ProjectPaths,
    read_active_index_pointer,
)
from theurian.application.withdrawal_purge import (
    PURGE_FAILED_REMEDY,
    PURGE_FAILED_UNTAINTED_REMEDY,
    WithdrawalPurge,
)
from theurian.cli.commands import _purge_withdrawal
from theurian.infrastructure.determinism import UlidGenerator
from theurian.mcp.search import Fallback, _published_index

pytestmark = pytest.mark.integration


def _purge(
    provenance: BuildProvenance, paths: ProjectPaths, withdrawn: list[str]
) -> WithdrawalPurge:
    context = SimpleNamespace(paths=paths, ids=UlidGenerator())
    return _purge_withdrawal(context, _deprecated_candidates(withdrawn), provenance, as_json=False)  # type: ignore[arg-type]


def _setup(tmp_path: Path) -> tuple[ProjectPaths, list[str], BuildProvenance]:
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    provenance = BuildProvenance(path=tmp_path / "data" / "provenance.json")
    provenance.path.parent.mkdir()
    provenance.record_index(paths.root, BUILD_ID)
    assert provenance.has_index(paths.root, BUILD_ID)
    return paths, withdrawn, provenance


def _eio_on_the_provenance_file(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Every access to `path` faults, through the probe and the read alike."""
    real_exists, real_read_text = project_service.exists, Path.read_text  # type: ignore[attr-defined]

    def exists(p: Any, *a: Any, **k: Any) -> bool:
        if Path(p) == path:
            raise OSError(errno.EIO, "Input/output error", str(p))
        return real_exists(p, *a, **k)

    def read_text(self: Path, *a: Any, **k: Any) -> str:
        if self == path:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(project_service, "exists", exists)
    monkeypatch.setattr(Path, "read_text", read_text)


def test_a_fault_on_the_gates_provenance_read_fails_the_purge_and_taints_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: RED before the fix, GREEN after. A fault is not the benign "not built here"."""
    paths, withdrawn, provenance = _setup(tmp_path)

    with monkeypatch.context() as faulted:
        _eio_on_the_provenance_file(faulted, provenance.path)
        outcome = _purge(provenance, paths, withdrawn)

    assert outcome.failed is True, outcome
    assert outcome.reason == "purge-failed: unreadable-provenance"
    assert outcome.remedy == PURGE_FAILED_REMEDY
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["purgeFailed"] is True
    served = _published_index(
        paths,
        project_id=PROJECT,
        include_unapproved=False,
        visible_sensitivities=EVERY_SENSITIVITY,
        provenance=provenance,
    )
    assert isinstance(served, Fallback)
    assert served.reason == "index-purge-failed"


def test_a_refused_taint_after_a_provenance_fault_reports_the_untainted_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1b: RED before the fix, GREEN after. A refused taint reports the untainted remedy."""
    paths, withdrawn, provenance = _setup(tmp_path)
    real_write = project_service.write_active_index_pointer

    def refuse_the_taint(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("purge_failed"):
            raise OSError(errno.EACCES, "Permission denied")
        real_write(*args, **kwargs)

    with monkeypatch.context() as faulted:
        _eio_on_the_provenance_file(faulted, provenance.path)
        faulted.setattr(project_service, "write_active_index_pointer", refuse_the_taint)
        outcome = _purge(provenance, paths, withdrawn)

    assert outcome.failed is True, outcome
    assert outcome.remedy == PURGE_FAILED_UNTAINTED_REMEDY
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert not payload.get("purgeFailed")


def test_a_readable_provenance_without_the_source_build_stays_the_benign_skip(
    tmp_path: Path,
) -> None:
    """AC-3: a readable record lacking the build stays the benign skip."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    provenance = BuildProvenance(path=tmp_path / "data" / "provenance.json")
    provenance.path.parent.mkdir()
    provenance.record_index(paths.root, "01K1OTHERAA01234567890ABCDE")
    assert provenance.path.is_file()

    outcome = _purge(provenance, paths, withdrawn)

    assert outcome.failed is False
    assert outcome.published is False
    assert outcome.reason == "untrusted-source-index"
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert not payload.get("purgeFailed")
