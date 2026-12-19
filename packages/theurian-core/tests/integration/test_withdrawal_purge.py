"""The withdrawal-triggered purge use case (ADR-0024 decision 5, issue #15).

`test_index_purge.py` holds the property a *purge* has -- that a purged build
answers as if the withdrawn rows had never been indexed. This file holds the
orchestration around it: resolving the published pointer, refusing an index it
cannot read, publishing the purged build with an atomic swap, and -- the half a
review has to see -- leaving the previously published build serving when the
purge raises, because the withdrawal is already committed and the apply must not
report itself failed.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from theurian.application import project_service
from theurian.application.migration_engine import WithdrawalCandidate
from theurian.application.project_service import (
    ProjectPaths,
    read_active_index_pointer,
    write_active_index_pointer,
)
from theurian.application.withdrawal_purge import (
    INDEX_UNUSABLE,
    NO_PUBLISHED_INDEX,
    NO_WITHDRAWAL,
    NOTHING_TO_PURGE,
    PURGE_FAILED_REMEDY,
    PURGE_FAILED_UNTAINTED_REMEDY,
    PurgeableIndex,
    WithdrawalPurge,
    publish_purge_for_withdrawal,
)
from theurian.domain.chunking import Chunk, IndexableChunk
from theurian.domain.enums import KnowledgeStatus, Sensitivity
from theurian.infrastructure.determinism import UlidGenerator
from theurian.infrastructure.sqlite.index_purge import IndexPurgeError
from theurian.infrastructure.sqlite.index_store import IndexUnreadableError, SqliteIndexStore
from theurian.mcp.search import Fallback, _published_index

pytestmark = pytest.mark.integration

PROJECT = "demo"

#: The disclosure flavor every pointer in this file records, and the one the
#: purge must carry forward unchanged. All four levels -- the flavor a build
#: under the shipped default profile has -- because nothing here is about the
#: ceiling itself; what is about the ceiling is that a purge may not invent one
#: (`publish_purge_for_withdrawal`, #119 phase 3).
EVERY_SENSITIVITY = frozenset(Sensitivity)


def _deprecated_candidates(revision_ids: Sequence[str]) -> list[WithdrawalCandidate]:
    """One deprecated single-revision item per id -- non-holdable at any flavor.

    Lets a test name exactly the revisions it wants purged: a deprecated item's
    revisions are withheld whether or not the index holds drafts, so neither axis
    of the flavor enters and the purge set is precisely ``revision_ids``.
    ``internal`` is the class every pointer in this file records as indexed, so the
    disclosure axis withholds nothing on its own and the status does all the work
    (#119, ADR-0025 part 2).
    """
    return [
        WithdrawalCandidate(
            status=KnowledgeStatus.DEPRECATED,
            sensitivity=Sensitivity.INTERNAL,
            current_revision_id=revision_id,
            revision_ids=(revision_id,),
        )
        for revision_id in revision_ids
    ]


#: A withheld document ten times the corpus mean, so its removal moves `avgdl`
#: measurably -- the length-normalisation channel T-17a rests on (ADR-0024).
ORDINARY_BODY = (
    "Retention and isolation are decided per namespace. Authentication tokens "
    "rotate on restart. The quarantine ledger records every attempt. "
)
LONG_BODY = ORDINARY_BODY * 10
ORDINARY = 40
WITHDRAWN = 6
QUERIES = ("retention isolation", "authentication token", "quarantine ledger")

BUILD_ID = "01K1SRCAAA01234567890ABCDE"
STATE_HASH = "a" * 64


def _indexable(revision: str, text: str) -> IndexableChunk:
    return IndexableChunk(
        chunk=Chunk(chunk_id=f"{revision}#0", ordinal=0, text=text, heading=""),
        project_id=PROJECT,
        item_id=f"architecture.{revision}",
        revision_id=revision,
        served_content_sha256=f"body-of-{revision}",
        status="approved",
        sensitivity="internal",
        trust_level="reviewed",
    )


def _corpus(*, include_withdrawn: bool) -> tuple[list[IndexableChunk], list[str]]:
    chunks = [
        _indexable(f"keep-{n:03d}", f"{ORDINARY_BODY} paragraph {n}.") for n in range(ORDINARY)
    ]
    withdrawn: list[str] = []
    if include_withdrawn:
        for n in range(WITHDRAWN):
            revision = f"gone-{n:03d}"
            withdrawn.append(revision)
            chunks.append(_indexable(revision, f"{LONG_BODY} paragraph {n}."))
    # Sorted by chunk id so both corpora insert the shared rows in the same order:
    # FTS5 keys on the implicit rowid, so a different order would make two indexes
    # differ for a reason that is not the purge.
    return sorted(chunks, key=lambda c: c.chunk.chunk_id), withdrawn


def _build(path: Path, *, include_withdrawn: bool, build_id: str = BUILD_ID) -> list[str]:
    store = SqliteIndexStore(path)
    store.create(index_build_id=build_id, state_hash=STATE_HASH)
    chunks, withdrawn = _corpus(include_withdrawn=include_withdrawn)
    store.add_chunks(chunks)
    return withdrawn


def _paths(tmp_path: Path) -> ProjectPaths:
    paths = ProjectPaths.of(tmp_path)
    paths.state.mkdir(parents=True, exist_ok=True)
    return paths


def _publish_source(paths: ProjectPaths, *, include_withdrawn: bool) -> list[str]:
    """Build a source index holding the corpus, and point the project at it."""
    withdrawn = _build(paths.index_for(BUILD_ID), include_withdrawn=include_withdrawn)
    write_active_index_pointer(
        paths,
        index_build_id=BUILD_ID,
        state_hash=STATE_HASH,
        project_id=PROJECT,
        indexes_unapproved=False,
        indexed_sensitivities=EVERY_SENSITIVITY,
    )
    return withdrawn


def _ranking(store: SqliteIndexStore, query: str) -> list[tuple[str, float]]:
    return [
        (row.chunk_id, round(row.score, 10))
        for row in store.search_lexical(
            query,
            project_id=PROJECT,
            limit=100_000,
            include_unapproved=False,
            visible_sensitivities=EVERY_SENSITIVITY,
        ).rows
    ]


def _published_store(paths: ProjectPaths) -> SqliteIndexStore:
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    return SqliteIndexStore(paths.index_for(str(payload["indexBuildId"])))


def test_a_purge_publishes_a_build_that_answers_as_if_the_rows_were_never_indexed(
    tmp_path: Path,
) -> None:
    """The T-17a property, reached through the use case rather than `purge_into`.

    A stale index that still holds the withdrawn rows reorders the visible ones
    against a fresh index that never did -- that is the leak. After the purge the
    published build must rank identically to the fresh one, chunk ids and scores.
    The `stale` control (the pre-purge source) is asserted *different*, or the
    equality is satisfied by a purge that deleted nothing.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    fresh = SqliteIndexStore(tmp_path / "fresh.sqlite")
    fresh.create(index_build_id="01K1FRSHAA01234567890ABCDE", state_hash=STATE_HASH)
    fresh.add_chunks(_corpus(include_withdrawn=False)[0])
    stale_source = SqliteIndexStore(paths.index_for(BUILD_ID))

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.published is True
    assert outcome.removed == WITHDRAWN
    purged = _published_store(paths)
    for query in QUERIES:
        assert _ranking(purged, query) == _ranking(fresh, query), (
            f"the purged build must answer {query!r} as the fresh one does"
        )
        assert _ranking(stale_source, query) != _ranking(fresh, query), (
            f"or the {query!r} control never moved and the equality proves nothing"
        )


def test_the_pointer_swaps_to_the_new_build_and_the_old_file_stays(tmp_path: Path) -> None:
    """A purge is a build: a new file, then an atomic pointer swap (ADR-0024).

    The old build's file is not deleted here -- publishing never reclaims
    (ADR-0024 point 6) -- so a request already reading it finishes. The pointer,
    though, must now name the new build, and it must preserve the source's state
    hash rather than advance it.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["indexBuildId"] == outcome.index_build_id != BUILD_ID
    assert paths.index_for(BUILD_ID).is_file(), "the superseded build is not reclaimed by a purge"
    assert payload["stateHash"] == STATE_HASH, (
        "a purge removes rows; it does not rebuild, so the state hash is preserved"
    )
    assert payload["projectId"] == PROJECT
    assert payload["indexesUnapproved"] is False


def test_an_empty_withdrawal_publishes_nothing(tmp_path: Path) -> None:
    """The caller is expected to skip this, and the use case refuses it anyway."""
    paths = _paths(tmp_path)
    _publish_source(paths, include_withdrawn=True)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=[],
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=NO_WITHDRAWAL)
    assert read_active_index_pointer(paths).payload == {
        "indexBuildId": BUILD_ID,
        "stateHash": STATE_HASH,
        "projectId": PROJECT,
        "indexesUnapproved": False,
        "indexedSensitivities": ["public", "internal", "confidential", "restricted"],
        # Written on every publish since GHSA-97q9-xxfg-33r6: `false` on a clean
        # build, so no reader branches on the key's absence. The empty withdrawal
        # still publishes nothing -- this is the source pointer, unchanged.
        "purgeFailed": False,
    }


def test_no_published_index_is_a_state_not_a_failure(tmp_path: Path) -> None:
    """A project that never built an index has nothing holding the withdrawn rows."""
    paths = _paths(tmp_path)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["gone-000"]),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=NO_PUBLISHED_INDEX)


def test_a_pointer_naming_a_missing_build_is_unusable(tmp_path: Path) -> None:
    """A pointer naming a build whose file was never written is unusable, not failed.

    ``is_file`` answers ``ENOENT``, a definitive absence: no file holds the
    withdrawn rows, so the purge reports ``index-unusable`` and the pointer still
    names a build afterwards. An unreadable build is not this return; it fails the
    purge and taints the pointer
    (``test_a_fault_swallowed_on_an_early_return_path_still_fails_the_purge``).
    """
    paths = _paths(tmp_path)
    # A pointer naming a build whose file was never written.
    write_active_index_pointer(
        paths,
        index_build_id=BUILD_ID,
        state_hash=STATE_HASH,
        project_id=PROJECT,
        indexes_unapproved=False,
        indexed_sensitivities=EVERY_SENSITIVITY,
    )

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["gone-000"]),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=INDEX_UNUSABLE)
    assert read_active_index_pointer(paths).payload is not None, "the pointer is left as it was"


def test_a_build_holding_none_of_the_withdrawn_revisions_is_left_alone(tmp_path: Path) -> None:
    """The common replay case, made cheap and made not to churn (HIGH-2).

    ``migrate apply`` replays the whole set on any state-hash shift, so a project
    with a past withdrawal asks this on every apply. If the published build holds
    none of the withdrawn revisions -- already purged, or built after the
    withdrawal -- there is nothing to do: no copy, no pointer swap. Otherwise a
    restored item is deleted on one apply and a rebuild brings it back on the
    next, forever, and every apply republishes an identical build.
    """
    paths = _paths(tmp_path)
    # A build that never held the withdrawn revisions at all.
    _publish_source(paths, include_withdrawn=False)
    pointer_before = read_active_index_pointer(paths).payload

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["gone-000", "gone-001"]),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=NOTHING_TO_PURGE)
    assert read_active_index_pointer(paths).payload == pointer_before, "the pointer is untouched"
    assert len(list(paths.state.glob("theurian-index-*.sqlite"))) == 1, (
        "and no copy was left behind"
    )


def test_the_purge_preserves_the_published_project_id_not_the_callers(tmp_path: Path) -> None:
    """HIGH-3. A rename must not make the purge orphan the index.

    A build's chunks are stamped with the project id that wrote them, and the
    pointer records it. After a rename (`project unregister` then `register
    --project-id new`) the canonical store is addressed by the new id, but the
    published build is still the old one's. A purge that stamped the *new* id onto
    the pointer would make `knowledge.search` answer `count: 0, indexed: true` for
    content that is really there. So the purge carries the pointer's own project
    id forward, exactly as it does the state hash.
    """
    paths = _paths(tmp_path)
    withdrawn = _build(paths.index_for(BUILD_ID), include_withdrawn=True)
    write_active_index_pointer(
        paths,
        index_build_id=BUILD_ID,
        state_hash=STATE_HASH,
        project_id="the-original-id",
        indexes_unapproved=True,
        indexed_sensitivities=EVERY_SENSITIVITY,
    )

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.published is True
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["projectId"] == "the-original-id", "the build's own id, not the caller's"
    assert payload["indexesUnapproved"] is True, "draft coverage is preserved across the purge too"


class _RaisingIndex:
    """A published build the use case can read but cannot purge."""

    def is_searchable(self) -> bool:
        return True

    def holds_any_revision(self, _revision_ids: Sequence[str]) -> bool:
        return True

    def derive_purged(self, *_args: object, **_kwargs: object) -> int:
        raise IndexPurgeError("the copy could not be read at /home/someone/secret/path.sqlite")


def test_a_purge_that_raises_leaves_the_old_build_serving(tmp_path: Path) -> None:
    """All-or-nothing (ADR-0024). The withdrawal is committed; only the follow-up failed.

    So the apply must not report itself failed -- the use case returns rather than
    raising -- and the still-published stale build is named through `failed`, with
    a remedy, so the operator rebuilds rather than discovering it in a leak. The
    reason carries the exception *type* only: the message would leak the
    operator's absolute paths, which `index_purge` deliberately keeps out.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)

    def factory(_path: Path) -> PurgeableIndex:
        return _RaisingIndex()

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=factory,
    )

    assert outcome.published is False
    assert outcome.failed is True
    assert outcome.reason == "purge-failed: IndexPurgeError"
    assert "path.sqlite" not in outcome.reason, "the exception message must not leak a path"
    assert outcome.remedy, "a failed purge names the rebuild"
    assert "index build" in outcome.remedy
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["indexBuildId"] == BUILD_ID, "the old build must still be published"


