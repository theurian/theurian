"""A path the OS will not stat is refused, never read as absent (#1042 1d-3, ADR-0030, SEC-7).

On CPython 3.14 ``Path.exists``/``is_dir``/``is_symlink`` answer ``False`` for
every ``OSError``. Measured at 39425e32 on 3.14: the review reader dropped a
directory it could not stat from the corpus, so ``review build`` published a
smaller or empty store at exit 0; the containment walk stepped over a position
it could not ``lstat``; and two of the migration loader's ``except OSError``
arms, the directory precheck's and ``_escape_role_of``'s, were unreachable.

The two pins that drive a race produce it with a real ``chmod`` at a fixed call,
so the errno is the kernel's own.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

import pytest

from theurian.application.project_service import ProjectPaths
from theurian.cli.context import schema_root
from theurian.domain.errors import MigrationsDirectoryUnreadableError, PathEscapeError
from theurian.domain.identifiers import ProjectId
from theurian.domain.knowledge import SourceAnchor
from theurian.domain.review import ReviewEvent, ReviewParticipant
from theurian.infrastructure.filesystem.migration_loader import (
    _refuse_unusable_migrations_directory_symlink,
    load_migrations,
)
from theurian.infrastructure.review_evidence import (
    EvidenceReader,
    EvidenceRecord,
    IngestionRun,
    ReviewEvidenceError,
    ReviewEvidenceStore,
)
from theurian.infrastructure.review_evidence.cures import UNWRITABLE_CURE
from theurian.security.paths import assert_no_symlink_escape

pytestmark = pytest.mark.unit

_NEEDS_MODES = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="root and Windows are not refused by a mode",
)
_NEEDS_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks need privileges on Windows"
)

RUN: Final = IngestionRun("01K1AAAAAA01234567890ABCDE", datetime(2026, 9, 11, 9, 0, tzinfo=UTC))

_VALID_MIGRATION: Final = """apiVersion: theurian.dev/v1
id: 01K1KKKKKK01234567890ABCDE
createdAt: 2026-08-02T10:00:00+09:00
author: engineer@example.com
operations:
  - op: createItem
    itemId: architecture.auth-policy
    kind: architecture
    namespace: backend
    owner: platform-team
"""


@contextmanager
def _mode(path: Path, mode: int) -> Iterator[None]:
    original = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(original)


def _record(repository: str, number: int = 1) -> EvidenceRecord:
    url = f"https://github.com/{repository}/pull/{number}"
    return EvidenceRecord(
        provider="github",
        repository=repository,
        anchor=SourceAnchor(provider="github", source_uri=url, repository=repository),
        payload=ReviewEvent(
            project_id=ProjectId("demo"),
            provider="github",
            repository=repository,
            number=number,
            title=f"Bound the retry budget ({number})",
            body="署名付きトークンを持つ呼び出しだけを再試行する。",
            author=ReviewParticipant(provider="github", external_id="U", display_name="R"),
            created_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
            url=url,
            head_commit="b" * 40,
            base_commit="c" * 40,
            head_ref_name="fix/retry-budget",
            labels=(),
        ),
    )


def _landed(tmp_path: Path, *repositories: str) -> Path:
    """A project's review directory holding one landed record per repository."""
    project = tmp_path / "repo"
    (project / ".theurian").mkdir(parents=True)
    root = ProjectPaths.of(project).review
    ReviewEvidenceStore(root).write([_record(repository) for repository in repositories], run=RUN)
    return root


def _repository_directory(root: Path, repository: str) -> Path:
    return root / PurePosixPath(_record(repository).relative_path).parts[0]


