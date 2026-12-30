"""SQLite canonical store, against a real database (ADR-0004, ADR-0017, ADR-0018).

These use real files and real transactions. The in-memory fake proves the engine
is correct; only this proves the adapter is.
"""

from __future__ import annotations

import errno
import fcntl
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Final

import pytest
from fakes import FrozenClock

from theurian.application import migration_engine
from theurian.application.migration_engine import MigrationEngine
from theurian.domain import migration as mg
from theurian.domain.context import RequestContext
from theurian.domain.enums import (
    SURFACEABLE_STATUSES,
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    TraceNodeType,
    TrustLevel,
)
from theurian.domain.errors import InvariantViolationError, RelationCycleError
from theurian.domain.identifiers import EdgeId, ItemId, MigrationId, ProjectId, RevisionId
from theurian.domain.knowledge import (
    KnowledgeAlias,
    KnowledgeItem,
    KnowledgeRelation,
    KnowledgeRevision,
    RevisionMetadata,
    SourceAnchor,
)
from theurian.domain.migration import (
    MIGRATION_ENGINE_VERSION,
    AddRelation,
    Migration,
    MigrationSet,
)
from theurian.domain.project import Project
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.domain.values import MARKDOWN, ContentHash, ValidityPeriod
from theurian.infrastructure.sqlite import connection as opener
from theurian.infrastructure.sqlite import schema
from theurian.infrastructure.sqlite.connection import (
    SchemaVersionMismatchError,
    StateDatabaseUnreadableError,
    create_database,
    open_read_connection,
    write_transaction,
)
from theurian.infrastructure.sqlite.schema import SCHEMA_VERSION
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore, SqliteWriter

pytestmark = pytest.mark.integration

#: Where a POSIX mode decides nothing, so a test that turns on one must not run.
#:
#: The suite's standing idiom, spelled identically in fourteen other modules.
#: Windows has no mode bits to deny with, and root is exempt from the ones it
#: has -- the offline CI image runs as root, where a file at 0200 opens for
#: reading as readily as one at 0600 and the test below would pass whatever the
#: production flags said.
_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0

PROJECT = ProjectId("demo")
ITEM = ItemId("architecture.auth-policy")
#: A second item, so a revision can be offered to one it does not belong to.
OTHER_ITEM = ItemId("architecture.caching-policy")
REV_1 = RevisionId("01K1REV00101234567890ABCDE")
REV_2 = RevisionId("01K1REV00201234567890ABCDE")
MIGRATION = MigrationId("01K1AAAAAA01234567890ABCDE")
NOW = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)

#: A cell that is a digest to no reader, holding nothing this codebase says
#: elsewhere, so a fragment of it in a message came out of the database file.
SENTINEL = "ROTATE-ME sk-live-9f2a7c41d8e3 payroll band L7 = 240000"
ANCHOR = SourceAnchor(
    provider="git",
    source_uri="git://demo/.theurian/knowledge/a.md",
    commit_sha="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
    file_path=".theurian/knowledge/a.md",
    line_start=1,
    line_end=10,
)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "theurian-state-abc123.sqlite"
    create_database(path, state_hash="a" * 64, engine_version=MIGRATION_ENGINE_VERSION)
    return path


@pytest.fixture
def lock(tmp_path: Path) -> Path:
    return tmp_path / "runtime" / "write.lock"


def _project() -> Project:
    return Project(
        project_id=PROJECT,
        root_path="/tmp/demo",  # noqa: S108 - a value, never opened
        repository_url="https://github.com/acme/demo",
        default_branch="main",
        knowledge_directory=PurePosixPath(".theurian"),
        registered_at=NOW,
    )


def _revision(revision_id: RevisionId = REV_1, body: str = "A body.") -> KnowledgeRevision:
    return KnowledgeRevision.create(
        revision_id=revision_id,
        item_id=ITEM,
        project_id=PROJECT,
        migration_id=MIGRATION,
        title="Auth policy",
        body=body,
        content_type=MARKDOWN,
        metadata=RevisionMetadata(
            kind=KnowledgeKind.ARCHITECTURE,
            namespace="backend",
            status=KnowledgeStatus.APPROVED,
            trust_level=TrustLevel.REVIEWED,
            sensitivity=Sensitivity.INTERNAL,
            owner="platform-team",
            scope_paths=("services/auth/**",),
        ),
        validity=ValidityPeriod(valid_from=NOW),
        author="engineer@example.com",
        created_at=NOW,
        source_anchors=(ANCHOR,),
    )


def _item() -> KnowledgeItem:
    return KnowledgeItem(
        item_id=ITEM,
        project_id=PROJECT,
        namespace="backend",
        kind=KnowledgeKind.ARCHITECTURE,
        status=KnowledgeStatus.DRAFT,
        current_revision_id=None,
        owner="platform-team",
        trust_level=TrustLevel.UNVERIFIED,
        sensitivity=Sensitivity.INTERNAL,
        validity=ValidityPeriod(valid_from=NOW),
    )


# -- Round trip ------------------------------------------------------------


def test_a_revision_survives_a_round_trip(database: Path, lock: Path) -> None:
    revision = _revision()
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(revision)
        writer.put_item(_item().with_revision(revision))

    with SqliteCanonicalStore(database) as store:
        context = RequestContext(project_id=PROJECT)
        loaded = store.get_revision(context, REV_1)

    assert loaded is not None
    assert loaded.body == revision.body
    assert loaded.content_sha256 == revision.content_sha256
    assert loaded.metadata.scope_paths == ("services/auth/**",)
    assert loaded.source_anchors[0].commit_sha == ANCHOR.commit_sha
    assert loaded.source_anchors[0].line_end == 10


def test_reading_a_revision_verifies_its_content_hash(database: Path, lock: Path) -> None:
    """INV-3 is checked on read, so a tampered stored hash is caught rather than trusted.

    The refusal now arrives as `StateDatabaseUnreadableError` rather than as the
    bare `InvariantViolationError`, and the change is deliberate: INV-3's message
    names ``content_sha256.short`` and the hash of the *stored body*, which is a
    12-character confirmation oracle over a revision the caller may not be
    entitled to read. The violation still travels as ``__cause__``, which is what
    this asserts -- the check is unchanged, only who is told what.
    """
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())

    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute(
            "UPDATE knowledge_revisions SET body = ? WHERE revision_id = ?",
            ("tampered", REV_1.value),
        )

    with (
        SqliteCanonicalStore(database) as store,
        pytest.raises(StateDatabaseUnreadableError) as caught,
    ):
        store.get_revision(RequestContext(project_id=PROJECT), REV_1)

    assert isinstance(caught.value.__cause__, InvariantViolationError), (
        "INV-3 must still be what refused it"
    )
    assert "content hash mismatch" in str(caught.value.__cause__)
    assert "theurian migrate apply" in str(caught.value), "and the refusal must name a remedy"


# -- ADR-0006: immutability ------------------------------------------------


def test_appending_the_identical_revision_twice_is_a_no_op(database: Path, lock: Path) -> None:
    """Required for FR-K8: re-applying a migration repeats its appends."""
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())
        writer.append_revision(_revision())

    with SqliteCanonicalStore(database) as store:
        assert len(store.list_revisions(RequestContext(project_id=PROJECT), ITEM)) == 1


def test_rewriting_a_revision_with_different_content_is_refused(database: Path, lock: Path) -> None:
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision(body="original"))

        with pytest.raises(InvariantViolationError, match="immutable"):
            writer.append_revision(_revision(body="rewritten"))


def test_a_revision_id_cannot_change_hands(database: Path, lock: Path) -> None:
    """A revision id names one item, and matching content does not transfer it.

    Idempotency is resolved on the whole revision rather than on the id, because
    these two inputs are indistinguishable by id and content alone: a `migrate
    apply` repeating an append it has already made, and a second item laying
    claim to the first item's revision. Answering the second as a no-op leaves
    that item with no revision of its own, and the `put_item` which follows in
    the same transaction then points it at this row.
    """
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())

        with pytest.raises(InvariantViolationError) as caught:
            writer.append_revision(replace(_revision(), item_id=OTHER_ITEM))

    message = str(caught.value)
    assert ITEM.value in message, "the refusal must name the item that holds the id"
    assert REV_1.value in message, "and the id that was reused, or it names no line to edit"
    assert "revisionId" in message, "and the field an author has to change"


