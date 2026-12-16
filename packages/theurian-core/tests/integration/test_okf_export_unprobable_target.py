"""The ``target-not-probable`` refusal: when it fires, and the cure each errno gets (#1042).

Beside ``test_okf_export.py`` rather than in it, for size. Every export here is
handed a store factory that fails the test, so each pin also holds that the
refusal came before the corpus was read.
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from theurian.application import okf_export
from theurian.application.okf_export import (
    OkfExporter,
    OkfExportError,
    OkfExportRequest,
    OkfExportSession,
)
from theurian.domain.enums import Sensitivity

pytestmark = pytest.mark.integration

_NEEDS_A_MODE = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="POSIX permission bits, and not as root",
)


def _never_opened(database: Path) -> OkfExportSession:
    pytest.fail(f"the canonical store was opened before the refusal: {database}")


def _refusal(target: Path) -> OkfExportError:
    with pytest.raises(OkfExportError) as caught:
        OkfExporter(store_factory=_never_opened).export(
            OkfExportRequest(
                database=Path("never-opened.sqlite"),
                output_directory=target,
                project_id="demo",
                visible_sensitivities=frozenset({Sensitivity.PUBLIC}),
            )
        )
    return caught.value


@pytest.mark.parametrize(
    ("leaf", "mode"),
    [
        pytest.param("o" * 300, 0o700, id="over-long-leaf"),
        pytest.param("bundle", 0o600, id="unsearchable-parent", marks=_NEEDS_A_MODE),
    ],
)
def test_an_unprobable_leaf_is_refused_before_the_corpus_is_read(
    tmp_path: Path, leaf: str, mode: int
) -> None:
    """At 39425e32 on 3.14 ``pathlib`` read both leaves as absent, so the corpus was
    read before the publish refused them: the over-long leaf at the rename, the
    unsearchable parent's at the staging directory's ``mkdir``.
    """
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(mode)
    try:
        refusal = _refusal(parent / leaf)
    finally:
        parent.chmod(0o700)

    assert "could not even be checked" in str(refusal)
    assert list(parent.iterdir()) == [], "a staging directory was left beside the target"


@_NEEDS_A_MODE
def test_a_leaf_under_a_directory_that_denies_search_is_refused_with_a_cure_for_the_mode(
    tmp_path: Path,
) -> None:
    """At 39425e32, 3.13 refused this before the walk too, but with ``ENAMETOOLONG``'s cure."""
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o600)
    try:
        refusal = _refusal(closed / "bundle")
    finally:
        closed.chmod(0o700)

    assert "could not even be checked" in str(refusal)
    assert "Permission denied" in str(refusal)
    assert f"Check that you can search {closed}: `ls -ld {closed}`" in refusal.remedy
    assert "shorter name" not in refusal.remedy
    assert "rm " not in refusal.remedy


@_NEEDS_A_MODE
def test_a_target_that_cannot_be_listed_is_refused_with_a_cure_for_its_own_mode(
    tmp_path: Path,
) -> None:
    """The refused call is the target's own listing (its ``iterdir``), so the cure
    names the target, not the parent's search bit.
    """
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    sealed.chmod(0o000)
    try:
        refusal = _refusal(sealed)
    finally:
        sealed.chmod(0o700)

    assert "Permission denied" in str(refusal)
    assert f"Check that you can read {sealed}: `ls -ld {sealed}`" in refusal.remedy
    assert "shorter name" not in refusal.remedy
    assert "rm " not in refusal.remedy
    assert list(sealed.iterdir()) == []


def test_a_leaf_that_fails_for_a_reason_with_no_known_cure_is_given_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 39425e32 every errno got the shorter-name cure; one written for a cause the
    exporter cannot see sends the operator to the wrong one.
    """
    target = tmp_path / "bundle"
    real_stat = Path.stat

    def _eio_from_the_leafs_lstat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == target and not follow_symlinks:
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(self))
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _eio_from_the_leafs_lstat)

    refusal = _refusal(target)

    assert os.strerror(errno.EIO) in str(refusal)
    assert "no cure for that is known here" in refusal.remedy
    assert f"`ls -ld {tmp_path}`" in refusal.remedy
    assert "shorter name" not in refusal.remedy
    assert "Check that you can" not in refusal.remedy
    assert "rm " not in refusal.remedy


def test_eperm_from_the_leaf_probe_is_given_the_search_cure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS TCC can pass the CLI's ``readable`` check and then refuse with ``EPERM``;
    the CHANGELOG publishes that this gets the same cure as ``EACCES``.
    """
    target = tmp_path / "bundle"
    real_stat = Path.stat

    def _eperm_from_the_leafs_lstat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == target and not follow_symlinks:
            raise OSError(errno.EPERM, os.strerror(errno.EPERM), str(self))
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _eperm_from_the_leafs_lstat)

    refusal = _refusal(target)

    assert os.strerror(errno.EPERM) in str(refusal)
    assert f"Check that you can search {tmp_path}: `ls -ld {tmp_path}`" in refusal.remedy
    assert "no cure for that is known here" not in refusal.remedy
    assert "rm " not in refusal.remedy


def test_eperm_from_the_targets_listing_is_given_the_read_cure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing is the one call whose cure names the target itself, and ``EPERM``
    reaches it as it reaches the leaf probe.
    """
    target = tmp_path / "bundle"
    target.mkdir()
    real_iterdir = Path.iterdir

    def _eperm_from_the_targets_listing(self: Path):  # type: ignore[no-untyped-def]
        if self == target:
            raise OSError(errno.EPERM, os.strerror(errno.EPERM), str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _eperm_from_the_targets_listing)

    refusal = _refusal(target)

    assert os.strerror(errno.EPERM) in str(refusal)
    assert f"Check that you can read {target}: `ls -ld {target}`" in refusal.remedy
    assert "no cure for that is known here" not in refusal.remedy
    assert "rm " not in refusal.remedy


def test_a_loop_that_appears_above_the_target_after_the_ancestors_are_made_is_refused_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Models the #577 swap window: the ancestor step has run, then ``loop -> loop``
    appears above the target. 0.6.0 refused it only at the staging ``mkdir``, with a
    write cure, after the corpus was read; the target guard now refuses it first,
    with no cure, because ``ELOOP`` is not a cause it knows.
    """
    monkeypatch.setattr(okf_export, "_create_the_canonical_ancestors", lambda _target: None)
    loop = tmp_path / "loop"
    loop.symlink_to("loop")

    refusal = _refusal(loop / "bundle")

    assert "could not even be checked" in str(refusal)
    assert os.strerror(errno.ELOOP) in str(refusal)
    assert "no cure for that is known here" in refusal.remedy
    assert "rm " not in refusal.remedy
    assert sorted(p.name for p in tmp_path.iterdir()) == ["loop"], "a staging directory was left"
    assert loop.is_symlink()
