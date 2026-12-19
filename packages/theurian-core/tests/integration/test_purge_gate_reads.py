"""The withdrawal purge's provenance gate must not read a fault as "not built here" (#1244).

`_purge_withdrawal` skips the purge, benignly, for a source build this install did not
record. `BuildProvenance._load` answers `{}` for an unreadable file too, so one transient
EIO read as "not built here": the purge was skipped, the pointer stayed untainted, and
once the fault cleared the serve path published the build still holding the withdrawn row
(T-17a's channel). A fault ends the purge failed and taints the pointer; only a readable
record that lacks the build is benign.
"""

from __future__ import annotations

import contextlib
import errno
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.append(str(Path(__file__).parent))

from git_harness import commit_migrations
from test_state_provenance import (
    LAUNDER_LEAK,
    PROJECT_ID,
    _at,
    _call,
    _git,
    _register,
    _seed_launder_repo,
    _serialise,
    runner,
)
from test_withdrawal_purge import (
    BUILD_ID,
    EVERY_SENSITIVITY,
    PROJECT,
    _deprecated_candidates,
    _paths,
    _publish_source,
)

from theurian.application import project_service, withdrawal_purge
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
from theurian.cli import commands
from theurian.cli.commands import _purge_withdrawal
from theurian.cli.main import app
from theurian.infrastructure.determinism import UlidGenerator
from theurian.mcp.search import INDEX_POINTER_INVALID, Fallback, _published_index
from theurian.security.regular_file import read_text_from_a_regular_file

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


