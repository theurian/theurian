"""When the gate's canonical session is acquired, relative to what it withholds.

A companion to :mod:`test_retrieval_depth`, which counts *retriever* reads. This
counts the reads the gate makes on the other side: acquiring the canonical
session it ranks through, and asking that session about rows.

:meth:`ResultGate.admit` shows the caller nothing of what the canonical store
withheld, so anything it does *only when something was found* answers the
question the response is refusing to answer. Acquiring the session lazily was
exactly that — ``CanonicalVisibility.cleared`` is a comprehension, so a query
matching no indexed chunk never asked the session about a row (``get_item`` when
this was measured, ``get_item_metadata`` since 0.2.3), never opened the SQLite
connection, and skipped the 0.4 ms of connect, pragmas and schema check that
every other request paid.

Measured on a 61-document Japanese corpus before the fix: one ordinary
``knowledge.search`` classified a probe against a one-character-different control
88.3% of the time, and six characters of a credential no response contains came
back in 836 calls with the body never read. After: 57.8%, which is chance.

**The last two tests count something that is not a fix.**
:meth:`~theurian.application.visibility.CanonicalVisibility.cleared` is total
over its input, so the number of canonical reads is exactly ``len(ranked)``.
Where the retriever truncates, that is ``depth`` whatever was withheld; where it
does not — the scan below the trigram floor, whose statement carries no
``LIMIT`` — it is the visible rows *plus* the withheld ones, so one more withheld
row costs one more lookup, at one-row granularity, with no threshold anywhere.
That second shape is the **duration face of T-17a**
(``docs/security/threat-model.md``, issue #15) and an accepted residual, not a
property that makes anything safer: walking the whole ranking is never cheaper
than truncating, and is far worse where the withdrawn rows rank below the
fiftieth visible one. It is pinned for the reason the BM25 flip is pinned in
``tests/integration/test_retrieval_service.py`` — an accepted residual whose
scope must not move, in *either* direction, without whoever moved it re-arguing
the acceptance. The Milestone 6 purge is expected to move it, and those two tests
are then rewritten rather than deleted.

Pure: the store is a fake, the candidate source is a fake, and no file is opened.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, final

import pytest

from theurian.application.retrieval_service import (
    CANDIDATE_DEPTH,
    CandidateSource,
    ResultGate,
    ResultRequest,
    SearchOutcome,
    Surfaced,
)
from theurian.application.visibility import CanonicalVisibility, Visibility
from theurian.domain.context import RequestContext
from theurian.domain.enums import KnowledgeKind, KnowledgeStatus, Sensitivity, TrustLevel
from theurian.domain.identifiers import ItemId, MigrationId, ProjectId, RevisionId
from theurian.domain.knowledge import (
    KnowledgeItem,
    KnowledgeRevision,
    RevisionMetadata,
    SourceAnchor,
)
from theurian.domain.ranking import Fused, Ranked
from theurian.domain.values import MARKDOWN, ContentHash, ValidityPeriod

pytestmark = pytest.mark.unit

PROJECT = ProjectId("demo")
CONTEXT = RequestContext(project_id=PROJECT)

#: The sensitivity grant every construction in this file runs under: all four
#: levels, so the #119 axis withholds nothing and what is measured here stays the
#: status and pass-count behaviour these tests were written for. Spelled out
#: rather than read from the shipped default, which a later phase narrows.
EVERY_SENSITIVITY = frozenset(Sensitivity)

#: Frozen. Nothing here reads a clock, and a fixture that did would make the
#: read counts below depend on when the suite ran.
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _ulid(number: int) -> str:
    """A distinct, valid 26-character Crockford-base32 ULID for row ``number``.

    Full-length rather than the eight characters this file used to carry: a row
    only *clears* if the canonical item behind it points at a ``RevisionId``
    equal to the row's, and ``RevisionId`` validates. A short id makes every row
    unclearable by construction, which is how the read-count test below came to
    be measuring a code path it never entered.
    """
    return f"01K1A{number:021d}"


def _row(number: int) -> Ranked:
    """One retriever row, with an item id and a revision id distinct to ``number``.

    ``served_content_sha256`` is the row's build-time body hash, distinct per ``number``
    and matched by :func:`_approved_item` -- a row only *clears* if this equals the
    canonical item's current-revision hash (GHSA-3f65), so a row missing it is
    unclearable by construction, the same trap :func:`_ulid` records for a short id.
    """
    return Ranked(
        chunk_id=f"{_ulid(number)}#0",
        item_id=f"architecture.a{number:04d}",
        revision_id=_ulid(number),
        served_content_sha256=ContentHash.of_text(_ulid(number)).value,
    )


def _approved_item(row: Ranked) -> KnowledgeItem:
    """The canonical item behind ``row``, in the one state that lets it surface.

    All three halves are load-bearing to
    :class:`~theurian.application.visibility.CanonicalVisibility`: a status that
    is not approved, a ``current_revision_id`` other than the one the index
    ranked, or a ``current_served_content_sha256`` other than the row's build-time hash,
    is withheld. The last is GHSA-3f65: it is taken *from the row* here, so the
    honest fixture matches by construction and a drift test can break it on
    purpose. An item built any other way makes a row *known* to the session and
    still not clear, which is a fixture that reaches the lookup but not the
    branch after it.
    """
    return KnowledgeItem(
        item_id=ItemId(row.item_id),
        project_id=PROJECT,
        namespace="architecture",
        kind=KnowledgeKind.ARCHITECTURE,
        status=KnowledgeStatus.APPROVED,
        current_revision_id=RevisionId(row.revision_id),
        owner="platform-team",
        trust_level=TrustLevel.REVIEWED,
        sensitivity=Sensitivity.INTERNAL,
        validity=ValidityPeriod(valid_from=NOW),
        current_served_content_sha256=ContentHash(row.served_content_sha256),
    )


def _revision(item: KnowledgeItem) -> KnowledgeRevision:
    """The revision ``item``'s pointer names, as ``get_revision`` returns it."""
    assert item.current_revision_id is not None, (
        "an approved fixture item always points at a revision"
    )
    return KnowledgeRevision.create(
        revision_id=item.current_revision_id,
        item_id=item.item_id,
        project_id=PROJECT,
        migration_id=MigrationId("01K1DEFABC1234567890ABCDEF"),
        title="Gateway timeouts",
        body="Retry with jitter.",
        content_type=MARKDOWN,
        metadata=RevisionMetadata(
            kind=item.kind,
            namespace=item.namespace,
            status=item.status,
            trust_level=item.trust_level,
            sensitivity=item.sensitivity,
            owner=item.owner,
        ),
        validity=ValidityPeriod(valid_from=NOW),
        author="engineer@example.com",
        created_at=NOW,
        source_anchors=(
            SourceAnchor(
                provider="git",
                source_uri="git://demo/.theurian/knowledge/architecture/gateway.md",
                repository="acme/demo",
                commit_sha="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
                file_path=".theurian/knowledge/architecture/gateway.md",
                line_start=1,
                line_end=3,
            ),
        ),
    )