def test_a_damaged_stored_item_id_is_not_reported_as_a_reused_revision_id(
    database: Path, lock: Path
) -> None:
    """The second arm of the partition the stored hash already had.

    A cell that is not an item id at all differs from the appended revision's
    item exactly as a genuinely reused id does, and it is reached on the input
    that must *succeed* -- the unchanged re-append FR-K8 requires to be a no-op.
    An author who is told to "give this operation its own revisionId" by a
    damaged database appends a duplicate revision into it.
    """
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())

    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute(
            "UPDATE knowledge_revisions SET item_id = ? WHERE revision_id = ?",
            (SENTINEL, REV_1.value),
        )

    with (
        write_transaction(database, lock) as connection,
        pytest.raises(StateDatabaseUnreadableError) as caught,
    ):
        SqliteWriter(connection).append_revision(_revision())

    assert "theurian migrate apply" in str(caught.value), "a refusal a caller cannot act on"
    assert "revisionId" not in str(caught.value), "the reuse remedy is the harmful one here"
    assert SENTINEL not in str(caught.value), "and the cell stays inside the guard"


def test_a_damaged_item_id_under_a_content_change_reports_damage_not_a_rewrite(
    database: Path, lock: Path
) -> None:
    """The item, before the content -- the ordering the whole partition rests on.

    `_refuse_unless_it_is_the_same_revision` checks the stored `item_id` before
    the stored `content_sha256`, and the order is load-bearing because the two
    arms answer to opposite remedies. When the stored `item_id` cell is not an
    item id at all *and* the incoming body differs, the content arm -- reached
    second -- would raise `InvariantViolationError` ("write a new revision
    instead"): the immutability cure, which tells an author to append a duplicate
    into a database that is already broken. The item arm, reached first, cannot
    read the cell as an `ItemId` and answers `StateDatabaseUnreadableError`: the
    rebuild cure, which is the correct one for a damaged file.

    No other test in this suite reaches this square. The one damaged-`item_id`
    case above keeps the body identical, so the content arm's condition is false
    and the ordering never shows -- which is exactly why swapping the two arms
    (content before item) passed the whole suite. Verified: with the arms
    swapped, this test goes RED with an `InvariantViolationError`.
    """
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision(body="original"))

    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute(
            "UPDATE knowledge_revisions SET item_id = ? WHERE revision_id = ?",
            (SENTINEL, REV_1.value),
        )

    with (
        write_transaction(database, lock) as connection,
        pytest.raises(StateDatabaseUnreadableError) as caught,
    ):
        SqliteWriter(connection).append_revision(_revision(body="a rewritten body"))

    message = str(caught.value)
    assert "theurian migrate apply" in message, "a damaged cell names the rebuild remedy"
    assert "immutable" not in message, "not the immutability cure the content arm would print"
    assert "revisionId" not in message, "and not the reuse cure the item arm would print"
    assert SENTINEL not in message, "the cell stays inside the guard"


def test_a_damaged_stored_hash_is_not_reported_as_an_immutability_violation(
    database: Path, lock: Path
) -> None:
    """The remedy INV-1 prints is harmful when the mismatch is a damaged cell.

    The comparison above has two causes and only one message. A stored
    ``content_sha256`` that is not a digest at all differs from the caller's hash
    exactly as a rewritten body does, so re-applying an unchanged migration --
    the FR-K8 path, which repeats every append -- reported ``Revisions are
    immutable; write a new revision instead``. An author who follows that appends
    a duplicate into a database that is already damaged.

    Asserted through the *unchanged* revision on purpose: this is the input that
    must succeed, and it is the one the misdiagnosis fired on.
    """
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())

    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute(
            "UPDATE knowledge_revisions SET content_sha256 = ? WHERE revision_id = ?",
            (SENTINEL, REV_1.value),
        )

    with (
        write_transaction(database, lock) as connection,
        pytest.raises(StateDatabaseUnreadableError) as caught,
    ):
        SqliteWriter(connection).append_revision(_revision())

    assert "theurian migrate apply" in str(caught.value), "a refusal a caller cannot act on"
    assert "immutable" not in str(caught.value), "the immutability remedy is the harmful one here"
    assert SENTINEL not in str(caught.value), "and the cell stays inside the guard"


def test_history_is_preserved_across_revisions(database: Path, lock: Path) -> None:
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        first = _revision(REV_1, "first")
        second = _revision(REV_2, "second")
        writer.append_revision(first)
        writer.put_item(_item().with_revision(first))
        writer.append_revision(second)
        writer.put_item(_item().with_revision(second))

    with SqliteCanonicalStore(database) as store:
        context = RequestContext(project_id=PROJECT)
        revisions = store.list_revisions(context, ITEM)
        item = store.get_item(context, ITEM)

    assert [r.revision_id for r in revisions] == [REV_1, REV_2]
    assert item is not None
    assert item.current_revision_id == REV_2


# -- Transactions ----------------------------------------------------------


def test_a_failed_transaction_rolls_everything_back(database: Path, lock: Path) -> None:
    """All operations in one migration share one transaction (ADR-0005)."""
    with (
        pytest.raises(RuntimeError, match="deliberate"),
        write_transaction(database, lock) as connection,
    ):
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(_revision())
        raise RuntimeError("deliberate failure mid-migration")

    with closing(sqlite3.connect(database)) as raw, raw:
        count = raw.execute("SELECT COUNT(*) FROM knowledge_revisions").fetchone()[0]
    assert count == 0


def test_a_second_writer_waits_rather_than_corrupting(lock: Path) -> None:
    """ADR-0018: the write lock serialises writers.

    Uses a non-blocking probe from a second process-level lock handle, which is
    what the timeout path is built on.
    """
    from theurian.infrastructure.sqlite.connection import WriteLock

    outer = WriteLock(lock, timeout=0.2)
    inner = WriteLock(lock, timeout=0.2)

    from theurian.infrastructure.sqlite.connection import WriteLockTimeoutError

    # A different WriteLock object, so this exercises the real flock path rather
    # than reentrancy within one handle.
    with outer.held(), pytest.raises(WriteLockTimeoutError), inner.held():
        pass  # pragma: no cover - the acquisition above must fail


def test_write_lock_timeout_error_carries_its_own_lock_specific_remedy() -> None:
    """#404 R1-5: ``WriteLockTimeoutError`` sets ``self.remedy``, so no caller falls to doctor.

    It never set one, so it inherited ``TheurianError``'s empty default, and every
    caller that reads ``exc.remedy or <default>`` fell to a generic cure. ``findings
    build``'s default is "Run `theurian doctor`", which does not clear a held lock,
    while two of its own comments claimed the timeout carried a lock-specific
    remedy. Now it does, and the text is byte-identical to what
    ``cli/commands.py::_state_remedy`` already returns for this type through its
    ``isinstance`` branch -- so ``migrate apply`` (which resolves that branch before
    ever reading ``exc.remedy``) is unaffected, while every other acquirer inherits
    the right cure.

    Lives here rather than in ``test_findings_build_cli.py`` on purpose: this file
    is ``test_connection_claims.py``'s recorded sole constructor of the write lock,
    so pinning the timeout error's remedy beside the lock it belongs to keeps that
    module's exact one-file population honest.
    """
    from theurian.infrastructure.sqlite.connection import WriteLockTimeoutError

    error = WriteLockTimeoutError(Path(".theurian/runtime/write.lock"), 30.0)

    assert error.remedy == "Wait for the other `theurian` process to finish, then retry.", (
        "WriteLockTimeoutError inherited TheurianError's empty default remedy, so a "
        "caller reading `exc.remedy or <default>` shipped the wrong cure"
    )


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="POSIX permission bits, and not as root")
def test_a_lock_file_left_write_only_by_an_earlier_build_is_still_takeable(lock: Path) -> None:
    """The lock is opened for writing only, so a 0200 lock file is not refused.

    The open asks for ``O_WRONLY``, and that width is a decision rather than a
    detail: ``flock`` locks the open file description whatever its access mode
    and nothing reads these bytes, so asking for read access buys nothing and
    costs an ``EACCES`` on a lock file left write-only. Such a file is not
    hypothetical -- the mode argument applies only when the open *creates* the
    file, so whatever an earlier build or an operator left at the lock path is
    what a later run has to work with.

    **RED under ``O_RDWR``, and nothing else in the suite was.** The
    pre-round-two mutation sweep (2026-09-03) widened the open back to
    ``O_RDWR`` -- the branch's only behavioural change to that call -- and all
    5134 tests stayed green. The narrowing had a measurement behind it and no
    test, which is the state a later edit undoes without noticing.

    The environment is asked whether it can refuse before the acquisition is
    read as a success: the skip above keeps this off root and off Windows, and
    the probe below fails the test rather than passing it vacuously if the mode
    turns out to deny nothing here anyway. Without it, a filesystem that ignores
    permission bits would report this as green under either flag.
    """
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    lock.chmod(0o200)

    with pytest.raises(PermissionError):
        # Not a claim about production -- a precondition. Read access to this
        # file must genuinely be denied here, or the acquisition below cannot
        # distinguish the two flag sets.
        os.close(os.open(lock, os.O_RDONLY))

    from theurian.infrastructure.sqlite.connection import WriteLock

    with WriteLock(lock, timeout=0.2).held():
        pass

    assert lock.stat().st_mode & 0o777 == 0o200, (
        "taking the lock changed the mode of a file it did not create; the 0o600 "
        "the open passes applies to creation only"
    )