def test_a_non_sqlite_adapter_failure_also_fails_closed(tmp_path: Path) -> None:
    """The all-or-nothing contract holds for any adapter, not only SQLite.

    The use case fails closed on *any* exception a `PurgeableIndex` raises, not a
    hard-coded `sqlite3.Error` tuple -- otherwise a future non-SQLite adapter's
    exception would escape and crash `migrate apply` with a traceback, breaking
    the contract for everything but SQLite.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)

    class _NonSqliteFailure:
        def is_searchable(self) -> bool:
            return True

        def holds_any_revision(self, _revision_ids: Sequence[str]) -> bool:
            return True

        def derive_purged(self, *_args: object, **_kwargs: object) -> int:
            raise RuntimeError("a bespoke adapter blew up")

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=lambda _path: _NonSqliteFailure(),
    )

    assert outcome.failed is True
    assert outcome.reason == "purge-failed: RuntimeError"
    assert read_active_index_pointer(paths).payload["indexBuildId"] == BUILD_ID  # type: ignore[index]


def test_a_pointer_that_records_no_flavor_makes_the_purge_stand_aside(tmp_path: Path) -> None:
    """A purge may not invent the disclosure flavor a build ran under (#119, ADR-0025).

    The pointer is derived, git-ignored and unsigned (SEC-7), so a build predating
    ``indexedSensitivities`` -- or a hand-edited pointer -- can name a real, readable
    index while recording no flavor. ``revisions_to_purge`` judges a reclassification
    against the ceiling the build ran under, and a purge *copies* the build and
    deletes rows from the copy, then records the result: republishing under a
    **guessed** flavor is exactly how a guess becomes the pointer's authoritative
    record. So the purge stands aside (``INDEX_UNUSABLE``) rather than guessing, and
    leaves the flavor-less pointer exactly as it was -- its standing remedy, a
    rebuild, records the flavor and removes the withdrawn rows in one step.

    The purge-side twin of the read side, which treats the same pointer the same
    way: ``test_index_fallback.py``'s ``_pointer_predates_the_profile_field`` recipe
    degrades every ``knowledge.search`` to an unranked scan with reason
    ``serving-profile-mismatch`` / ``profile-unrecorded``. That read-side arm is
    killed by ``test_a_fallback_names_the_reason_it_could_not_use_the_index``; this
    is the write-side arm the same guard protects, and nothing exercised it before.

    Non-vacuous: the withdrawn revisions are ones this build holds and the deprecated
    candidates name them, so a purge that guessed a flavor would compute a non-empty
    delete set and republish. ``INDEX_UNUSABLE`` -- rather than ``NO_WITHDRAWAL`` or
    ``NOTHING_TO_PURGE`` -- is what says the flavor guard fired ahead of that.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    # Strip the recorded flavor, the shape a pre-#119 build or a hand edit leaves.
    payload = json.loads(paths.active_index_pointer.read_text())
    del payload["indexedSensitivities"]
    paths.active_index_pointer.write_text(json.dumps(payload))

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=INDEX_UNUSABLE)
    reread = read_active_index_pointer(paths).payload
    assert reread is not None
    assert "indexedSensitivities" not in reread, (
        "the flavor-less pointer must be left as it was, never restamped under a guess"
    )
    assert reread["indexBuildId"] == BUILD_ID, "and the old build must still be published"