@final
class _RecordingSession:
    """A canonical read session that says when it was acquired and when it was read.

    Honours the port's ``__enter__`` contract — "acquire the handle here, not at
    the first read" — by recording the acquisition as the event it is.

    ``known`` is what makes a row surfaceable: the session hands back an approved
    item for those rows and ``None`` for every other, which is exactly how the
    real store withholds a document retired after the index was built. It
    defaults to nothing, and a session built that way withholds everything —
    correct for the three ordering tests, and *wrong* for anything measuring what
    a scan costs, because a branch that ends "once fifty rows have cleared"
    cannot be reached when none ever do.
    """

    def __init__(self, log: list[str], known: Sequence[Ranked] = ()) -> None:
        self._log = log
        self._known = {row.item_id: _approved_item(row) for row in known}

    def __enter__(self) -> _RecordingSession:
        self._log.append("acquired")
        return self

    def __exit__(self, *details: object) -> None:
        self._log.append("released")

    def list_items(self, context: RequestContext) -> tuple[KnowledgeItem, ...]:
        raise NotImplementedError  # pragma: no cover - the gate never lists

    def get_item(
        self,
        context: RequestContext,  # noqa: ARG002 - named by the port; this fake is project-blind
        item_id: ItemId,
    ) -> KnowledgeItem | None:
        # No gate calls this since 0.2.3; the port still declares it.
        self._log.append("get_item")
        return self._known.get(item_id.value)

    def get_item_metadata(
        self,
        context: RequestContext,  # noqa: ARG002 - named by the port; this fake is project-blind
        item_id: ItemId,
    ) -> KnowledgeItem | None:
        # The per-candidate read since 0.2.3: the gate decides status, sensitivity
        # and revision from it, and a withheld candidate is refused here without
        # its body ever being read. Logged under its own name -- the read-count
        # assertions below count *this* read (it is the one every candidate pays,
        # the T-17a duration residual). The body reads a cleared row reaches are
        # `get_item_exact` and `get_revision`, each logged with the id it read.
        self._log.append("get_item_metadata")
        return self._known.get(item_id.value)

    def get_item_exact(
        self,
        context: RequestContext,  # noqa: ARG002 - named by the port; this fake is project-blind
        item_id: ItemId,
    ) -> KnowledgeItem | None:
        # The joined read behind the GHSA-3f65 content check. This fake resolves no
        # alias, so exact and resolving reads coincide. Logged with the id, so a test
        # can say which rows had a body read and which did not.
        self._log.append(f"get_item_exact:{item_id.value}")
        return self._known.get(item_id.value)

    def get_item_exact_metadata(
        self,
        context: RequestContext,  # noqa: ARG002 - named by the port; this fake is project-blind
        item_id: ItemId,
    ) -> KnowledgeItem | None:
        self._log.append("get_item_exact_metadata")
        return self._known.get(item_id.value)

    def get_revision(
        self,
        context: RequestContext,  # noqa: ARG002 - named by the port; this fake is project-blind
        revision_id: RevisionId,
    ) -> KnowledgeRevision | None:
        self._log.append(f"get_revision:{revision_id.value}")
        owner = next(
            (item for item in self._known.values() if item.current_revision_id == revision_id),
            None,
        )
        return None if owner is None else _revision(owner)