# -- Issue #423: a refused `flock` is not a held one --------------------------
#
# `_acquire` caught a bare `OSError` and polled until the deadline, so an errno
# that says "this call is not supported here" was read as "another process is
# writing". On a filesystem whose `flock` is unsupported -- the NFS case
# ADR-0018 records as outside the supported configuration -- that cost a
# 30-second stall, a diagnosis naming a process that does not exist, and a cure
# (remove `runtime/write.lock`) that cannot help.
#
# The fault is injected rather than reproduced: no filesystem on the machines
# this project is developed and tested on refuses `flock`, so a real one cannot
# be planted. What the injection does reproduce exactly is the shape `_acquire`
# sees -- `fcntl.flock` raising `OSError` with an errno it must classify.

#: Errnos that really do mean "another open file description holds it", which
#: must keep polling to the deadline. ``EWOULDBLOCK`` is ``EAGAIN`` under another
#: name on this platform (measured 2026-09-06 on macOS 26.6: both 35), so it is
#: one parameter case rather than two only where the two values coincide.
_CONTENTION_ERRNOS = sorted({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})

#: Errnos that are not contention, and which arm of
#: ``WriteLockRefusedError`` each one must take.
#:
#: **The two arms exist because round one found the single one claiming past what
#: the platform documents** (adv M-1). ``man flock`` on macOS 26.6, read
#: 2026-09-06, documents four errnos: ``EWOULDBLOCK`` (contention), ``EBADF``,
#: ``EINVAL`` ("an object other than a file") and ``ENOTSUP`` ("the referenced
#: descriptor is not of the correct type"). None of them names a filesystem, and
#: two of them name the *descriptor* -- so "move the project off NFS" was an
#: inference, and it was measured wrong on the case that actually arrives.
#:
#: ``ENOLCK`` is the one whose fault may clear on its own, so it is the one arm
#: that must lead with a retry; every other errno here must not, because a retry
#: is not the cure and offering it first wastes the operator's next action.
#: ``EPERM`` is in the list because the rule is "not one of the contention set",
#: never "one of a list of known refusals", and a member outside every named
#: family is what proves that.
_REFUSAL_ERRNOS = [errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM]
_RETRYABLE_REFUSAL_ERRNO = errno.ENOLCK


def _flock_that_always_raises(code: int, seen: list[int]) -> object:
    def refuse(fileno: int, operation: int) -> None:
        seen.append(operation)
        raise OSError(code, os.strerror(code))

    return refuse