class _Spy:
    """Records whether `derive_purged` was reached, and writes a real copy there.

    The written file is what lets the ``removed == 0`` discard be *observed*: a
    spy that wrote nothing leaves no orphan, so `_discard(target)` and a no-op
    read the same. This writes the completed copy, so the discard has something to
    clean and a missing discard is a file left behind.
    """

    def __init__(self, *, holds: bool, removed: int) -> None:
        self._holds = holds
        self._removed = removed
        self.derive_called = False

    def is_searchable(self) -> bool:
        return True

    def holds_any_revision(self, _revision_ids: Sequence[str]) -> bool:
        return self._holds

    def derive_purged(self, target: Path, *_args: object, **_kwargs: object) -> int:
        self.derive_called = True
        target.write_text("a complete purged copy the use case must discard if it removed nothing")
        return self._removed


def test_the_pre_check_stops_a_no_op_before_any_copy(tmp_path: Path) -> None:
    """The churn guard (HIGH-2 cost), tested by a spy rather than by a file count.

    A build holding none of what would be purged must not be copied at all --
    `derive_purged` is the whole-file copy, and skipping the copy is the point. A
    file count cannot tell "did not copy" from "copied then discarded"; the spy
    can: its `derive_purged` records if it is reached, and here it must not be.
    """
    paths = _paths(tmp_path)
    _publish_source(paths, include_withdrawn=True)
    spy = _Spy(holds=False, removed=0)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["gone-000"]),
        ids=UlidGenerator(),
        index_factory=lambda _path: spy,
    )

    assert outcome == WithdrawalPurge(published=False, reason=NOTHING_TO_PURGE)
    assert spy.derive_called is False, "the whole-file copy must be skipped when nothing would go"