def _shape(surfaced: Surfaced) -> dict[str, Any]:
    raise NotImplementedError  # pragma: no cover - the gated requests withhold every row


def _admit(log: list[str], source: CandidateSource) -> None:
    """One ordinary gated request, against a store that withholds everything."""
    ResultGate(store_factory=lambda _path: _RecordingSession(log), shape=_shape).admit(
        ResultRequest(
            database=Path("/nonexistent/state.sqlite"),
            project_id="demo",
            include_unapproved=False,
            visible_sensitivities=EVERY_SENSITIVITY,
            limit=10,
            budget_tokens=2000,
        ),
        source,
    )


def test_the_canonical_session_is_acquired_before_the_retrievers_run() -> None:
    """Acquisition happens on the way in, not on the first row that needs judging.

    The order is the assertion. A session acquired at its first read would appear
    *after* the source ran, and only when the source had produced something for
    the visibility to judge — which is the leak, stated as a sequence rather than
    as a stopwatch. The row is unknown to the session, so the bodyless
    per-candidate read (``get_item_metadata``, 0.2.3) refuses it and no
    body-carrying ``get_item_exact`` follows.
    """
    log: list[str] = []

    def source(visible: Visibility) -> SearchOutcome:
        log.append("retrieved")
        visible.cleared((_row(0),))
        return SearchOutcome(candidates=())

    _admit(log, source)

    assert log == ["acquired", "retrieved", "get_item_metadata", "released"]