@pytest.mark.parametrize("code", _REFUSAL_ERRNOS, ids=errno.errorcode.get)
def test_a_flock_refusal_that_is_not_contention_is_reported_at_once(
    lock: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """Issue #423. RED before ``_acquire`` classified the errno, in two ways at once.

    The call count is the sharper of the two assertions and the reason it leads:
    at the shipped 30-second timeout the old bare ``except OSError`` issued the
    same doomed ``flock`` roughly six hundred times before giving up, and a
    wall-clock bound alone would let a future implementation satisfy this test by
    shortening the timeout rather than by classifying the fault. One call is the
    property: the refusal is read the first time it arrives.

    The exception type is asserted rather than the message, and the *timeout*
    type is asserted absent by construction --
    :class:`~theurian.infrastructure.sqlite.connection.WriteLockRefusedError` is
    not a subclass of it, so ``pytest.raises`` here fails if the old path still
    runs.

    **The remedy assertions are arm-specific** (adv M-1). The first cut asserted
    ``"df -h" in remedy`` for every errno, which is exactly the over-claim the
    production code was making: it would have stayed green while the message told
    an operator on APFS to move off NFS. What this arm owes is the pair of things
    a reader can *look at* -- what is at the path and which filesystem holds it --
    with neither asserted as the cause, and it must not lead with a retry, since
    for these errnos a retry is not the cure.

    ``ENOLCK`` is deliberately not in this parameter list; it has its own test
    below, because its cure is the opposite one.
    """
    from theurian.infrastructure.sqlite.connection import (
        WRITE_LOCK_TIMEOUT_SECONDS,
        WriteLock,
        WriteLockRefusedError,
        WriteLockTimeoutError,
    )

    seen: list[int] = []
    monkeypatch.setattr(fcntl, "flock", _flock_that_always_raises(code, seen))

    started = time.monotonic()
    with (
        pytest.raises(WriteLockRefusedError) as caught,
        WriteLock(lock, timeout=WRITE_LOCK_TIMEOUT_SECONDS).held(),
    ):
        pass  # pragma: no cover - the acquisition above must fail
    elapsed = time.monotonic() - started

    assert len(seen) == 1, (
        f"a refusal that cannot change was retried {len(seen)} times; the errno "
        f"{errno.errorcode[code]} says the filesystem will not take this lock, and "
        f"polling it only delays the same answer"
    )
    assert elapsed < 1.0, (
        f"the refusal took {elapsed:.1f}s to publish, so the operator still waits out "
        f"a timeout for a fault that was final when it arrived"
    )
    assert not isinstance(caught.value, WriteLockTimeoutError), (
        "the refusal is reported as a timeout, which tells the operator to wait for a "
        "process that does not exist"
    )
    remedy = caught.value.remedy
    assert f"ls -l {lock}" in remedy, (
        f"the remedy names no command that shows what is at the lock path, which is one "
        f"of the two things this errno leaves open: {remedy!r}"
    )
    assert f"df -h {lock.parent}" in remedy, (
        f"the remedy names no command that shows which filesystem holds the lock, which "
        f"is the other: {remedy!r}"
    )
    assert not remedy.startswith("Retry"), (
        f"the cure for {errno.errorcode[code]} opens by telling the operator to retry, "
        f"and this platform documents it as a fault about the descriptor or the "
        f"filesystem -- neither of which a retry changes: {remedy!r}"
    )
    # The affirmative sentence, not the phrase. `WriteLockTimeoutError` publishes
    # "Another Theurian process is writing." and the correct refusal here says
    # "*not* another Theurian process holding it" -- a substring key on the noun
    # phrase fires on the negation, which is the shape
    # `test_canonical_store_corruption.py`'s delete-remedy regex records about
    # its own anchoring.
    published = f"{caught.value}\n{remedy}"
    assert "Another Theurian process is writing" not in published, (
        f"the refusal still blames a process that does not exist: {published!r}"
    )


def test_a_flock_refusal_with_no_lock_record_offers_the_retry_first(
    lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ENOLCK``'s arm, and the reason ``WriteLockRefusedError`` has two (adv M-1).

    Every other non-contention errno is final: the descriptor is wrong, or the
    filesystem will not lock, and neither changes by waiting. ``ENOLCK`` is not
    -- where it is documented it is documented both ways, as an exhausted kernel
    lock table (which clears on its own) and as what a filesystem that cannot
    lock answers (which does not). This platform's ``man flock`` does not list it
    at all, which is why the arm names both possibilities instead of asserting
    one.

    So the cure has to lead with the free, reversible action and keep the
    filesystem check as the second clause. A single arm for every errno gets one
    of the two wrong whichever sentence it picks, and the first cut got this one
    wrong by telling the operator that waiting could not help.

    Still refused at the first attempt, not polled: "may clear on its own" is a
    statement about a *later* command, not a reason to spend this one's thirty
    seconds on a call that is answering immediately.
    """
    from theurian.infrastructure.sqlite.connection import (
        WRITE_LOCK_TIMEOUT_SECONDS,
        WriteLock,
        WriteLockRefusedError,
    )

    seen: list[int] = []
    monkeypatch.setattr(fcntl, "flock", _flock_that_always_raises(_RETRYABLE_REFUSAL_ERRNO, seen))

    with (
        pytest.raises(WriteLockRefusedError) as caught,
        WriteLock(lock, timeout=WRITE_LOCK_TIMEOUT_SECONDS).held(),
    ):
        pass  # pragma: no cover - the acquisition above must fail

    assert len(seen) == 1, (
        f"ENOLCK was polled {len(seen)} times; it is answered immediately and the "
        f"retry this arm offers is the operator's next command, not this one's loop"
    )
    remedy = caught.value.remedy
    assert remedy.startswith("Retry"), (
        f"the cure does not lead with the retry, and for an exhausted lock table that "
        f"is the whole cure: {remedy!r}"
    )
    assert f"df -h {lock.parent}" in remedy, (
        f"the cure offers only the retry, so an operator whose filesystem genuinely "
        f"cannot lock is left with a loop: {remedy!r}"
    )
    assert "waiting will not clear it" not in str(caught.value), (
        f"the message still asserts that waiting cannot help, which is the half of "
        f"this errno's meaning that a retry does address: {caught.value}"
    )


@pytest.mark.parametrize("code", _CONTENTION_ERRNOS, ids=errno.errorcode.get)
def test_contention_errnos_keep_polling_to_the_deadline(
    lock: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The other half of #423's classification, and the one a fix can break silently.

    ``EACCES`` and ``EAGAIN`` are what ``flock(LOCK_EX | LOCK_NB)`` returns while
    another open file description holds the lock, and the whole point of the
    timeout is to wait them out -- a holder that exits inside the window lets the
    acquisition through. A classifier that refused every ``OSError`` immediately
    would pass the test above and turn ordinary contention into an instant
    failure, so this pins that these two still poll.

    More than one call, rather than a specific count: the poll interval is an
    implementation detail and the property is that it retried at all.
    """
    from theurian.infrastructure.sqlite.connection import WriteLock, WriteLockTimeoutError

    seen: list[int] = []
    monkeypatch.setattr(fcntl, "flock", _flock_that_always_raises(code, seen))

    with pytest.raises(WriteLockTimeoutError), WriteLock(lock, timeout=0.2).held():
        pass  # pragma: no cover - the acquisition above must fail

    assert len(seen) > 1, (
        f"{errno.errorcode[code]} means another holder has it, and the acquisition "
        f"gave up after {len(seen)} attempt(s) instead of waiting out the timeout"
    )


def test_already_locked_is_what_makes_an_ordinary_caller_take_the_lock(
    database: Path, lock: Path
) -> None:
    """#468 round two: nothing pinned that ``already_locked=False`` (the default)
    is what makes an ordinary ``write_transaction`` caller -- ``migrate
    status``, ``rehearse_migration_set``, any future direct caller -- actually
    acquire the write lock. ``migrate apply``'s own call is the only caller
    that passes ``True``, having already taken the same lock itself.

    Holds ``lock`` from a second ``WriteLock`` object first -- the same
    flock-self-block shape :func:`test_a_second_writer_waits_rather_than_corrupting`
    above already uses. The default must then raise ``WriteLockTimeoutError``:
    it tries to acquire the held lock and cannot. ``already_locked=True`` must
    proceed despite the identical external hold, because it is the caller's
    assertion that it already holds the lock, and it skips acquisition
    entirely rather than contending for it.

    The first call below omits ``already_locked`` entirely, deliberately: a
    call that passed ``False`` explicitly would keep passing even if the
    *default* flipped to ``True``, since an explicit argument always wins
    over a changed default -- measured while writing this test, the earlier
    draft that spelled out ``already_locked=False`` stayed green after
    flipping the signature's own default to ``True``. Omitting it is what
    makes the assertion about the default and not merely about the ``False``
    branch's own behaviour.

    RED on a default flip (``already_locked: bool = True``) or on a caller
    that started passing ``True`` without actually holding the lock: either
    shape turns the first assertion below from a timeout into a silent
    success. Runs against the real ~30s ``WRITE_LOCK_TIMEOUT_SECONDS`` --
    ``write_transaction`` exposes no way to shorten it, and this file is
    already the one member of the narrow, deliberately strict
    ``WriteLock``-constructing population ``test_connection_claims.py``'s own
    ``WRITE_LOCK_EXERCISE`` names, so this belongs here rather than beside a
    shortcut around the real wait.
    """
    from theurian.infrastructure.sqlite.connection import WriteLock, WriteLockTimeoutError

    holder = WriteLock(lock, timeout=0.2)
    with holder.held():
        with pytest.raises(WriteLockTimeoutError), write_transaction(database, lock):
            pass  # pragma: no cover - the acquisition above must fail

        with write_transaction(database, lock, already_locked=True) as connection:
            connection.execute("SELECT 1")


# -- ADR-0017: schema version ----------------------------------------------


def test_schema_version_is_recorded_inside_the_database(database: Path) -> None:
    with closing(sqlite3.connect(database)) as raw, raw:
        row = raw.execute("SELECT schema_version FROM schema_metadata").fetchone()
    assert row[0] == SCHEMA_VERSION


def test_the_content_gate_rests_on_revision_title_and_body_being_not_null(
    database: Path,
) -> None:
    """The serve gate's fail-closed-on-`None` branch (T-23, GHSA-3f65) reads the
    current revision's ``title`` and ``body`` through a ``LEFT JOIN`` and treats a
    NULL in either as "cannot verify -> withhold". That branch is meant to fire
    only on a genuine join *miss*, never on a hit with one column present and the
    other NULL -- a state the schema forbids by making both columns ``NOT NULL``.
    Drop the ``NOT NULL`` on either and a half-present revision could read as
    unverifiable and silently withhold an approved row, so pin the constraint.
    """
    with closing(sqlite3.connect(database)) as raw, raw:
        not_null = {
            name: notnull
            for _cid, name, _type, notnull, _default, _pk in raw.execute(
                "PRAGMA table_info(knowledge_revisions)"
            )
        }
    assert not_null["title"] == 1, "knowledge_revisions.title must be NOT NULL"
    assert not_null["body"] == 1, "knowledge_revisions.body must be NOT NULL"


def test_a_foreign_schema_version_is_refused(database: Path) -> None:
    """#1330: a newer CLI's rebuild does not clear an older daemon's refusal."""
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = 999")

    with pytest.raises(SchemaVersionMismatchError) as exc:
        open_read_connection(database)

    assert exc.value.found == 999
    message = str(exc.value).lower()
    assert "restart" in message and "upgrade" in message
    assert "migrate apply" not in message


@pytest.mark.parametrize("opener", ["read", "write"])
def test_the_next_schema_version_is_refused_with_restart_and_upgrade(
    database: Path, tmp_path: Path, opener: str
) -> None:
    """#1330."""
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = ?", (SCHEMA_VERSION + 1,))

    with pytest.raises(SchemaVersionMismatchError) as exc:
        if opener == "read":
            open_read_connection(database).close()
        else:
            with write_transaction(database, tmp_path / "lock"):
                pass

    message = str(exc.value).lower()
    assert "restart" in message and "upgrade" in message
    assert "migrate apply" not in message


@pytest.mark.parametrize("found", [SCHEMA_VERSION - 1, 0])
def test_an_older_schema_version_keeps_the_rebuild_message(database: Path, found: int) -> None:
    """#1330."""
    with closing(sqlite3.connect(database)) as raw, raw:
        if found:
            raw.execute("UPDATE schema_metadata SET schema_version = ?", (found,))
        else:
            raw.execute("DELETE FROM schema_metadata")

    with pytest.raises(SchemaVersionMismatchError) as exc:
        open_read_connection(database)

    assert str(exc.value) == (
        f"{database.name} was written at schema version {found}, but this build uses "
        f"{SCHEMA_VERSION}. State databases are derived; rebuild with "
        "`theurian migrate apply` rather than migrating this file."
    )


def test_a_state_database_written_at_version_one_is_refused(database: Path) -> None:
    """Version 1 specifically -- the version every pre-fix state database carries.

    Not ``assert SCHEMA_VERSION == 2`` and not ``SCHEMA_VERSION - 1``: this pins
    the literal 1 because that is the version a build *before* the revision-reuse
    fix stamped into its state files, and the residual-disclosure closure rests on
    exactly this refusal. A state database an affected build derived may still hold
    the withheld body; the closure holds only because such a file is refused and
    rebuilt from the Git-tracked migrations rather than read in place, and the
    ``SCHEMA_VERSION`` bump to 2 is the mechanism that forces the rebuild. So
    reverting ``SCHEMA_VERSION`` to 1 -- which a version-agnostic
    ``== SCHEMA_VERSION`` check cannot see -- would make ``open_read_connection``
    accept the poisoned file, and this test is what goes RED when it does.
    """
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = 1")

    with pytest.raises(SchemaVersionMismatchError) as exc:
        open_read_connection(database)

    assert exc.value.found == 1
    assert "rebuild" in str(exc.value).lower()


def test_creating_over_an_existing_database_is_refused(database: Path) -> None:
    """Overwriting would discard a state another process may be reading."""
    with pytest.raises(FileExistsError):
        create_database(database, state_hash="b" * 64, engine_version=MIGRATION_ENGINE_VERSION)


def test_a_read_connection_cannot_write(database: Path) -> None:
    connection = open_read_connection(database)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM projects")
    finally:
        connection.close()


def test_a_state_database_written_at_version_three_is_refused(database: Path) -> None:
    """Version 3 specifically -- the version every pre-#117-fix state database carries.

    Not a relative check against ``SCHEMA_VERSION - 1``: this pins the literal 3
    because that is the version a build stamped before ``knowledge_revisions``'
    ``CHECK (valid_to > valid_from)`` was dropped, and the closure for #117 rests
    on this refusal exactly as the revision-reuse fix's did on the version-1
    refusal above. A state database an affected build derived may hold rows this
    build's own writer would refuse to append under the same schema (the CHECK
    is gone, but the writer never depended on it -- see the domain proof at
    ``test_valid_from_and_valid_to_are_written_only_through_validityperiod`` in
    ``tests/unit/``); the closure holds only because such a file is refused and
    rebuilt from the Git-tracked migrations rather than read in place, and the
    ``SCHEMA_VERSION`` bump to 4 is the mechanism that forces the rebuild. So
    reverting ``SCHEMA_VERSION`` to 3 -- which a version-agnostic
    ``== SCHEMA_VERSION`` check cannot see -- would make ``open_read_connection``
    accept a database this build's DDL no longer matches, and this test is what
    goes RED when it does.
    """
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = 3")

    with pytest.raises(SchemaVersionMismatchError) as exc:
        open_read_connection(database)

    assert exc.value.found == 3
    assert "rebuild" in str(exc.value).lower()


def test_a_state_database_written_at_version_four_is_refused(database: Path) -> None:
    """Version 4 specifically -- every state a Core without INV-6's guard built.

    A literal, as the version-1 and version-3 refusals above pin theirs: a v4
    state may hold a relation cycle no guard checked, and ADR-0040 decision 5's
    closure holds only because this refusal sends the guarded build to rebuild it.
    Reverting ``SCHEMA_VERSION`` to 4 is what turns this RED.
    """
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = 4")

    with pytest.raises(SchemaVersionMismatchError) as exc:
        open_read_connection(database)

    assert exc.value.found == 4
    assert "rebuild" in str(exc.value).lower()


def _apply(database: Path, lock: Path, migrations: MigrationSet) -> None:
    create_database(database, state_hash="b" * 64, engine_version=MIGRATION_ENGINE_VERSION)
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        MigrationEngine(FrozenClock(NOW), {}).apply(writer, PROJECT, migrations)


def test_a_v4_state_holding_a_supersession_cycle_is_refused_and_its_rebuild_raises(
    tmp_path: Path, lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0040 decision 5, *Why the guard ships with schema v5*: a guarded Core
    neither reads the cyclic state an unguarded one built nor rebuilds its set."""
    cyclic = MigrationSet.ordered(
        (
            Migration(
                migration_id=MIGRATION,
                created_at=NOW,
                author="engineer@example.com",
                operations=tuple(
                    AddRelation(source_item_id=ITEM, relation_type=kind, target_item_id=OTHER_ITEM)
                    for kind in (RelationType.SUPERSEDES, RelationType.SUPERSEDED_BY)
                ),
                checksum=ContentHash.of_text("cycle"),
                source_path="cycle.yaml",
            ),
        )
    )
    v4, v5 = tmp_path / "v4.sqlite", tmp_path / "v5.sqlite"
    with monkeypatch.context() as unguarded:
        unguarded.setattr(migration_engine, "refuse_relation_cycles", lambda _relations: None)
        _apply(v4, lock, cyclic)
    with closing(sqlite3.connect(v4)) as raw, raw:
        stored = raw.execute("SELECT relation_type FROM knowledge_relations ORDER BY 1").fetchall()
        raw.execute("UPDATE schema_metadata SET schema_version = 4")
    assert stored == [("superseded_by",), ("supersedes",)], "the unguarded engine stored the cycle"

    with pytest.raises(SchemaVersionMismatchError) as opened:
        open_read_connection(v4)
    with pytest.raises(RelationCycleError) as rebuilt:
        _apply(v5, lock, cyclic)

    assert opened.value.found == 4
    assert (rebuilt.value.relation_type, rebuilt.value.cycle) == (
        RelationType.SUPERSEDES,
        (ITEM, OTHER_ITEM),
    )


_OPS: dict[str, Callable[..., mg.Operation]] = {
    "sup": lambda a, b: AddRelation(a, RelationType.SUPERSEDES, b),
    "unsup": lambda a, b: mg.RemoveRelation(a, RelationType.SUPERSEDES, b),
    "dep": lambda a, b: mg.DeprecateItem(a, superseded_by=b),
    "item": lambda a: mg.CreateItem(a, KnowledgeKind.ARCHITECTURE, "backend", "o"),
    "alias": mg.AddAlias,
    "unalias": mg.RemoveAlias,
}
_LOOP = ("sup a x; alias x a",)
_ALIAS_CYCLES = [
    ("sup a b; sup b x; alias x a",),
    ("sup a b; sup b x", "alias x a"),
    _LOOP,
    ("item a; sup a b; dep a x; alias x b",),
    ("sup a b; sup b x; alias x c", "unalias x; alias x a"),
    ("sup y x; alias y a; alias x y",),
    ("item a; item b; dep a b; alias a b",),
]


def _op(text: str) -> mg.Operation:
    kind, *ids = text.split()
    return _OPS[kind](*map(ItemId, ids))


def _apply_steps(lock: Path, tmp_path: Path, steps: tuple[str, ...]) -> None:
    ops = [tuple(_op(t) for t in step.split(";")) for step in steps]
    migrations = tuple(
        Migration(
            MigrationId(f"01K1AAAAAA{i}1234567890ABCDE"), NOW, "e", o, ContentHash.of_text(f"{i}")
        )
        for i, o in enumerate(ops)
    )
    _apply(tmp_path / "s.sqlite", lock, MigrationSet.ordered(migrations))


_IDS = ["source", "later", "self-loop", "supersededBy", "retarget", "chain", "rename"]


@pytest.mark.parametrize("steps", _ALIAS_CYCLES, ids=_IDS)
def test_a_cycle_closed_through_an_alias_is_refused(
    tmp_path: Path, lock: Path, steps: tuple[str, ...]
) -> None:
    """INV-6 compares nodes and a served read resolves aliases: a literal-id guard applied these."""
    with pytest.raises(RelationCycleError):
        _apply_steps(lock, tmp_path, steps)


def test_an_alias_self_loop_names_its_stored_row_and_alias(tmp_path: Path, lock: Path) -> None:
    with pytest.raises(RelationCycleError, match=r"\): a supersedes x, alias x -> a$"):
        _apply_steps(lock, tmp_path, _LOOP)


def test_removing_the_row_the_message_lists_cures_the_cycle(tmp_path: Path, lock: Path) -> None:
    _apply_steps(lock, tmp_path, (*_LOOP, "unsup a x"))


def test_an_alias_another_project_stores_closes_no_cycle_in_this_one(
    tmp_path: Path, lock: Path
) -> None:
    """`_LOOP`'s two rows, one in each of two projects sharing the store."""
    database, other = tmp_path / "s.sqlite", ProjectId("other")
    create_database(database, state_hash="b" * 64, engine_version=MIGRATION_ENGINE_VERSION)

    for project_id, step in ((other, "alias x a"), (PROJECT, "sup a x")):
        with write_transaction(database, lock) as connection:
            writer = SqliteWriter(connection)
            writer.register_project(replace(_project(), project_id=project_id))
            migration = Migration(MIGRATION, NOW, "e", (_op(step),), ContentHash.of_text(step))
            MigrationEngine(FrozenClock(NOW), {}).apply(
                writer, project_id, MigrationSet.ordered((migration,))
            )

    with closing(sqlite3.connect(database)) as raw:
        stored = raw.execute("SELECT project_id, alias, item_id FROM knowledge_aliases").fetchall()
    assert stored == [("other", "x", "a")]


def _plant_an_undecodable_relation(database: Path, lock: Path) -> None:
    with write_transaction(database, lock) as connection:
        SqliteWriter(connection).register_project(_project())
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute(
            "INSERT INTO knowledge_relations VALUES (?, ?, 'no-such-relation', ?, NULL, ?)",
            (PROJECT.value, ITEM.value, OTHER_ITEM.value, NOW.isoformat()),
        )


def test_the_planted_relation_row_is_undecodable_at_the_builds_own_version(
    database: Path, lock: Path
) -> None:
    """The control for the test below, which would otherwise pass over a row any read decodes."""
    _plant_an_undecodable_relation(database, lock)

    with pytest.raises(StateDatabaseUnreadableError), SqliteCanonicalStore(database) as store:
        store.list_relations(RequestContext(project_id=PROJECT), ITEM)
    with pytest.raises(StateDatabaseUnreadableError), write_transaction(database, lock) as conn:
        SqliteWriter(conn).list_project_relations(PROJECT)


@pytest.mark.parametrize(
    ("stamped", "build"), [(4, 5), (5, 4)], ids=["v4 database, v5 build", "v5 database, v4 build"]
)
def test_a_database_of_the_other_version_is_refused_before_any_row_is_decoded(
    database: Path, lock: Path, monkeypatch: pytest.MonkeyPatch, stamped: int, build: int
) -> None:
    """ADR-0040 decision 4: per database, at open, never per row (#853).

    The v4 build is this one with ``SCHEMA_VERSION`` patched in both modules the
    open reads it from: ``schema``, whose ``is_supported`` compares, and
    ``connection``, which reports what it expected.
    """
    _plant_an_undecodable_relation(database, lock)
    with closing(sqlite3.connect(database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = ?", (stamped,))
    for module in (schema, opener):
        monkeypatch.setattr(module, "SCHEMA_VERSION", build)

    with pytest.raises(SchemaVersionMismatchError) as read, SqliteCanonicalStore(database) as store:
        store.list_relations(RequestContext(project_id=PROJECT), ITEM)
    with pytest.raises(SchemaVersionMismatchError) as write, write_transaction(database, lock) as c:
        SqliteWriter(c).list_project_relations(PROJECT)

    assert (read.value.found, read.value.expected) == (stamped, build)
    assert (write.value.found, write.value.expected) == (stamped, build)


# -- #117: the CHECK is gone; INV-4 owns the window's ordering --------------


def test_a_mixed_offset_window_the_domain_accepts_applies_without_a_check_violation(
    database: Path, lock: Path
) -> None:
    """A domain-valid window the dropped SQL ``CHECK`` used to refuse (#117).

    ``valid_from``/``valid_to`` are stored as ``datetime.isoformat()`` verbatim --
    the author's own offset, never normalised to UTC -- so the ``CHECK`` this
    schema version drops used to compare them as TEXT. A window whose
    ``valid_to`` is genuinely *later* in instant terms can still sort earlier
    lexicographically: ``2031-01-01T00:00:00+00:00`` (the instant
    2031-01-01T00:00Z) is nine hours after ``2031-01-01T00:00:00+09:00`` (the
    instant 2030-12-31T15:00Z), and yet ``'...+00:00' < '...+09:00'`` as
    strings. ``ValidityPeriod.__post_init__`` (INV-4) accepts this window -- it
    compares aware ``datetime``\\s, which order by instant -- so before the
    ``CHECK`` was dropped, ``append_revision`` raised ``sqlite3.IntegrityError``
    for a window the domain had already approved: reproduced by running this
    test against the schema this commit replaces, where it fails with exactly
    that exception rather than the assertions below.
    """
    revision = replace(
        _revision(),
        validity=ValidityPeriod(
            valid_from=datetime.fromisoformat("2031-01-01T00:00:00+09:00"),
            valid_to=datetime.fromisoformat("2031-01-01T00:00:00+00:00"),
        ),
    )

    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.append_revision(revision)
        writer.put_item(_item().with_revision(revision))

    with SqliteCanonicalStore(database) as store:
        loaded = store.get_revision(RequestContext(project_id=PROJECT), REV_1)

    assert loaded is not None
    assert loaded.validity.valid_to == revision.validity.valid_to, (
        "the window round-tripped through a store that no longer refuses it"
    )


# -- Relations and aliases -------------------------------------------------


def test_relations_are_traversable_in_both_directions(database: Path, lock: Path) -> None:
    successor = ItemId("architecture.auth-policy-v2")

    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.add_relation(
            KnowledgeRelation(
                project_id=PROJECT,
                source_item_id=successor,
                relation_type=RelationType.SUPERSEDES,
                target_item_id=ITEM,
                created_at=NOW,
            )
        )

    with SqliteCanonicalStore(database) as store:
        context = RequestContext(project_id=PROJECT)
        from_target = store.list_relations(context, ITEM)
        from_source = store.list_relations(context, successor)

    # Stored once, traversable both ways: a caller never has to know which
    # direction the author happened to write.
    assert from_source[0].relation_type is RelationType.SUPERSEDES
    assert from_target[0].relation_type is RelationType.SUPERSEDED_BY
    assert from_target[0].source_item_id == ITEM


def test_an_alias_resolves_to_its_item(database: Path, lock: Path) -> None:
    """Renaming without aliases silently breaks every past citation."""
    old = ItemId("architecture.old-auth")

    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        revision = _revision()
        writer.append_revision(revision)
        writer.put_item(_item().with_revision(revision))
        writer.add_alias(
            KnowledgeAlias(alias=old, item_id=ITEM, project_id=PROJECT, created_at=NOW)
        )

    with SqliteCanonicalStore(database) as store:
        resolved = store.get_item(RequestContext(project_id=PROJECT), old)

    assert resolved is not None
    assert resolved.item_id == ITEM


# -- ADR-0040 decisions 3 and 4: traceability edges and the walk record -----


def test_a_traceability_edge_round_trips_every_field(database: Path, lock: Path) -> None:
    """`source_commit` is a column of its own beside the anchors' commits, and
    `relation_type` must come back the closed enum, not a string equal to it."""
    # The higher edge_id sorts first by rowid and by both indexes, so only
    # `ORDER BY edge_id` puts `other` first.
    edge = TraceabilityEdge(
        edge_id=EdgeId("01K1DEFEDG01234567890ABCDF"),
        project_id=PROJECT,
        source=TraceNode(TraceNodeType.CODE, "services/auth/token.py"),
        relation_type=RelationType.RELATED_TO,
        target=TraceNode(TraceNodeType.KNOWLEDGE, ITEM.value),
        evidence=(ANCHOR, SourceAnchor(provider="git", source_uri="git://demo/b.md")),
        confidence=0.75,
        created_at=NOW,
        source_commit="c" * 64,
    )
    other = replace(
        edge,
        edge_id=EdgeId("01K1DEFEDG01234567890ABCDE"),
        source=TraceNode(TraceNodeType.TEST, "tests/test_token.py"),
        target=TraceNode(TraceNodeType.KNOWLEDGE, OTHER_ITEM.value),
        source_commit="d" * 40,
    )
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.add_traceability_edge(edge)
        writer.add_traceability_edge(other)

    context = RequestContext(project_id=PROJECT)
    with SqliteCanonicalStore(database) as store:
        listed = store.list_traceability_edges(context)
        by_source = store.list_traceability_edges(context, source=other.source)
        by_target = store.list_traceability_edges(context, target=edge.target)

    assert listed == (other, edge)
    assert {type(loaded.relation_type) for loaded in listed} == {RelationType}
    assert (by_source, by_target) == ((other,), (edge,))


def test_an_edge_filter_matches_the_literal_knowledge_id_and_resolves_no_alias(
    database: Path, lock: Path
) -> None:
    """ADR-0040 decision 3: "Collection resolves no alias" (:475). Resolution is #1034's
    reachability step (:625-627); a store that resolved here would answer for it."""
    old = ItemId("architecture.old-auth")
    into = TraceabilityEdge(
        edge_id=EdgeId("01K1DEFEDG01234567890ABCDE"),
        project_id=PROJECT,
        source=TraceNode(TraceNodeType.CODE, "services/auth/token.py"),
        relation_type=RelationType.RELATED_TO,
        target=TraceNode(TraceNodeType.KNOWLEDGE, old.value),
        evidence=(ANCHOR,),
        confidence=0.75,
        created_at=NOW,
        source_commit="c" * 40,
    )
    out = replace(
        into, edge_id=EdgeId("01K1DEFEDG01234567890ABCDF"), source=into.target, target=into.source
    )
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        revision = _revision()
        writer.append_revision(revision)
        writer.put_item(_item().with_revision(revision))
        writer.add_alias(
            KnowledgeAlias(alias=old, item_id=ITEM, project_id=PROJECT, created_at=NOW)
        )
        writer.add_traceability_edge(into)
        writer.add_traceability_edge(out)

    context = RequestContext(project_id=PROJECT)
    new = TraceNode(TraceNodeType.KNOWLEDGE, ITEM.value)
    with SqliteCanonicalStore(database) as store:
        aliased = store.get_item(context, old)
        by_target = tuple(
            store.list_traceability_edges(context, target=n) for n in (new, into.target)
        )
        by_source = tuple(
            store.list_traceability_edges(context, source=n) for n in (new, out.source)
        )

    assert aliased is not None and aliased.item_id == ITEM, "the fixture's alias resolves"
    assert (by_target, by_source) == (((), (into,)), ((), (out,)))


_DEPTH_NEEDS_A_COMMIT: Final = "(walk_commit IS NULL) = (walk_depth_bounded IS NULL)"
_BUDGET_NEEDS_A_COMMIT: Final = "(walk_commit IS NULL) = (walk_budget_bounded IS NULL)"
_FLAG: Final = "walk_%s_bounded IN (0, 1)"
_DIGESTS_NEED_A_COMMIT: Final = (
    "walk_commit IS NOT NULL OR (walk_shallow_digest IS NULL AND walk_capped_digest IS NULL)"
)


def test_a_new_state_records_no_walk_and_accepts_a_coherent_one(database: Path) -> None:
    with closing(sqlite3.connect(database)) as raw, raw:
        fresh = raw.execute(
            "SELECT walk_commit, walk_shallow_digest, walk_depth_bounded, walk_budget_bounded, "
            "walk_capped_digest FROM schema_metadata"
        ).fetchone()
        raw.execute(
            "UPDATE schema_metadata SET walk_commit = 'c', walk_depth_bounded = 1, "
            "walk_budget_bounded = 0"
        )
        raw.execute(
            "UPDATE schema_metadata SET walk_shallow_digest = 's', walk_capped_digest = 'x'"
        )

    assert fresh == (None,) * 5


@pytest.mark.parametrize(
    ("assignment", "check"),
    [
        ("walk_depth_bounded = 0", _DEPTH_NEEDS_A_COMMIT),
        ("walk_commit = 'c', walk_budget_bounded = 0", _DEPTH_NEEDS_A_COMMIT),
        ("walk_budget_bounded = 0", _BUDGET_NEEDS_A_COMMIT),
        ("walk_commit = 'c', walk_depth_bounded = 0", _BUDGET_NEEDS_A_COMMIT),
        ("walk_shallow_digest = 's'", _DIGESTS_NEED_A_COMMIT),
        ("walk_capped_digest = 'x'", _DIGESTS_NEED_A_COMMIT),
        ("walk_commit = 'c', walk_depth_bounded = 2, walk_budget_bounded = 0", _FLAG % "depth"),
        ("walk_commit = 'c', walk_depth_bounded = 0, walk_budget_bounded = 2", _FLAG % "budget"),
    ],
)
def test_an_incoherent_walk_record_is_refused_by_its_own_check(
    database: Path, assignment: str, check: str
) -> None:
    """Each assignment breaks exactly one CHECK, so the one SQLite names is the one under test."""
    with (
        closing(sqlite3.connect(database)) as raw,
        pytest.raises(sqlite3.IntegrityError) as refused,
    ):
        raw.execute(f"UPDATE schema_metadata SET {assignment}")  # noqa: S608 - the parameters above

    assert str(refused.value) == f"CHECK constraint failed: {check}"


# -- Project isolation -----------------------------------------------------


def test_a_query_never_crosses_a_project_boundary(database: Path, lock: Path) -> None:
    """SEC-13, at the storage layer."""
    other = ProjectId("other-service")

    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        revision = _revision()
        writer.append_revision(revision)
        writer.put_item(_item().with_revision(revision))

    with SqliteCanonicalStore(database) as store:
        assert store.get_item(RequestContext(project_id=other), ITEM) is None
        assert store.get_revision(RequestContext(project_id=other), REV_1) is None
        assert store.list_items(RequestContext(project_id=other)) == ()


OTHER_PROJECT: Final = ProjectId("other-service")


def test_a_revision_cannot_be_moved_out_from_under_the_item_pointing_at_it(
    database: Path, lock: Path
) -> None:
    """#24. The item -> revision pointer is scoped the way every read of it is.

    `knowledge_items.current_revision_id` used to reference `knowledge_revisions
    (revision_id)` alone, while `get_revision` and `list_revisions` both filter on
    `project_id` as well. The two never met: a revision whose `project_id` moved
    -- what a project id changing over an unchanged root does -- left the item
    pointing at a row its own project-scoped read could no longer see, and
    `PRAGMA foreign_key_check` reported the database as satisfied. Schema version
    3 makes the key composite, so SQLite refuses the move instead.

    **Both arms, because "refused" alone is satisfied by a key that refuses
    everything.** The stranding UPDATE must fail and the harmless one -- the same
    statement over a revision no item points at -- must still succeed. Revert the
    foreign key to `REFERENCES knowledge_revisions(revision_id)` and the first
    arm goes RED; widen it to something that refuses any move and the second does.

    **The destination project is registered first, and that is load-bearing
    rather than tidy.** `knowledge_revisions.project_id` also references
    `projects`, so an UPDATE to an unregistered id is refused by *that* key on
    every build this repository has ever had -- the arm would pass with the
    composite key reverted, testing nothing. Registering `other-service` leaves
    the pointer's own key as the only thing that can refuse.

    Run on a real writer connection through `write_transaction`, which is where
    the enforcement has to hold: `foreign_keys` is a per-connection pragma in
    SQLite, so a key the writer's own connection does not enforce is not enforced
    at all.
    """
    stranded = _revision(REV_2, "nothing points at this one")
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.register_project(replace(_project(), project_id=OTHER_PROJECT))
        pointed_at = _revision()
        writer.append_revision(pointed_at)
        writer.append_revision(stranded)
        writer.put_item(_item().with_revision(pointed_at))
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1, (
            "the writer's connection does not enforce foreign keys, so neither arm below "
            "measures the schema"
        )

    with (
        pytest.raises(sqlite3.IntegrityError),
        write_transaction(database, lock) as connection,
    ):
        connection.execute(
            "UPDATE knowledge_revisions SET project_id = ? WHERE revision_id = ?",
            (OTHER_PROJECT.value, REV_1.value),
        )

    with write_transaction(database, lock) as connection:
        moved = connection.execute(
            "UPDATE knowledge_revisions SET project_id = ? WHERE revision_id = ?",
            (OTHER_PROJECT.value, REV_2.value),
        ).rowcount
    assert moved == 1, (
        "a revision no item points at must still be movable, or the arm above is satisfied by a "
        "key that refuses every write to this column"
    )

    with SqliteCanonicalStore(database) as store:
        item = store.get_item(RequestContext(project_id=PROJECT), ITEM)
        assert item is not None and item.current_revision_id == REV_1
        assert store.get_revision(RequestContext(project_id=PROJECT), REV_1) is not None, (
            "the pointer must still resolve inside its own project -- the stranding this key "
            "prevents is exactly a pointer whose project-scoped read comes back empty"
        )


def test_an_edge_filter_matches_the_whole_endpoint_inside_the_callers_project(
    database: Path, lock: Path
) -> None:
    """SEC-13, and an endpoint is its type and id together: `n` is both a CODE and a TEST node
    here, and the foreign edge shares the CODE one."""
    code, test = TraceNode(TraceNodeType.CODE, "n"), TraceNode(TraceNodeType.TEST, "n")
    forward = TraceabilityEdge(
        edge_id=EdgeId("01K1DEFEDG01234567890ABCD1"),
        project_id=PROJECT,
        source=code,
        relation_type=RelationType.RELATED_TO,
        target=test,
        evidence=(ANCHOR,),
        confidence=0.75,
        created_at=NOW,
        source_commit="c" * 40,
    )
    back = replace(forward, edge_id=EdgeId("01K1DEFEDG01234567890ABCD2"), source=test, target=code)
    to_item = replace(
        forward,
        edge_id=EdgeId("01K1DEFEDG01234567890ABCD3"),
        target=TraceNode(TraceNodeType.KNOWLEDGE, ITEM.value),
    )
    foreign = replace(
        forward,
        edge_id=EdgeId("01K1DEFEDG01234567890ABCD4"),
        project_id=OTHER_PROJECT,
        target=TraceNode(TraceNodeType.KNOWLEDGE, "architecture.foreign-policy"),
    )
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.register_project(replace(_project(), project_id=OTHER_PROJECT))
        for edge in (forward, back, to_item, foreign):
            writer.add_traceability_edge(edge)

    context = RequestContext(project_id=PROJECT)
    with SqliteCanonicalStore(database) as store:
        theirs = store.list_traceability_edges(
            RequestContext(project_id=OTHER_PROJECT), target=foreign.target
        )
        listed = store.list_traceability_edges(context)
        by_source = tuple(store.list_traceability_edges(context, source=n) for n in (code, test))
        by_target = tuple(
            store.list_traceability_edges(context, target=n) for n in (code, test, foreign.target)
        )
        both = store.list_traceability_edges(context, source=code, target=test)

    assert theirs == (foreign,), "the foreign edge is written, and its own project reads it"
    assert listed == (forward, back, to_item)
    assert by_source == ((forward, to_item), (back,))
    assert by_target == ((back,), (forward,), ())
    assert both == (forward,)


# -- Migration history -----------------------------------------------------


def test_migration_history_records_order_and_checksums(database: Path, lock: Path) -> None:
    second = MigrationId("01K1BBBBBB01234567890ABCDE")
    # Real digests, because the read side now refuses anything that is not one:
    # the only production writer is `MigrationEngine.apply` passing
    # `migration.checksum.value`, and a placeholder here was testing a round
    # trip that cannot happen.
    first_checksum = ContentHash.of_text("one").value
    second_checksum = ContentHash.of_text("two").value

    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.record_migration(PROJECT, MIGRATION, first_checksum, NOW)
        writer.record_migration(PROJECT, second, second_checksum, NOW)

    with SqliteCanonicalStore(database) as store:
        history = store.applied_migrations(PROJECT)

    assert history == ((MIGRATION, first_checksum), (second, second_checksum))


def test_list_items_never_filters_by_validity(database: Path, lock: Path) -> None:
    """FR-R1's validity axis is not this store's job (#63 phase 2, CRITICAL
    finding in review round 1 of PR #112).

    An earlier version gave ``list_items`` a ``current_at`` parameter that
    filtered in SQL, comparing a stored ``valid_from``/``valid_to`` against a
    bound moment as SQLite TEXT -- silently wrong whenever the two were
    authored in different UTC offsets, since that comparison is lexicographic
    over the ISO-8601 string rather than over the absolute instant it names.
    Deleted rather than fixed in place: both `knowledge.search` answer paths
    now apply ``ValidityPeriod.contains`` in Python instead --
    ``CanonicalVisibility.at_moment`` on the ranked path (deliberately *after*
    the depth-doubling loop that ``cleared`` drives, so a caller-chosen moment
    cannot bias that loop's own retriever-call count; see that method's
    docstring for the CRITICAL finding this closes) and a plain
    ``item.validity.contains`` check inside ``mcp.search._scan`` on the
    unranked fallback. Neither reaches this store, which is what this test
    pins: every item is returned, whatever its validity window, always.
    """
    always = replace(
        _item(), item_id=ItemId("architecture.always"), validity=ValidityPeriod(valid_from=NOW)
    )
    later = replace(
        _item(),
        item_id=ItemId("architecture.later"),
        validity=ValidityPeriod(valid_from=NOW + timedelta(days=365)),
    )
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.put_item(always)
        writer.put_item(later)

    with SqliteCanonicalStore(database) as store:
        items = store.list_items(RequestContext(project_id=PROJECT))

    assert {i.item_id.value for i in items} == {"architecture.always", "architecture.later"}, (
        "an item not yet valid is still listed -- this store has no concept of "
        "`current_at` to exclude it with"
    )


@pytest.mark.parametrize(
    ("statuses", "sensitivities", "axis"),
    [
        (frozenset[KnowledgeStatus](), frozenset(Sensitivity), "statuses"),
        (SURFACEABLE_STATUSES, frozenset[Sensitivity](), "sensitivities"),
        (frozenset[KnowledgeStatus](), frozenset[Sensitivity](), "both"),
    ],
    ids=["empty-statuses", "empty-sensitivities", "both-empty"],
)
def test_list_items_by_status_short_circuits_an_empty_set_without_a_query(
    database: Path,
    lock: Path,
    statuses: frozenset[KnowledgeStatus],
    sensitivities: frozenset[Sensitivity],
    axis: str,
) -> None:
    """SEC-13, T-17, #158, #119. An empty set on either axis: no items, via no query.

    ``list_items_by_status`` builds ``status IN (?, ?, ...)`` and ``sensitivity IN
    (?, ?, ...)`` with one placeholder per member, so an empty set on either axis
    would build ``IN ()``. The ``if not statuses or not sensitivities: return ()``
    guard short-circuits before that statement is ever assembled. Neither arm is
    reachable from ``_scan`` today -- the resolved surfaceable set always contains
    ``approved``, and ``AuthorizationGrant`` refuses at construction to hold an
    empty sensitivity set -- so nothing else exercises them: the adversarial
    reviewer mutated the original guard to ``if statuses is None:`` and the whole
    suite stayed green, because an empty ``frozenset`` is not ``None`` and falls
    straight through to build ``IN ()``.

    Both arms are parametrised, because a guard written as ``if not statuses:``
    alone passes the first case and lets the second build ``sensitivity IN ()`` --
    the exact half-fix a single-axis test cannot see.

    Why this asserts *no statement ran* and not merely *the result is empty*: on
    this SQLite build ``IN ()`` does not raise -- it evaluates to false and
    returns zero rows -- so ``result == ()`` holds under the mutation too and would
    not catch it. Verified: with the guard mutated to ``if statuses is None:`` this
    test goes RED only on the ``statements == []`` assertion, having recorded the
    ``... status IN () ...`` statement the mutant let through. The empty-result
    assertion is kept for its own sake (the contract is "no items"), but the
    statement-capture assertion is the one that is load-bearing, so it must not be
    relaxed to a bare ``result == ()``.
    """
    approved = replace(
        _item(), item_id=ItemId("architecture.approved"), status=KnowledgeStatus.APPROVED
    )
    draft = replace(_item(), item_id=ItemId("architecture.draft"), status=KnowledgeStatus.DRAFT)
    rejected = replace(
        _item(), item_id=ItemId("architecture.rejected"), status=KnowledgeStatus.REJECTED
    )
    with write_transaction(database, lock) as connection:
        writer = SqliteWriter(connection)
        writer.register_project(_project())
        writer.put_item(approved)
        writer.put_item(draft)
        writer.put_item(rejected)

    # Watch the exact statements the store hands to its reader. The store is
    # entered first so its connection opens before the spy is installed -- that
    # open does not go through `_read_all`, so an empty capture means the method
    # itself issued no read.
    statements: list[str] = []
    real_read_all = SqliteCanonicalStore._read_all

    def spy(
        store: SqliteCanonicalStore,
        sql: str,
        parameters: tuple[str, ...],
        mapper: object,
    ) -> tuple[object, ...]:
        statements.append(sql)
        return real_read_all(store, sql, parameters, mapper)  # type: ignore[arg-type]

    with SqliteCanonicalStore(database) as store, pytest.MonkeyPatch.context() as patch:
        patch.setattr(SqliteCanonicalStore, "_read_all", spy)
        result = store.list_items_by_status(
            RequestContext(project_id=PROJECT), statuses=statuses, sensitivities=sensitivities
        )

    assert result == (), (
        f"an empty {axis} set must resolve to no items; the store returned {result!r} instead"
    )
    assert statements == [], (
        f"the empty {axis} set reached the store's reader, so it built `IN ()` on that "
        f"axis -- a predicate that silently matches nothing rather than raising. The "
        f"`if not statuses or not sensitivities` short-circuit is gone or covers only "
        f"one axis. Statements run: {statements!r}"
    )


# -- Session lifetime ------------------------------------------------------


def test_entering_a_read_session_opens_before_the_first_read(database: Path) -> None:
    """`CanonicalReadSession.__enter__` acquires the handle, and it is timed.

    Not tidiness about `__exit__` having something to close. `ResultGate` opens
    one of these, ranks through it, and shows the caller none of what the
    canonical store withheld -- so a session that connected at its *first read*
    charged `sqlite3.connect`, the pragmas and the schema-version check only to
    requests that found something, and "found something" is exactly the fact a
    `count: 0` response is refusing to state.

    `CanonicalVisibility.cleared` is a comprehension, so zero rows means zero
    `get_item` calls and, before this, zero connections. Measured on a
    61-document Japanese corpus: one ordinary `knowledge.search` classified a
    probe against a one-character-different control 88.3% of the time, +0.60 ms
    at the median, and six characters of a credential no response contains came
    back in 836 calls with the body never read. Opening in `__enter__` takes the
    same measurement to 57.8%, which is chance.

    Asserted on the private attribute deliberately: the observable this closes
    *is* whether a connection exists, so a public proxy for it would be a proxy
    for the wrong thing. `return self` restores the leak and fails here.
    """
    with SqliteCanonicalStore(database) as store:
        assert store._connection is not None, "the handle is acquired on entry, not on first read"
        opened = store._connection

        # A whole session that reads nothing -- the shape a query matching no
        # indexed chunk takes -- must still have paid for the connection.
        assert store._connection is opened

    assert store._connection is None, "and released on exit"


def test_a_read_session_reports_a_missing_database_when_it_is_opened(tmp_path: Path) -> None:
    """Eager opening moves this error to the `with`, so the remedy is named there.

    A consequence of the change above rather than a separate decision, recorded
    because it changes *where* a caller sees the failure: it used to surface at
    whichever read happened to run first, which on a search that matched nothing
    was never.
    """
    with (
        pytest.raises(FileNotFoundError, match="No state database at"),
        SqliteCanonicalStore(tmp_path / "absent.sqlite"),
    ):
        pass  # pragma: no cover - the context manager raises on entry