def test_a_copy_that_removes_nothing_is_discarded_and_publishes_nothing(tmp_path: Path) -> None:
    """The `removed == 0` backstop: the copy ran but deleted nothing.

    A race the pre-check could not see (the rows left between the check and the
    delete). The copy is complete but identical to the published build, so the
    pointer must not swap to it and the orphan must be dropped -- `derive_purged`
    was reached (the spy records it), yet nothing is published.
    """
    paths = _paths(tmp_path)
    _publish_source(paths, include_withdrawn=True)
    spy = _Spy(holds=True, removed=0)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["gone-000"]),
        ids=UlidGenerator(),
        index_factory=lambda _path: spy,
    )

    assert outcome == WithdrawalPurge(published=False, reason=NOTHING_TO_PURGE)
    assert spy.derive_called is True, "this path is the one reached after the copy"
    assert read_active_index_pointer(paths).payload["indexBuildId"] == BUILD_ID  # type: ignore[index]
    assert sorted(paths.state.glob("theurian-index-*.sqlite")) == [paths.index_for(BUILD_ID)], (
        "the complete copy that removed nothing must be discarded, not left as an orphan gc "
        "cannot reap (its id sorts above the published one)"
    )


def test_a_pointer_write_failure_after_a_good_copy_discards_the_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW: the swap fails after `derive_purged` wrote a complete build.

    `derive_purged` cleans its own partial output, but a *complete* copy is left
    when the pointer write fails after it -- an orphan `theurian index gc` will not
    reap (its id sorts above the published one). The failure path discards it,
    symmetric with the `removed == 0` path, and the old build stays published.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("the pointer could not be written at /home/op/secret/active.json")

    monkeypatch.setattr("theurian.application.withdrawal_purge.write_active_index_pointer", _boom)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.failed is True
    assert read_active_index_pointer(paths).payload["indexBuildId"] == BUILD_ID  # type: ignore[index]
    builds = sorted(paths.state.glob("theurian-index-*.sqlite"))
    assert builds == [paths.index_for(BUILD_ID)], "the unpublished purged copy must be discarded"