def test_a_query_that_matches_nothing_still_pays_for_the_session() -> None:
    """The case the whole thing turns on, and the one no equality test can see.

    Nothing about the response changes: it was ``count: 0`` before and it is
    ``count: 0`` now. What changes is that the two requests cost the same, which
    is why this is asserted as a sequence of events rather than as a field of a
    payload. Reverting ``SqliteCanonicalStore.__enter__`` to ``return self``
    leaves every published value identical and fails here.
    """
    log: list[str] = []

    def source(visible: Visibility) -> SearchOutcome:
        log.append("retrieved")
        # No rows at all: the retriever matched nothing, so the visibility is
        # never asked about anything and the store is never read.
        assert visible.cleared(()) == ()
        return SearchOutcome(candidates=())

    _admit(log, source)

    assert "get_item_metadata" not in log, "nothing was judged, which is the precondition"
    assert log == ["acquired", "retrieved", "released"], (
        "and the session was still acquired, so the two requests cost the same"
    )


def test_the_session_is_released_even_when_the_source_raises() -> None:
    """Acquiring earlier must not make a failed search leak a handle.

    ``sqlite3.connect`` used as a context manager commits but does not close, and
    the gate is now the code that opens the connection rather than the code that
    happens to be first to read from it.
    """
    log: list[str] = []

    def source(visible: Visibility) -> SearchOutcome:
        msg = "the index could not be read"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="could not be read"):
        _admit(log, source)

    assert log == ["acquired", "released"]


def _admit_ranking(
    log: list[str], ranking: Sequence[Ranked], known: Sequence[Ranked], *, limit: int
) -> None:
    """One ordinary gated request whose source clears ``ranking`` and offers what cleared."""

    def source(visible: Visibility) -> SearchOutcome:
        return SearchOutcome(
            candidates=tuple(
                Fused(
                    chunk_id=row.chunk_id,
                    item_id=row.item_id,
                    revision_id=row.revision_id,
                    fused_score=1.0,
                )
                for row in visible.cleared(tuple(ranking))
            )
        )

    ResultGate(
        store_factory=lambda _path: _RecordingSession(log, known=known),
        shape=lambda surfaced: {"itemId": surfaced.candidate.item_id},
    ).admit(
        ResultRequest(
            database=Path("/nonexistent/state.sqlite"),
            project_id="demo",
            include_unapproved=False,
            visible_sensitivities=EVERY_SENSITIVITY,
            limit=limit,
            budget_tokens=2000,
        ),
        source,
    )


@pytest.mark.parametrize("limit", [1, 2])
def test_search_reads_a_body_for_every_row_that_clears_and_a_revision_for_the_first_limit(
    limit: int,
) -> None:
    """A published claim about search's post-gate reads, driven through the real gate (#832).

    The records said search reads a body "once", for a row going to be served,
    through one reader. It reads two: ``cleared`` makes the GHSA-3f65 content
    check's joined ``get_item_exact`` for **every** row that clears, memoised per
    distinct item and including rows past ``limit`` that are never served, and
    ``ResultGate._surfaced`` then reads ``get_revision`` for each of the first
    ``limit`` candidates. A row withheld on status, sensitivity or revision is read
    by neither; a row withheld on content identity (GHSA-3f65) is refused only
    after its one ``get_item_exact``, which this fixture does not drive -- its
    withheld row is unknown to the session, so it is refused at the pointer read.
    Driven over the real ``ResultGate`` and ``CanonicalVisibility``; the session is
    a recording fake, so this holds which reads the gate makes and not what the
    store does with them.
    """
    surfaceable = tuple(_row(number) for number in (1, 2, 3))
    withheld = _row(9)
    log: list[str] = []

    _admit_ranking(log, (surfaceable[0], withheld, *surfaceable[1:]), surfaceable, limit=limit)

    assert len(surfaceable) > limit, "precondition: some cleared rows lie past the limit"
    assert log.count("get_item_metadata") == len(surfaceable) + 1, (
        "every distinct ranked item, the withheld one included, is decided on its pointer row once"
    )
    assert [entry for entry in log if entry.startswith("get_item_exact:")] == [
        f"get_item_exact:{row.item_id}" for row in surfaceable
    ], "every row that clears has its body read for the content check, served or not"
    assert [entry for entry in log if entry.startswith("get_revision:")] == [
        f"get_revision:{row.revision_id}" for row in surfaceable[:limit]
    ], "only the first `limit` candidates have their revision read"
    assert not [
        entry for entry in log if withheld.item_id in entry or withheld.revision_id in entry
    ], "a withheld row had a body read"