def test_a_fault_on_the_gates_pointer_read_alone_does_not_launder_a_doctored_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2 (#1242): RED before the fix, GREEN after.

    A fault on the gate's pointer read alone, read as "no pointer", skipped the provenance
    gate; the use case's second read then succeeded and purged a committed, doctored index,
    and `migrate apply` recorded the copy as built here. The control, no fault, is
    test_state_provenance.py::test_migrate_apply_does_not_launder_a_doctored_index_via_withdrawal_purge.
    """
    author = tmp_path / "author" / "demo"
    _seed_launder_repo(author)
    victim = tmp_path / "victim" / "demo"
    _git(tmp_path, "clone", "-q", str(author), str(victim))
    data = tmp_path / "victim-data"
    registry = _register(victim, data)
    provenance = BuildProvenance.default(data)

    def recorded_index_builds() -> dict[str, bool | None]:
        state = victim / ".theurian/state"
        builds = [
            p.stem.removeprefix("theurian-index-") for p in state.glob("theurian-index-*.sqlite")
        ]
        return {build: provenance.index_build_recorded(victim, build) for build in builds}

    before = recorded_index_builds()
    assert before and not any(before.values()), "the clone carries only unprovenanced indexes"
    real_purge, real_read = commands._purge_withdrawal, read_text_from_a_regular_file
    reads_in_the_gate: list[Path] = []

    def purge_with_a_fault_on_its_first_read(*args: Any, **kwargs: Any) -> WithdrawalPurge:
        def read(path: Path, *a: Any, **k: Any) -> str:
            reads_in_the_gate.append(path)
            if len(reads_in_the_gate) == 1:
                raise OSError(errno.EIO, "Input/output error", str(path))
            return real_read(path, *a, **k)

        with monkeypatch.context() as faulted:
            faulted.setattr(project_service, "read_text_from_a_regular_file", read)
            return real_purge(*args, **kwargs)

    monkeypatch.setattr(commands, "_purge_withdrawal", purge_with_a_fault_on_its_first_read)

    with _at(victim, data):
        commit_migrations()
        applied = runner.invoke(app, ["migrate", "apply", "--json"], catch_exceptions=False)

    assert applied.exit_code == 0, applied.output
    assert reads_in_the_gate, "the fault never fired: the gate's read was not reached"
    assert reads_in_the_gate[0].name == "active-index.json", reads_in_the_gate
    purge = json.loads(applied.output)["indexPurge"]
    assert purge["published"] is False, purge
    assert purge["failed"] is True, purge
    assert purge["reason"] == "purge-failed: unreadable-pointer", purge
    assert purge["remedy"] == PURGE_FAILED_UNTAINTED_REMEDY, purge
    assert purge["indexBuildId"] is None, purge
    assert recorded_index_builds() == before
    search = _call(
        registry, "knowledge.search", projectId=PROJECT_ID, query="signed bearer token gateway"
    )
    assert LAUNDER_LEAK not in _serialise(search), search


def test_while_the_pointer_read_still_faults_the_serve_path_answers_a_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WatchDog C-1 (#1242): the untainted pointer is not served while the fault lasts.

    The outcome asserts hold through either pointer read, so they do not attribute the
    failed purge to the gate alone. The pointer stays untainted, so the build still
    holding the withdrawn row is not marked. The claim is only that the serve path's
    own pointer read faults the same way while the same EIO is active and answers
    `index-pointer-invalid`, serving from the canonical store. Scope: once the fault
    clears the stale build is served again (the control below); that is T-17a
    residual 2's transient-fault-at-the-pointer-read case, which the failed purge
    reports with the untainted remedy.
    """
    paths, withdrawn, provenance = _setup(tmp_path)
    real_read = read_text_from_a_regular_file

    def read(path: Path, *a: Any, **k: Any) -> str:
        if path.name == "active-index.json":
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real_read(path, *a, **k)

    def serve() -> object:
        return _published_index(
            paths,
            project_id=PROJECT,
            include_unapproved=False,
            visible_sensitivities=EVERY_SENSITIVITY,
            provenance=provenance,
        )

    with monkeypatch.context() as faulted:
        faulted.setattr(project_service, "read_text_from_a_regular_file", read)
        outcome = _purge(provenance, paths, withdrawn)
        served_during = serve()

    assert outcome.failed is True, outcome
    assert outcome.reason == "purge-failed: unreadable-pointer"
    assert outcome.remedy == PURGE_FAILED_UNTAINTED_REMEDY
    assert isinstance(served_during, Fallback), served_during
    assert served_during.reason == INDEX_POINTER_INVALID
    assert not isinstance(serve(), Fallback), "the control: the fault cleared, the build serves"


PROVENANCE_BODIES = {
    "not-json": b"{not json",
    "not-an-object": b"[]",
    "not-utf8": b"\xff\xfe{",
    "empty": b"",
}


@pytest.mark.parametrize("body", PROVENANCE_BODIES.values(), ids=PROVENANCE_BODIES)
def test_a_provenance_file_that_does_not_parse_fails_the_purge_and_taints_the_pointer(
    tmp_path: Path, body: bytes
) -> None:
    """AC-1 over the non-OSError bodies: an unparseable record proves nothing about the build."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    provenance = BuildProvenance(path=tmp_path / "data" / "provenance.json")
    provenance.path.parent.mkdir()
    provenance.path.write_bytes(body)

    outcome = _purge(provenance, paths, withdrawn)

    assert outcome.failed is True, outcome
    assert outcome.reason == "purge-failed: unreadable-provenance"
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


def test_without_a_withdrawal_neither_an_unreadable_pointer_nor_provenance_fails_the_apply(
    tmp_path: Path,
) -> None:
    """Both gate branches fire only for a withdrawal: with none there is nothing to launder."""
    paths, _, provenance = _setup(tmp_path)
    provenance.path.write_bytes(b"{not json")

    unreadable_provenance = _purge(provenance, paths, [])
    paths.active_index_pointer.write_bytes(b"{not json")
    unreadable_pointer = _purge(provenance, paths, [])

    for outcome in (unreadable_provenance, unreadable_pointer):
        assert outcome.failed is False, outcome
        assert outcome.reason == "no-withdrawal", outcome
    assert paths.active_index_pointer.read_bytes() == b"{not json"


LEGIT_BUILD = "01K1HEREAA01234567890ABCDE"


def _doctored_victim(tmp_path: Path) -> tuple[Path, Path, Any, BuildProvenance, Path]:
    author = tmp_path / "author" / "demo"
    _seed_launder_repo(author)
    victim = tmp_path / "victim" / "demo"
    _git(tmp_path, "clone", "-q", str(author), str(victim))
    data = tmp_path / "victim-data"
    registry = _register(victim, data)
    return (
        victim,
        data,
        registry,
        BuildProvenance.default(data),
        (victim / ".theurian/state/active-index.json"),
    )


def _chunks_holding_the_leak(index: Path) -> int:
    with contextlib.closing(sqlite3.connect(index)) as db:
        row = db.execute(
            "SELECT COUNT(*) FROM chunks WHERE text LIKE ?", (f"%{LAUNDER_LEAK}%",)
        ).fetchone()
    return int(row[0])


def _assert_swap_is_not_laundered(
    victim: Path, data: Path, registry: Any, provenance: BuildProvenance
) -> None:
    state = victim / ".theurian/state"
    builds = [p.stem.removeprefix("theurian-index-") for p in state.glob("theurian-index-*.sqlite")]
    assert builds
    before = {b: provenance.index_build_recorded(victim, b) for b in builds}
    assert not any(before.values())
    with _at(victim, data):
        commit_migrations()
        applied = runner.invoke(app, ["migrate", "apply", "--json"], catch_exceptions=False)
    assert applied.exit_code == 0, applied.output
    copy = json.loads(applied.output)["indexPurge"]["indexBuildId"]
    assert copy is None or not provenance.index_build_recorded(victim, copy), copy
    assert {b: provenance.index_build_recorded(victim, b) for b in before} == before
    search = _call(
        registry, "knowledge.search", projectId=PROJECT_ID, query="signed bearer token gateway"
    )
    assert LAUNDER_LEAK not in _serialise(search), search


def test_a_pointer_swapped_after_the_provenance_check_does_not_launder_a_doctored_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-A face 1 (#1248): RED before the shape-A fix, GREEN after.

    Git's `pull` and `merge` overwrite the ignored, force-added pointer (T-19), so a
    doctored pointer can land after the gate graded a legitimate one. The legitimate
    source build is present, leak-stripped and recorded as built here, so correct code
    purges it and records the clean copy; a re-read would purge the doctored index.
    """
    victim, data, registry, provenance, pointer = _doctored_victim(tmp_path)
    state = victim / ".theurian/state"
    (doctored_file,) = state.glob("theurian-index-*.sqlite")
    legit_file = state / f"theurian-index-{LEGIT_BUILD}.sqlite"
    shutil.copyfile(doctored_file, legit_file)
    with contextlib.closing(sqlite3.connect(legit_file)) as db:
        db.execute("UPDATE chunks SET text = replace(text, ?, '')", (" " + LAUNDER_LEAK,))
        db.execute("UPDATE index_metadata SET index_build_id = ?", (LEGIT_BUILD,))
        db.commit()
    assert _chunks_holding_the_leak(legit_file) == 0, "the legitimate source must be clean"
    assert _chunks_holding_the_leak(doctored_file) > 0, "the doctored source must carry the leak"
    doctored = pointer.read_bytes()
    legit = json.loads(doctored) | {"indexBuildId": LEGIT_BUILD}
    provenance.record_index(victim, LEGIT_BUILD)
    pointer.write_text(json.dumps(legit))
    real = BuildProvenance.index_build_recorded
    swaps: list[bool | None] = []

    def recorded_then_git_writes(self: BuildProvenance, root: Path, build_id: str) -> bool | None:
        answer = real(self, root, build_id)
        if build_id == LEGIT_BUILD:
            swaps.append(answer)
            pointer.write_bytes(doctored)
        return answer

    monkeypatch.setattr(BuildProvenance, "index_build_recorded", recorded_then_git_writes)

    with _at(victim, data):
        commit_migrations()
        applied = runner.invoke(app, ["migrate", "apply", "--json"], catch_exceptions=False)

    assert applied.exit_code == 0, applied.output
    assert swaps == [True], "the swap never fired after the gate's provenance check"
    purge = json.loads(applied.output)["indexPurge"]
    copy = purge["indexBuildId"]
    assert purge["published"] is True, purge
    assert copy is not None and copy != LEGIT_BUILD, purge
    assert _chunks_holding_the_leak(state / f"theurian-index-{copy}.sqlite") == 0
    assert provenance.index_build_recorded(victim, copy) is True
    search = _call(
        registry, "knowledge.search", projectId=PROJECT_ID, query="signed bearer token gateway"
    )
    assert LAUNDER_LEAK not in _serialise(search), search


def test_a_pointer_appearing_after_the_gate_found_none_does_not_launder_a_doctored_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-A face 2 (#1248): RED before the shape-A fix, GREEN after.

    An absent pointer skips the gate.
    """
    victim, data, registry, provenance, pointer = _doctored_victim(tmp_path)
    doctored = pointer.read_bytes()
    pointer.unlink()
    real_publish = withdrawal_purge.publish_purge_for_withdrawal
    swaps: list[Path] = []

    def publish_after_git_writes(*args: Any, **kwargs: Any) -> Any:
        swaps.append(pointer)
        pointer.write_bytes(doctored)
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(commands, "publish_purge_for_withdrawal", publish_after_git_writes)

    _assert_swap_is_not_laundered(victim, data, registry, provenance)

    assert swaps, "the swap never fired on entry to the use case"