@pytest.mark.parametrize("taint_refused", [False, True])
def test_a_refused_orphan_unlink_does_not_skip_the_taint_or_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taint_refused: bool
) -> None:
    """#1237: a refused orphan unlink must not skip the taint or the report.

    The unlink is refused at `Path.unlink`, not by patching `_discard`.
    Escaping would end `migrate apply` in an exception after the migration committed, with the
    stale build still served and no `failed`, no remedy and no taint.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    published = paths.index_for(BUILD_ID)
    real_unlink = Path.unlink

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    def _refuse_orphan_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if (
            self.parent == paths.state
            and self.name.startswith("theurian-index-")
            and self != published
        ):
            raise OSError(errno.EROFS, "Read-only file system")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr("theurian.application.withdrawal_purge.write_active_index_pointer", _boom)
    monkeypatch.setattr(Path, "unlink", _refuse_orphan_unlink)
    if taint_refused:
        monkeypatch.setattr(project_service, "write_active_index_pointer", _boom)

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.failed is True
    assert outcome.published is False
    assert outcome.remedy == (
        PURGE_FAILED_UNTAINTED_REMEDY if taint_refused else PURGE_FAILED_REMEDY
    )
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["indexBuildId"] == BUILD_ID
    assert payload.get("purgeFailed", False) is (not taint_refused)
    builds = sorted(paths.state.glob("theurian-index-*.sqlite"))
    assert len(builds) == 2, "the refused unlink must have stranded the purged copy"
    assert published in builds


def _insert_unprovenanced_node(path: Path, node_id: str) -> None:
    """Add a `nodes` row with no `node_derivation` edge -- unprovenanced.

    Held at v3 by `_insert_unprovenanced_derived`, over a `chunks.derived = 1`
    row. v4 moves the row to its own table (ADR-0008 decision 5's amendment),
    which is the state a partial or migrated build leaves once RAPTOR writes
    node rows. `add_chunks` never writes to `nodes` at all, so this goes in by
    hand.
    """
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO nodes (node_id, tree_id, level, node_type, text, content_hash, "
            "summary_model, summary_model_revision, summary_prompt_hash, embedding_model, "
            "embedding_model_revision, embedding_dimension, source_revision_id, "
            "index_build_id, project_id, sensitivity, status) "
            "VALUES (?, 'tree-abc', 1, 'document', ?, 'deadbeef', '', '', '', '', '', 0, '', "
            "'test-build', ?, 'internal', 'approved')",
            (node_id, "a derived summary", PROJECT),
        )
        connection.commit()


def test_an_unprovenanced_node_is_seen_by_the_pre_check_and_purged(tmp_path: Path) -> None:
    """`_DOOMED`'s no-provenance arm, driven end to end (MEDIUM-2).

    Held at v3 by `test_an_unprovenanced_derived_row_is_seen_by_the_pre_check_
    and_purged`, over a `chunks.derived = 1` row and `holds_any_revision`'s
    ``derived = 1 AND chunk_id NOT IN (...)`` clause -- a predicate that, at v4,
    names a table (`chunk_derivation`) that no longer exists, and so raises
    rather than answering (the #133-round reproduction this migration closes:
    `no such table: chunk_derivation`).

    `holds_any_revision`'s unprovenanced clause moves from `chunks`/`chunk_
    derivation` to `nodes`/`node_derivation`, staying equivalent to
    ``derive_purged`` returning a non-zero count once node rows exist. This
    pins that: a build with an unprovenanced node but **no** withdrawn-revision
    match must have the pre-check return ``True`` and the purge remove it --
    against a schema where the old clause would have raised rather than merely
    answered wrong.
    """
    paths = _paths(tmp_path)
    _build(paths.index_for(BUILD_ID), include_withdrawn=False)
    _insert_unprovenanced_node(paths.index_for(BUILD_ID), "raptor-summary#0")
    write_active_index_pointer(
        paths,
        index_build_id=BUILD_ID,
        state_hash=STATE_HASH,
        project_id=PROJECT,
        indexes_unapproved=False,
        indexed_sensitivities=EVERY_SENSITIVITY,
    )

    # The pre-check sees it even though the withdrawn revision matches no chunk,
    # and does so without raising -- the property the old table name broke.
    assert SqliteIndexStore(paths.index_for(BUILD_ID)).holds_any_revision(["no-such-revision"]), (
        "an unprovenanced node is one of _DOOMED's arms and must be detected"
    )

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["no-such-revision"]),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.published is True, "a build with something to remove is purged and republished"
    assert outcome.removed == 1, "the one unprovenanced node"
    assert not _published_store(paths).holds_any_revision(["no-such-revision"]), (
        "and it is gone from the published build"
    )


def _insert_dangling_node(path: Path, node_id: str) -> None:
    """Add a `nodes` row with an edge naming a chunk that is not there.

    A third shape, and one neither seed of the traversal this replaced covered:
    this node *has* a `node_derivation` row, so it is not unprovenanced, and its
    `source_chunk_id` names no withdrawn revision, so the revision clause missed
    it too. `PRAGMA foreign_keys` off, the same way a delete that ran without it
    would leave a dangling edge behind (`_writing`'s docstring in
    `index_purge.py`).
    """
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        with connection:
            connection.execute(
                "INSERT INTO nodes (node_id, tree_id, level, node_type, text, content_hash, "
                "summary_model, summary_model_revision, summary_prompt_hash, embedding_model, "
                "embedding_model_revision, embedding_dimension, source_revision_id, "
                "index_build_id, project_id, sensitivity, status) "
                "VALUES (?, 'tree-abc', 1, 'document', ?, 'deadbeef', '', '', '', '', '', 0, '', "
                "'test-build', ?, 'internal', 'approved')",
                (node_id, "a summary whose source chunk is gone", PROJECT),
            )
            connection.execute(
                "INSERT INTO node_derivation (node_id, source_chunk_id, source_node_id) "
                "VALUES (?, 'ghost#0', NULL)",
                (node_id,),
            )


def test_a_dangling_edge_is_seen_by_the_pre_check_and_purged(tmp_path: Path) -> None:
    """A build whose only damage is a dangling edge must not be silently skipped.

    Measured against the pre-check as it stood: its two clauses --
    "a chunk of the withdrawn revision" and "a node with zero edges" -- both
    miss a node whose one edge resolves to nothing, so the pre-check answers
    `False` and `publish_purge_for_withdrawal` reports `NOTHING_TO_PURGE`
    without ever copying the file. Yet a real purge over the same file, run
    directly, refuses to publish -- the pre-check just called clean the very
    build a purge would not accept. Under well-founded reachability this node
    is exactly as ungrounded as one with no edges at all: it cannot be shown to
    hold nothing withdrawn, so it must be a third seed of both the pre-check
    and the traversal, not a state either one is silent about.
    """
    paths = _paths(tmp_path)
    _build(paths.index_for(BUILD_ID), include_withdrawn=False)
    _insert_dangling_node(paths.index_for(BUILD_ID), "dangling-summary#0")
    write_active_index_pointer(
        paths,
        index_build_id=BUILD_ID,
        state_hash=STATE_HASH,
        project_id=PROJECT,
        indexes_unapproved=False,
        indexed_sensitivities=EVERY_SENSITIVITY,
    )

    assert SqliteIndexStore(paths.index_for(BUILD_ID)).holds_any_revision(["no-such-revision"]), (
        "a node with a dangling edge cannot be shown to hold nothing withdrawn, and the "
        "pre-check must see it exactly as it sees an unprovenanced node"
    )

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(["no-such-revision"]),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome.published is True, (
        "a build with a dangling edge is purged and republished, not skipped as clean"
    )
    assert outcome.removed == 1, "the one ungrounded node"
    assert not _published_store(paths).holds_any_revision(["no-such-revision"]), (
        "and it is gone from the published build"
    )


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO])
def test_a_source_the_os_will_not_stat_fails_the_purge_and_taints_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """AC-11 (#1042 1d-1): a non-ENOENT `stat` fault on the source fails the purge.

    `INDEX_UNUSABLE` leaves the pointer untainted, and `mcp/search.py` gates a stale
    build on the taint (read there, not driven here). Once a transient fault clears, an
    untainted pointer would still name the build holding the withdrawn rows: T-17a's
    channel (GHSA-97q9-xxfg-33r6's class), which a bare `Path.is_file` reopened on 3.14,
    where it no longer raises.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    source = os.fspath(paths.index_for(BUILD_ID))
    real_stat = os.stat

    def stat(path: str, *args: object, **kwargs: object) -> os.stat_result:
        if os.fspath(path) == source:
            raise OSError(code, os.strerror(code), source)
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "stat", stat)
    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )
    monkeypatch.setattr(os, "stat", real_stat)

    assert outcome.published is False
    assert outcome.reason.startswith("purge-failed"), outcome
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["indexBuildId"] == BUILD_ID
    assert payload["purgeFailed"] is True


def test_a_source_removed_from_under_the_pointer_is_unusable_and_leaves_it_untainted(
    tmp_path: Path,
) -> None:
    """AC-11's control: ENOENT is the benign "pointer outlived its file", which never taints."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    paths.index_for(BUILD_ID).unlink()

    outcome = publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )

    assert outcome == WithdrawalPurge(published=False, reason=INDEX_UNUSABLE)
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["purgeFailed"] is False


# --- #1235: the purge taints only in its `except` arm, and a benign early return chosen
# by a fault-swallowing probe let the stale build stay served. ---


class _AcceptingProvenance:
    def has_index(self, _root: object, _build_id: str) -> bool:
        return True


def _fault_once(
    monkeypatch: pytest.MonkeyPatch,
    owner: object,
    name: str,
    exc: Callable[[], BaseException],
    when: Callable[..., bool] = lambda *_a, **_k: True,
) -> None:
    real = getattr(owner, name)
    fired: list[bool] = []

    def wrapper(*args: object, **kwargs: object) -> object:
        if not fired and when(*args, **kwargs):
            fired.append(True)
            raise exc()
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapper)


class _FirstExecuteFails:
    """A connection whose first `execute` raises, then delegates."""

    fired = False

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def execute(self, *args: Any, **kwargs: Any) -> object:
        if not _FirstExecuteFails.fired:
            _FirstExecuteFails.fired = True
            raise sqlite3.OperationalError("disk I/O error")
        return self._real.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def __enter__(self) -> _FirstExecuteFails:
        self._real.__enter__()
        return self

    def __exit__(self, *exc: Any) -> object:
        return self._real.__exit__(*exc)


def _purge_withdrawn(paths: ProjectPaths, withdrawn: Sequence[str]) -> WithdrawalPurge:
    return publish_purge_for_withdrawal(
        paths,
        withdrawal_candidates=_deprecated_candidates(withdrawn),
        ids=UlidGenerator(),
        index_factory=SqliteIndexStore,
    )


def _inject_pointer_read_eio(mp: pytest.MonkeyPatch, paths: ProjectPaths) -> None:
    _fault_once(
        mp, project_service, "read_text_from_a_regular_file", lambda: OSError(errno.EIO, "EIO")
    )


def _inject_connect_fault(mp: pytest.MonkeyPatch, paths: ProjectPaths) -> None:
    source = str(paths.index_for(BUILD_ID))
    _fault_once(
        mp,
        sqlite3,
        "connect",
        lambda: sqlite3.OperationalError("disk I/O error"),
        when=lambda target, *_a, **_k: source in str(target),
    )


def _inject_first_statement_fault(mp: pytest.MonkeyPatch, paths: ProjectPaths) -> None:
    """Fail the first statement on the source connection (a pragma in ``_connect_to``)."""
    source = str(paths.index_for(BUILD_ID))
    real_connect = sqlite3.connect
    _FirstExecuteFails.fired = False

    def connect(target: object, *args: object, **kwargs: object) -> object:
        connection = real_connect(target, *args, **kwargs)  # type: ignore[call-overload]
        if source in str(target) and not _FirstExecuteFails.fired:
            return _FirstExecuteFails(connection)
        return connection

    mp.setattr(sqlite3, "connect", connect)


def _inject_purge_fault_then_taint_read_fault(mp: pytest.MonkeyPatch, paths: ProjectPaths) -> None:
    """A `derive_purged` fault, then EIO on the taint's own pointer read (the 2nd one)."""
    _fault_once(
        mp,
        SqliteIndexStore,
        "derive_purged",
        lambda: IndexUnreadableError("disk I/O error"),
    )
    reads: list[bool] = []
    real: Callable[..., Any] = getattr(project_service, "read_text_from_a_regular_file")  # noqa: B009

    def read(*args: object, **kwargs: object) -> object:
        reads.append(True)
        if len(reads) == 2:
            raise OSError(errno.EIO, "EIO")
        return real(*args, **kwargs)

    mp.setattr(project_service, "read_text_from_a_regular_file", read)


def _inject_refused_taint(mp: pytest.MonkeyPatch, paths: ProjectPaths) -> None:
    _fault_once(
        mp,
        SqliteIndexStore,
        "derive_purged",
        lambda: IndexUnreadableError("disk I/O error"),
    )
    _fault_once(
        mp,
        project_service,
        "write_active_index_pointer",
        lambda: OSError(errno.EIO, "EIO"),
        when=lambda *_a, **k: k.get("purge_failed") is True,
    )


@pytest.mark.parametrize(
    ("inject", "pointer_is_tainted", "expected"),
    [
        pytest.param(
            _inject_pointer_read_eio,
            None,
            ("purge-failed: unreadable-pointer", PURGE_FAILED_UNTAINTED_REMEDY),
            id="R2b-pointer-read-EIO",
        ),
        pytest.param(
            _inject_connect_fault,
            True,
            ("purge-failed: index-unsearchable", PURGE_FAILED_REMEDY),
            id="R6a-source-connect-fault",
        ),
        pytest.param(
            _inject_first_statement_fault,
            True,
            ("purge-failed: index-unsearchable", PURGE_FAILED_REMEDY),
            id="R6b-source-first-statement-fault",
        ),
        pytest.param(
            _inject_refused_taint,
            None,
            ("purge-failed:", PURGE_FAILED_UNTAINTED_REMEDY),
            id="N-purge-fault-then-refused-taint",
        ),
        pytest.param(
            _inject_purge_fault_then_taint_read_fault,
            False,
            ("purge-failed:", PURGE_FAILED_UNTAINTED_REMEDY),
            id="N2-purge-fault-then-taint-read-fault",
        ),
    ],
)
def test_a_fault_swallowed_on_an_early_return_path_still_fails_the_purge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inject: Callable[[pytest.MonkeyPatch, ProjectPaths], None],
    pointer_is_tainted: bool | None,
    expected: tuple[str, str],
) -> None:
    """AC-1 (#1235): a fault on a probe's path never ends in a benign report.

    Once the fault cleared, the untainted pointer still named a build holding the
    withdrawn rows, and retrieval served it: T-17a's channel (the class of #1234).
    Where a pointer exists to taint (R6a, R6b) it is tainted; for R2b (no readable
    pointer) only the report can say so. N and N2 refuse the taint (the write, then
    the taint's own pointer read): the pointer stays untainted and the report says
    the stale build may still be served. `reason` and `remedy` are published to the
    caller in `indexPurge`; the untainted remedy must not claim the index is "no
    longer served" when it is.
    """
    reason, remedy = expected
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    inject(monkeypatch, paths)

    outcome = _purge_withdrawn(paths, withdrawn)
    monkeypatch.undo()

    assert outcome.published is False
    assert outcome.failed is True, outcome
    assert outcome.reason.startswith(reason), outcome
    assert outcome.remedy == remedy
    if pointer_is_tainted is not None:
        payload = read_active_index_pointer(paths).payload
        assert payload is not None
        assert payload.get("purgeFailed", False) is pointer_is_tainted


def test_the_untainted_remedy_says_the_index_may_still_be_served_and_names_the_rebuild() -> None:
    """A remedy that drops either half leaves the operator unwarned or without the cure."""
    assert "may still be served" in PURGE_FAILED_UNTAINTED_REMEDY
    assert "`theurian index build`" in PURGE_FAILED_UNTAINTED_REMEDY


def test_an_absent_pointer_is_still_no_published_index(tmp_path: Path) -> None:
    """AC-2 (#1235): R2a, the definitive answer, stays benign and writes nothing."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    paths.active_index_pointer.unlink()

    outcome = _purge_withdrawn(paths, withdrawn)

    assert outcome == WithdrawalPurge(published=False, reason=NO_PUBLISHED_INDEX)
    assert not paths.active_index_pointer.exists()


def test_an_unreadable_build_in_the_holds_probe_taints_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2 (#1235): R7, a raising `holds_any_revision` keeps failing closed."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    _fault_once(
        monkeypatch,
        SqliteIndexStore,
        "holds_any_revision",
        lambda: IndexUnreadableError("disk I/O error"),
    )

    outcome = _purge_withdrawn(paths, withdrawn)

    assert outcome.failed is True, outcome
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["purgeFailed"] is True


def test_a_fault_in_derive_purged_taints_with_the_standard_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2 (#1235): R8, the `except` arm with the taint accepted, is unchanged."""
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    _fault_once(
        monkeypatch,
        SqliteIndexStore,
        "derive_purged",
        lambda: IndexUnreadableError("disk I/O error"),
    )

    outcome = _purge_withdrawn(paths, withdrawn)

    assert outcome.failed is True
    assert outcome.remedy == PURGE_FAILED_REMEDY
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["purgeFailed"] is True


def test_a_schema_mismatched_build_fails_the_purge_and_serve_stands_it_aside_as_purge_failed(
    tmp_path: Path,
) -> None:
    """AC-2 (#1235): R6c, a mismatch is indistinguishable from an unreadable build.

    A False `is_searchable()` is not definitive (a swallowed transient fault reads
    the same), so the purge fails and taints. Serve then answers `index-purge-failed`,
    where it answered `index-schema-mismatch` before the taint: a wire-visible
    `fallbackReason` change the CHANGELOG states.
    """
    paths = _paths(tmp_path)
    withdrawn = _publish_source(paths, include_withdrawn=True)
    with closing(sqlite3.connect(paths.index_for(BUILD_ID))) as connection:
        connection.execute("UPDATE index_metadata SET index_schema_version = 999 WHERE id = 1")
        connection.commit()

    outcome = _purge_withdrawn(paths, withdrawn)

    assert outcome.failed is True, outcome
    assert outcome.reason == "purge-failed: index-unsearchable"
    assert outcome.remedy == PURGE_FAILED_REMEDY
    payload = read_active_index_pointer(paths).payload
    assert payload is not None
    assert payload["purgeFailed"] is True
    served = _published_index(
        paths,
        project_id=PROJECT,
        include_unapproved=False,
        visible_sensitivities=EVERY_SENSITIVITY,
        provenance=_AcceptingProvenance(),  # type: ignore[arg-type]
    )
    assert isinstance(served, Fallback)
    assert served.reason == "index-purge-failed"