def test_a_document_with_two_chunks_has_its_body_read_once_for_the_content_check() -> None:
    """RED means `_served_item` no longer memoises, so each chunk of one document pays a body read.

    The memo is what keeps the content check's joined read per distinct item and
    not per ranked row, and the other pins give every row its own item id, so
    nothing else here can see it go.
    """
    first = _row(1)
    second = replace(first, chunk_id=f"{_ulid(1)}#1")
    log: list[str] = []
    admitted = CanonicalVisibility(
        _RecordingSession(log, known=(first,)),
        CONTEXT,
        include_unapproved=False,
        visible_sensitivities=EVERY_SENSITIVITY,
    ).cleared((first, second))

    assert admitted == (first, second), "precondition: both chunks were asked about and cleared"
    assert log.count(f"get_item_exact:{first.item_id}") == 1


# -- What a scan costs: the duration face of T-17a -------------------------

#: How many surfaceable rows every ranking measured below carries.
#:
#: More than :data:`CANDIDATE_DEPTH`, so a ``cleared`` that stopped once fifty
#: rows had passed would stop *inside* the ranking with rows left unread. At
#: fifty or fewer the break condition is never reached and the measurement
#: silently becomes a measurement of nothing — which is what the previous version
#: of this test did, with a session that withheld every row.
#:
#: Absolute rather than ``CANDIDATE_DEPTH + 10``, for the reason
#: ``tests/unit/test_retrieval_depth.py`` sets out: a fixture sized from the
#: constant it is measuring against resizes with it and stops reaching the
#: branch without failing. The relationship is asserted instead, in
#: ``test_the_measured_ranking_clears_more_rows_than_a_short_circuit_would_stop_at``.
VISIBLE_HEAD = 60

#: The withheld counts the same answer is priced at.
#:
#: Four points rather than one, because one point pins a constant and any
#: implementation that happened to read that many rows would satisfy it. Nought
#: is the baseline; **one** is the finest grain the channel has and the reason it
#: is worth stating at all; fifty is where a short circuit at
#: :data:`CANDIDATE_DEPTH` would put a threshold; two hundred is well past any
#: plausible cut.
WITHHELD_COUNTS = (0, 1, 50, 200)

#: Where the withdrawn rows sit in the ranking, by name.
#:
#: Both, because "a function of the ranking's length" is a claim about the
#: length *and nothing else*, and a short circuit satisfies neither arrangement
#: the same way: withheld-first it reads fifty plus the withdrawn rows above the
#: cut, visible-first it reads fifty however many were withdrawn. Measuring one
#: arrangement leaves the other free to be a different function.
WITHHELD_FIRST = "withheld ranked above the visible rows"
WITHHELD_LAST = "withheld ranked below the visible rows"


class _Measured(NamedTuple):
    """What one ``cleared`` call returned, and what it cost the canonical store."""

    #: How many rows the caller would have been shown.
    cleared: int
    #: How many times the canonical session was asked about an item.
    reads: int


def _measure(withheld: int, placement: str) -> _Measured:
    """Clear one ranking of :data:`VISIBLE_HEAD` surfaceable rows plus ``withheld`` withdrawn ones.

    Every row carries its own item id, so the per-item memoisation inside
    ``CanonicalVisibility`` collapses nothing here and a read count is a row
    count.

    ``reads`` counts ``get_item_metadata`` -- the bodyless per-candidate read
    every ranked row pays since 0.2.3, and so the one that carries the T-17a
    duration residual. The body-carrying ``get_item_exact`` read a row that clears
    also makes is deliberately not counted here: it is the cleared-row subset and
    does not move with the withheld count, which is the quantity this file measures.
    """
    visible = tuple(_row(number) for number in range(VISIBLE_HEAD))
    withdrawn = tuple(_row(VISIBLE_HEAD + number) for number in range(withheld))
    ranking = withdrawn + visible if placement == WITHHELD_FIRST else visible + withdrawn

    log: list[str] = []
    session = _RecordingSession(log, known=visible)
    admitted = CanonicalVisibility(
        session,
        CONTEXT,
        include_unapproved=False,
        visible_sensitivities=EVERY_SENSITIVITY,
    ).cleared(ranking)

    return _Measured(cleared=len(admitted), reads=log.count("get_item_metadata"))