def _around_the_first_stat_of(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    no_follow: bool,
    before: Callable[[], None],
    after: Callable[[], None],
) -> Callable[[], bool]:
    """Run ``before`` and ``after`` around the first ``stat`` (``lstat``) of ``path``.

    Patched at ``os.stat`` and ``os.lstat``, the calls both the probe and
    ``pathlib`` on 3.13 and 3.14 reach. The returned callable answers whether it
    fired.
    """
    real_stat, real_lstat = os.stat, os.lstat
    fired = False

    def wrap(real: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        def call(target: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            nonlocal fired
            lstat = real is real_lstat or kwargs.get("follow_symlinks") is False
            if fired or lstat != no_follow or str(target) != str(path):
                return real(target, *args, **kwargs)
            fired = True
            before()
            try:
                return real(target, *args, **kwargs)
            finally:
                after()

        return call

    monkeypatch.setattr(os, "stat", wrap(real_stat))
    monkeypatch.setattr(os, "lstat", wrap(real_lstat))
    return lambda: fired


# -- the review reader ---------------------------------------------------------


@_NEEDS_MODES
@pytest.mark.parametrize("plant", ["root-444", "repository-444"])
def test_a_directory_the_os_will_not_stat_refuses_the_listing_rather_than_dropping_its_records(
    tmp_path: Path, plant: str
) -> None:
    """AC-6 and AC-8. ``{}`` or a mapping short one repository is what the builder publishes.

    At 0o444 a directory lists but its entries cannot be stat'ed. Before the fix
    3.14 returned the listing without them; 3.13 refused without naming a path,
    under a cure that says "the path the message names".
    """
    if plant == "root-444":
        root = _landed(tmp_path, "acme/one")
        locked = root
        refused_path = _repository_directory(root, "acme/one")
    else:
        root = _landed(tmp_path, "acme/one", "acme/two")
        locked = _repository_directory(root, "acme/two")
        refused_path = locked / "pull-request"

    with _mode(locked, 0o444), pytest.raises(ReviewEvidenceError) as refused:
        EvidenceReader(root).fingerprints()

    named = f".theurian/review/{refused_path.relative_to(root).as_posix()}"
    assert repr(named) in str(refused.value), str(refused.value)
    assert str(tmp_path) not in str(refused.value) + refused.value.remedy
    assert refused.value.remedy == UNWRITABLE_CURE


@_NEEDS_MODES
def test_a_review_directory_that_stops_answering_between_its_two_probes_is_not_called_misplaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review directory's ``stat`` failing between ``exists`` and ``is_dir``.

    Measured at 39425e32: 3.14's ``False`` there published the misplaced-root
    refusal -- "something else is standing at `.theurian/review`" and a move --
    about a directory that was still there; 3.13 raised ``PermissionError`` from
    outside the walk's ``try``.
    """
    root = _landed(tmp_path, "acme/one")
    parent = root.parent
    original = stat.S_IMODE(parent.stat().st_mode)
    fired = _around_the_first_stat_of(
        monkeypatch,
        root,
        no_follow=False,
        before=lambda: None,
        after=lambda: parent.chmod(0o000),
    )

    try:
        with pytest.raises(ReviewEvidenceError) as refused:
            EvidenceReader(root).fingerprints()
    finally:
        parent.chmod(original)

    assert fired(), "the race was never opened: no stat of the review directory ran"
    assert "not a directory" not in str(refused.value), str(refused.value)
    assert repr(".theurian/review") in str(refused.value)
    assert refused.value.remedy == UNWRITABLE_CURE


@_NEEDS_SYMLINKS
@pytest.mark.parametrize("level", ["level-1", "level-2"])
def test_a_looping_link_entry_under_the_review_directory_is_refused_with_a_link_cure(
    tmp_path: Path, level: str
) -> None:
    """AC-7 (WatchDog Q2: refuse). Before the fix both interpreters skipped it.

    The cure is a move, never a delete, and never ``UNWRITABLE_CURE``'s mode
    change: the ruling ``looping_link_cure`` records.
    """
    root = _landed(tmp_path, "acme/one")
    parent = root if level == "level-1" else _repository_directory(root, "acme/one")
    (parent / "loop").symlink_to("loop")
    relative = f".theurian/review/{(parent / 'loop').relative_to(root).as_posix()}"

    with pytest.raises(ReviewEvidenceError) as refused:
        EvidenceReader(root).fingerprints()

    remedy = refused.value.remedy
    assert repr(relative) in str(refused.value), str(refused.value)
    assert f"ls -l {relative!r}" in remedy
    assert "Move it" in remedy
    assert "Do not delete it" in remedy
    assert "readable" not in remedy and "mode" not in remedy, remedy
    assert str(tmp_path) not in str(refused.value) + remedy


# -- the store's landing -------------------------------------------------------


@_NEEDS_MODES
def test_a_record_whose_route_the_os_will_not_examine_is_refused_with_the_directory_cure(
    tmp_path: Path,
) -> None:
    """AC-13. The walk's ``EACCES`` is a directory's mode, not a record that cannot render.

    3.13 graded it "could not be turned into the bytes of a file" with "look at
    the review", sending the operator to the pull request.
    """
    project = tmp_path / "repo"
    root = ProjectPaths.of(project).review
    root.mkdir(parents=True)
    record = _record("acme/one")

    with _mode(root, 0o444), pytest.raises(ReviewEvidenceError) as refused:
        ReviewEvidenceStore(root).write([record], run=RUN)

    message = str(refused.value)
    assert f"`{record.relative_path}`" in message, message
    assert ".writing" not in message, "the write was attempted through a route never judged"
    assert "could not be turned into the bytes" not in message
    assert refused.value.remedy == UNWRITABLE_CURE
    assert str(tmp_path) not in message


# -- the containment walk ------------------------------------------------------


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        pytest.param("eacces", errno.EACCES, marks=[_NEEDS_MODES, _NEEDS_SYMLINKS], id="eacces"),
        pytest.param("enametoolong", errno.ENAMETOOLONG, id="enametoolong"),
    ],
)
def test_a_position_the_walk_cannot_lstat_is_refused_rather_than_stepped_over(
    tmp_path: Path, shape: str, expected: int
) -> None:
    """AC-12. The walk's closure argument: a route it cannot judge is refused.

    The ``eacces`` route hides an escaping link behind a mode-000 directory.
    Before the fix 3.14 stepped over it, and with the mode restored before the
    read, the read returned bytes from outside the root.
    """
    root = tmp_path / "repo"
    root.mkdir()
    plant: AbstractContextManager[None] = nullcontext()
    requested = f"{'h' * 300}/x.md"
    if shape == "eacces":
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / "id_ed25519").write_text("PRIVATE KEY MATERIAL")
        (root / "locked").mkdir()
        (root / "locked" / "inner").symlink_to(Path("..", "..", "outside"))
        requested = "locked/inner/id_ed25519"
        with pytest.raises(PathEscapeError):
            assert_no_symlink_escape(root, base=root, requested=requested)
        plant = _mode(root / "locked", 0o000)

    with plant, pytest.raises(OSError) as refused:
        assert_no_symlink_escape(root, base=root, requested=requested)

    assert refused.value.errno == expected


# -- the migration loader ------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".theurian" / "migrations").mkdir(parents=True)
    return root


@_NEEDS_MODES
def test_the_migrations_symlink_precheck_refuses_a_directory_it_cannot_lstat(
    project: Path,
) -> None:
    """AC-9. Before the fix 3.14 returned ``None``, leaving its ``except OSError`` arm dead."""
    migrations = project / ".theurian" / "migrations"

    with (
        _mode(project / ".theurian", 0o644),
        pytest.raises(MigrationsDirectoryUnreadableError) as refused,
    ):
        _refuse_unusable_migrations_directory_symlink(migrations, project)

    relative = ".theurian/migrations"
    assert str(refused.value) == f"{relative!r} could not be listed: {os.strerror(errno.EACCES)}"


@_NEEDS_MODES
def test_a_migration_entry_whose_lstat_is_refused_is_not_classified_by_its_follow_stat(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_entry_is_migration_file``'s contract: a refused ``lstat`` reaches the enumeration's arm.

    Before the fix 3.14 read it as "not a link" and let the follow-``stat`` that
    came after classify the entry, so a race on the ``lstat`` loaded it as a
    migration.
    """
    migrations = project / ".theurian" / "migrations"
    entry = migrations / "01K1KKKKKK01234567890ABCDE-racy.yaml"
    entry.write_text(_VALID_MIGRATION)
    original = stat.S_IMODE(migrations.stat().st_mode)
    fired = _around_the_first_stat_of(
        monkeypatch,
        entry,
        no_follow=True,
        before=lambda: migrations.chmod(0o644),
        after=lambda: migrations.chmod(original),
    )

    with pytest.raises(MigrationsDirectoryUnreadableError) as refused:
        load_migrations(project, migrations, schema_root())

    assert fired(), "no lstat of the entry ran, so nothing was refused"
    relative = ".theurian/migrations"
    assert str(refused.value) == f"{relative!r} could not be listed: {os.strerror(errno.EACCES)}"