def test_the_canonical_read_count_is_the_ranking_length_and_so_the_withheld_count() -> None:
    """One withheld row costs one canonical lookup — the duration face of T-17a.

    **This is a pin on an accepted residual, not on a safety property**, and
    reading it the other way is how the residual would be defended rather than
    closed. ``cleared`` is total over its input, so the per-candidate canonical
    read count is ``len(ranked)`` and nothing else about the ranking — the same
    count whichever end the withdrawn rows sit at, which is why both placements are
    measured. ``cleared`` is driven here directly with a whole match set, which is
    the shape the scan below the trigram floor hands it — no ``LIMIT``, so the
    length *is* the visible rows plus the withheld ones and a request pays a
    lookup for documents its caller may not read.

    **The per-candidate read is bodyless since 0.2.3, so what this pins is the
    read *count*, not a body-sized cost.** Until 0.2.3 that read was ``get_item``,
    which materialised a withheld row's body before ``cleared`` refused it, so the
    residual carried a *second* channel — the refusal's duration scaled with the
    withheld body's size (the pre-gate body-materialization channel). ``_measure``
    now counts ``get_item_metadata``, the pointer-row read that decides the gate;
    the body is read only for a row that clears status, sensitivity and revision,
    through ``get_item_exact``, and never for one withheld on those axes (a row
    withheld on content identity, GHSA-3f65, is refused after its one body read).
    The figures that follow — about 15 us per distinct document, 6.047 ms with 400
    documents retired after the build against 0.163 ms with none — were recorded in
    ``21e1ba9``, before the join, when ``get_item`` read the pointer row alone, so
    they price the read ``get_item_metadata`` makes now; what reproduces and what this test
    pins is the *count* being linear, one row at a time, with no threshold in it,
    **for as long as the ranking handed to ``cleared`` still carries the
    withdrawn rows.** That condition is the claim's scope rather than a caveat on
    it, and this test supplies the condition by hand: the ranking above is
    constructed with the withheld rows in it, so the linearity here is a property
    of ``cleared`` given such a ranking and not a statement that a shipped
    request produces one. Finer than the fifty-row staircase
    :data:`~theurian.application.retrieval_service.FIRST_PASS_DEPTH` leaves one
    layer up, which is where the pass-count face of the same residual lives.

    Walking the whole ranking is not what makes any of this safe, and nothing
    here does. It is never cheaper than truncating and is far worse where the
    withdrawn rows rank below the fiftieth visible one — 3,000 visible rows with
    1,000 withheld below the cut cost 4,000 reads against the 50 a short circuit
    would cost. What totality buys, where it buys anything, is a *coarser*
    observable on the truncating branch rather than less work; on this branch it
    buys neither. ``visibility.py`` carries that argument, and this test carries
    the number it rests on.

    **Nothing that inspects a response can see this.** Every published value is
    identical across all eight measurements below, so no assertion over a payload
    moves; ``test_retrieval_depth.py`` counts retriever passes and
    ``test_scan_exhaustion.py`` counts SQLite executions, and a break at
    :data:`~theurian.application.retrieval_service.CANDIDATE_DEPTH` moves neither.
    Verified by running one: with that break in place, every unit test and every
    retrieval integration suite — 877 of them — leaves only this test and its
    guard below red.

    It closes when the index stops holding withdrawn rows: the Milestone 6 purge,
    issue #15, and nothing smaller. Whoever makes these numbers stop reproducing
    owes the T-17a acceptance a re-argument, in either direction.

    **That purge shipped, and the closure was measured on 2026-09-01 rather than
    argued** (``docs/work-logs/2026-09-01-472-purged-build-re-measurement.md``,
    F2/F1', against ``ec0dbcd``). Driven end to end over a real index and its
    purged twin instead of over a hand-built ranking, the stale build reproduces
    the line -- 10 canonical reads at nothing withheld rising to 6,000 at 5,990,
    0.2349 ms to 157.7126 ms -- while the purged build reads **10 at every
    withheld count from 0 to 5,990** and spans 0.2339 ms to 0.2433 ms across the
    whole sweep. The retriever no longer has the withdrawn rows to hand over, so
    there is no line left to be linear; the term is removed rather than made
    smaller. Pinned by
    ``test_a_purged_build_reads_canonical_once_per_visible_row_however_many_were_withheld``
    in ``tests/integration/test_purged_build_quantities.py``, whose stale control
    asserts ``visible + withheld`` first.

    **This test keeps its own scope, and that is why it is not retired by the
    purge.** It measures ``cleared`` given a ranking that carries withheld rows,
    which is still what happens in the window between a withdrawal and the purge
    that follows it. Beyond that window, T-17a's structure is **two residuals**,
    and this gate is reached wherever a stale build still answers -- an
    attribution this docstring got wrong until PR #498's round-two review, which
    said "two of the three residual cases" and so dropped a real one:

    * **residual #1** -- a request already in flight at the pointer swap
      finishes against the pre-purge build;
    * **residual #2, a request in flight at the taint** -- it finishes against
      the pre-taint build, which is the same bound as #1 one step later;
    * **residual #2, a refused taint write** -- the purge fails and the taint
      write that should have marked the pointer is refused, so the stale build
      can stay served until a rebuild. One persistent condition that refuses writes
      under ``.theurian/state/`` can refuse the purge copy and the taint write
      alike;
    * **residual #2, an unreadable pointer** -- a transient fault at the pointer
      read leaves nothing to taint, so once it clears the stale build can stay
      served;
    * **residual #2, a refused unlink of the orphaned copy** -- since #1237's
      fix it no longer skips the taint, so it can leave the stale build served
      only when the taint's write is refused or its own pointer read faults, the
      refused taint write and the unreadable pointer above;
    * **residual #2, a faulted provenance read at ``migrate apply``'s purge gate**
      -- it skips the purge as a benign ``untrusted-source-index`` and can leave the
      stale build served (#1244, open).

    **The reverted clean build is not this test's**, and saying so is the point
    of listing the others: a clean build published by a concurrent ``theurian
    index build`` and reverted by the non-atomic taint write leaves a pointer
    still carrying ``purgeFailed: true``, so the serve path stands that build
    aside and no ranking reaches this gate at all. T-17a records it
    **SAFE-direction, no disclosure**, an accepted residual with no owner by
    design: no phase owns the compare-and-swap pointer write that would close
    it.

    **"A purge that failed" is no longer one of them, and this docstring said it
    was until PR #498's round-one review.** GHSA-97q9-xxfg-33r6 inverted it:
    ``mark_active_index_purge_failed`` taints the pointer, and
    ``mcp.search._published_index`` returns ``_PURGE_FAILED`` on that flag
    *before* the id, file, provenance, project and flavor gates, so a
    purge-failed build does not answer at all. A single purge failure therefore
    reaches this gate with no ranking rather than with a stale one. What is left
    of it are the residual #2 cases named above, which is why none of them is
    called "a purge that failed" here.

    The number this test holds is the price of those windows, not of a healthy
    request.
    """
    measured = {
        (withheld, placement): _measure(withheld, placement).reads
        for withheld in WITHHELD_COUNTS
        for placement in (WITHHELD_FIRST, WITHHELD_LAST)
    }

    assert measured == {
        (withheld, placement): VISIBLE_HEAD + withheld
        for withheld in WITHHELD_COUNTS
        for placement in (WITHHELD_FIRST, WITHHELD_LAST)
    }, (
        "the canonical read count must be the ranking's length -- visible plus "
        "withheld -- at every withheld count and whichever way the ranking is "
        "ordered. A count that stopped tracking it means a short circuit landed "
        "in `CanonicalVisibility.cleared`, or the T-17a residual moved"
    )


def test_the_measured_ranking_clears_more_rows_than_a_short_circuit_would_stop_at() -> None:
    """Guards the measurement above, which a fixture can pass without performing.

    The test this replaced asserted two hundred ``get_item`` calls against a
    session that returned ``None`` for every item. Nothing cleared, so a
    ``cleared`` that broke once fifty rows had passed never reached its own break
    condition: the review that found it measured the whole suite at its exact
    baseline with that break in place, and reproducing the old shape against the
    break here passes too. The assertion was true, and it measured a code path it
    never entered.

    So the property the fixture has to have is stated as an assertion rather than
    left to a constant: more rows clear than a cut at
    :data:`~theurian.application.retrieval_service.CANDIDATE_DEPTH` would stop
    at. If ``CANDIDATE_DEPTH`` is ever raised past :data:`VISIBLE_HEAD` this
    fails here, loudly, instead of the measurement above quietly going hollow.
    """
    assert VISIBLE_HEAD > CANDIDATE_DEPTH, (
        f"the ranking carries {VISIBLE_HEAD} surfaceable rows and a short circuit "
        f"would stop at {CANDIDATE_DEPTH}; with the first no larger than the "
        f"second there is no cut for the measurement above to detect"
    )

    surviving = {
        placement: _measure(200, placement).cleared for placement in (WITHHELD_FIRST, WITHHELD_LAST)
    }

    assert surviving == {WITHHELD_FIRST: VISIBLE_HEAD, WITHHELD_LAST: VISIBLE_HEAD}, (
        f"every one of the {VISIBLE_HEAD} surfaceable rows must survive the gate, "
        f"wherever the withdrawn ones rank; fewer means `cleared` stopped early, "
        f"and the read counts above are measuring a scan that no longer happens"
    )


# -- An id that came out of the index (SEC-7, ADR-0004) -----------------------
#
# `Ranked.item_id` is a cell of a derived, unsigned, git-ignored file, and
# `CanonicalVisibility` builds an `ItemId` out of it. Validation refusing that
# string used to raise: an `InvalidIdentifierError` is a `DomainError`, so
# `hybrid_answer`'s `IndexBuildError` handler never saw it and it reached the
# agent as a bare tool failure naming no remedy -- measured in 3 of 400 fixtures
# with 1 to 40 random bytes corrupted past the first page.
#
# The argument for treating the field as untrusted was already written nineteen
# lines below it, for `revision_id` on the same row: an id that failed validation
# "would raise here rather than simply fail to match". This is that reasoning
# applied to the other id.

#: Two ids no rule this domain could adopt would accept, so this stays a test
#: about the *refusal* rather than about today's identifier grammar. The second
#: is the exact shape the corruption campaign produced.
REFUSED_ITEM_IDS = ("", "architecture.auth-poli\x06y")


@pytest.mark.parametrize("item_id", REFUSED_ITEM_IDS, ids=["empty", "control-character"])
def test_a_row_naming_an_id_the_domain_refuses_is_withheld_rather_than_raised(
    item_id: str,
) -> None:
    """A refusal is spent the way a mismatch is: the row names no item, so it goes.

    Failing towards *fewer* results is the only direction available to a file
    that is derived and unsigned (ADR-0004, SEC-7). The alternative on the table
    was to drop validation and hand the raw string to the canonical store, which
    trades a tool failure for an unvalidated identifier reaching a query.

    Both assertions are load-bearing and they fail for different implementations.
    An empty result is what a caller sees; that alone is also produced by passing
    the string through to a store that happens not to know it, which is the
    version this replaced. The read count is what says the domain refused it
    *here*, before anything was asked about it.
    """
    log: list[str] = []
    row = Ranked(chunk_id=f"{_ulid(1)}#0", item_id=item_id, revision_id=_ulid(1))

    cleared = CanonicalVisibility(
        _RecordingSession(log),
        CONTEXT,
        include_unapproved=False,
        visible_sensitivities=EVERY_SENSITIVITY,
    ).cleared((row,))

    assert cleared == (), "a row the domain will not name cannot be shown"
    assert log.count("get_item_metadata") == 0, (
        "and the id is never handed to the canonical store -- the per-candidate "
        "read never happens, because the domain refused the id first"
    )
