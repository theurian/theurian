"""SQLite implementation of the CanonicalStore port.

Writes are intended to happen inside :func:`write_transaction` (ADR-0018), which
takes the advisory lock and yields the connection :class:`SqliteWriter` is built
from. Nothing here enforces that pairing -- :meth:`SqliteWriter.__init__` takes
any connection -- so it is held by convention at each call site, per ADR-0018's
Milestone 5 amendment. Reads open their own WAL connection, so a
``migrate apply`` write does not block a reader of the state database (NFR-7).

Not NFR-4, which that sentence also cited until 2026-09-01. NFR-4 is "the
previously published index answers every query while a new build runs, zero read
downtime", and the artifact it is about is the *retrieval index*: a separate file
since ADR-0022, republished by writing a new one and swapping a pointer, which no
WAL connection spans. ADR-0018's Neutral consequence made the same mis-citation
and its amendment retracted it -- nothing in this file discharges NFR-4, whose
discharge rests on ADR-0024 points 6 and 7 -- but the retraction had not
travelled to this file (#454). Those points were reconciled on 2026-09-01 across the
six records that state NFR-4's discharge status, five of them corrected to agree
with ADR-0024 and this paragraph among them (#140 member 1): they discharge it, and what remains
owed is a test rather than a mechanism -- no test issues a query while a build is
running, recorded under ADR-0007's Still owed and owned by
`#497 <https://github.com/theurian/theurian/issues/497>`_, which requires this
paragraph to move in the same pull request the test lands in. ADR-0024's
Compliance section carries the argument and names the pins. None of that changes this file: it is
still the state database's WAL that is cited here, and still not NFR-4.

Every line here that turns a stored cell into a value goes through
:func:`_reading`, which answers for the whole class of ways this file can fail to
be one -- see that function and :data:`_ALREADY_ANSWERED` for the key and why it
closes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Final, final

from theurian.domain.context import RequestContext
from theurian.domain.enums import (
    SURFACEABLE_STATUSES,
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    SpecificationStatus,
    TraceNodeType,
    TrustLevel,
)
from theurian.domain.errors import InvariantViolationError
from theurian.domain.identifiers import (
    EdgeId,
    ItemId,
    MigrationId,
    ProjectId,
    RevisionId,
    SpecId,
)
from theurian.domain.knowledge import (
    KnowledgeAlias,
    KnowledgeEvidence,
    KnowledgeItem,
    KnowledgeRelation,
    KnowledgeRevision,
    RevisionMetadata,
    SourceAnchor,
    served_content_hash,
)
from theurian.domain.migration import HistoryDeclaration
from theurian.domain.project import Project
from theurian.domain.specification import (
    Specification,
    TraceabilityEdge,
    TraceNode,
    WalkRecord,
)
from theurian.domain.values import (
    AclGroup,
    ContentHash,
    MediaType,
    TenantId,
    ValidityPeriod,
)
from theurian.infrastructure.sqlite.connection import (
    EngineVersionMismatchError,
    SchemaVersionMismatchError,
    StateDatabaseNotAFileError,
    StateDatabaseUnreadableError,
    StateDirectoryUnwritableError,
    WriteTransactionBusyError,
    open_read_connection,
    read_migration_history,
)

#: What a read can raise that is *not* this file's bytes failing to be a value.
#:
#: The key :func:`_reading` applies is one question -- **does this line interpret
#: bytes that came out of this file?** -- and the members below are the answers of
#: "no" that are still errors. The list is not counted here: it opened at three,
#: and the paragraphs under it record each later joiner and why, so a total
#: written at the top is a number that goes wrong every time the tuple is right.
#:
#: - `FileNotFoundError`: there was nothing to interpret. Its message names the
#:   path the *caller* asked for, not a cell, and the remedy differs -- a state
#:   database that was never built is built by `theurian migrate apply` with
#:   nothing to delete first. Pinned by
#:   `test_a_read_session_reports_a_missing_database_when_it_is_opened`.
#: - `SchemaVersionMismatchError`: the header was interpreted *successfully* and
#:   said a number this build does not support. It already names the same remedy
#:   family and carries no cell.
#: - `EngineVersionMismatchError` (#853): its subclass, for the same reason.
#: - `StateDatabaseUnreadableError`: a nested read has already answered. Reads
#:   nest -- `get_revision`'s mapper calls `_anchors_for` -- and re-wrapping would
#:   replace a type name with `StateDatabaseUnreadableError`, which says nothing.
#:
#: Everything else is the file's fault, and that default is inverted deliberately
#: rather than enumerated. Both statements of this class that had to be redrawn
#: in the index store were enumerations of the *closed* side: a list of message
#: fragments, then a list of exception base classes. Neither could grow fast
#: enough, because the population is a boundary and not a hierarchy. Here the
#: three converter families do not even share a base -- `int` and
#: `datetime.fromisoformat` raise `ValueError`, the enums raise `ValueError`, and
#: every domain value object raises `DomainError`, which descends from
#: `TheurianError` and would have escaped a guard written over `ValueError` alone.
#: That is precisely how the `content_type` face of the measurement above got
#: out.
#: ``WriteTransactionBusyError`` joined this tuple in #484 round three, and its
#: absence is the sharpest illustration of why the key is a boundary rather than
#: a hierarchy. ``_prepare`` classifies contention correctly one layer down --
#: "another process holds this file, wait and retry" -- and the ``except
#: Exception`` below then **re-wrapped that correct answer** into
#: ``StateDatabaseUnreadableError``, which a caller reads as "this file is
#: unusable" and whose cure deletes the state. Measured through
#: ``_verify_history``: the published error read ``cannot be read
#: (WriteTransactionBusyError)`` and the remedy told the operator to discard the
#: FR-K5 tamper evidence the check exists to hold, over a fault that cleared on
#: the next run with the database byte-identical.
#:
#: A conversion undone one layer up is still the defect the conversion was
#: written to prevent, which is why the closure argument for that class is stated
#: over conversion *layers* rather than over any single site.
#:
#: ``StateDirectoryUnwritableError`` (#530) and ``StateDatabaseNotAFileError``
#: (#526) joined for exactly the reason ``WriteTransactionBusyError`` did:
#: ``connection.py`` classifies each correctly one layer down -- "nothing was
#: read, make the directory writable"; "the path holds a named pipe, remove it"
#: -- and re-wrapping either here would put back the delete-your-state cure they
#: exist to replace.
#:
#: **Membership is not a list someone maintains.**
#: ``tests/unit/test_connection_faults.py::
#: test_every_theurian_error_a_read_open_can_raise_is_already_answered`` derives
#: the population from ``connection.py``'s own call graph and fails on a type
#: raised there that is missing here -- which is the failure mode this tuple has
#: had twice.
_ALREADY_ANSWERED: Final = (
    EngineVersionMismatchError,
    FileNotFoundError,
    SchemaVersionMismatchError,
    StateDatabaseNotAFileError,
    StateDatabaseUnreadableError,
    StateDirectoryUnwritableError,
    WriteTransactionBusyError,
)


@contextmanager
def _reading() -> Iterator[None]:
    r"""One statement and the values it produces, with every failure mapped.

    **The block is the unit, not the converter.** An exception raised inside a
    ``with _reading()`` body is thrown into this generator at the ``yield``, so
    acquiring the connection, executing the statement and mapping the rows are
    covered by one guard. That matters because the interpretation is spread
    across all three: `open_read_connection` runs the PRAGMA loop, where
    `sqlite3` decodes SQLite's own error text and a corrupt schema makes that
    text invalid UTF-8, and then `int()`s the stored schema version.

    **Nothing goes inside a block but those three, and at `c7d59b4` every read
    on this class goes through one -- which nothing enforces.**
    :meth:`SqliteCanonicalStore._read_one` and
    :meth:`~SqliteCanonicalStore._read_all` take a statement and a mapper, and
    every read is written in terms of them today, so a read added later has a
    helper to reach for rather than a rule to recall. That is the whole of the
    difference from the index store's guard: :meth:`~SqliteCanonicalStore._conn`
    is still a method on the class, and a new one that calls it directly
    type-checks and lints. It has happened -- ``git grep -c 'self\._conn()'
    67a792c -- '*sqlite/store.py'`` is 15, in a revision of this file with no
    `_reading` in it at all.

    An earlier version of this paragraph said "structural rather than a
    convention", and three reviewers falsified it. Making it structural means an
    AST test over the call sites, in the shape of
    `tests/unit/test_gate_call_sites.py`. Until one exists, the sentence above is
    a count at a commit and must be read as one.

    **The cost, stated rather than discovered later.** A genuine programming
    error inside such a block -- a mistyped column name, an argument count -- is
    now reported as an unreadable state database. It is the better of two wrong
    answers: this one names a remedy that costs seconds and loses nothing, and
    `raise ... from exc` keeps the real cause for whoever has the traceback,
    while a `ValueError` reaching an agent names no remedy and repeats forever.

    **Reads only, in both classes -- and on the writer, interpretations rather
    than reads.** :class:`SqliteWriter` reads a stored value in four places --
    `record_migration`, `applied_migrations`, `get_item` and `append_revision`
    -- and guards three of them; an `INSERT` interprets the caller's domain
    objects, not this file, and reporting a constraint violation as an
    unreadable database would name the wrong cause. The fourth read is
    `append_revision`'s ``SELECT item_id, content_sha256``, left outside a block
    deliberately: past ``BEGIN IMMEDIATE`` a failure is the caller's write
    against the caller's data, and "delete `.theurian/state/`" is
    a destructive remedy for a write that simply did not apply. Only the
    question of *why* one of those two comparisons failed is an interpretation,
    and each of those lines is guarded. Both arms are held by
    `test_a_writers_read_of_a_damaged_cell_answers_without_quoting_it` and
    `test_a_failure_inside_the_write_transaction_never_offers_to_delete_the_state`.

    The index store draws the same line between reads and writes for a reason
    that does *not* transfer -- it withholds the guard from writes because
    "rebuild your index" is the wrong remedy mid-build -- so the line is drawn
    here by the key instead, and it happens to fall in nearly the same place.
    """
    try:
        yield
    except _ALREADY_ANSWERED:
        raise
    except Exception as exc:
        raise StateDatabaseUnreadableError(type(exc).__name__) from exc


#: The read :meth:`SqliteCanonicalStore.read_snapshot` issues to pin its snapshot.
#:
#: Any read of the database file would do; this one interprets nothing. It names
#: no application table, so a schema this build cannot otherwise read still gets
#: the same refusal from ``_prepare`` rather than a different one from here, and
#: it decodes no cell, so the pin cannot itself be what fails to be a value.
_PIN_THE_SNAPSHOT: Final = "SELECT 1 FROM sqlite_master LIMIT 1"


def applied_migrations_of_any_engine(
    database_path: Path, project_id: ProjectId
) -> tuple[tuple[MigrationId, str], ...]:
    """:meth:`SqliteCanonicalStore.applied_migrations` without the engine check (#853)."""
    with _reading():
        rows = read_migration_history(database_path, project_id.value)
        return tuple(_applied_migration_from_row(row) for row in rows)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _opt_dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


@final
class SqliteCanonicalStore:
    """Reads canonical state from one state database.

    The read half of the split, and what the split does buy: no method here
    writes, and :meth:`_conn` opens through :func:`open_read_connection`, which
    passes ``mode=ro`` -- SQLite refuses a write issued on that connection. So a
    caller cannot write by accident through this type; reaching for
    :class:`SqliteWriter` is a deliberate act.

    What the split does not buy is the single-writer guarantee. Pairing a writer
    with an open write transaction is held by convention at each call site
    (ADR-0018, amended in Milestone 5) -- see :class:`SqliteWriter`.
    """

    def __init__(self, database_path: Path) -> None:
        self._path = database_path
        self._connection: sqlite3.Connection | None = None
        self._snapshot_open = False

    def _conn(self) -> sqlite3.Connection:
        if self._connection is None:
            self._connection = open_read_connection(self._path)
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def __enter__(self) -> SqliteCanonicalStore:
        # Opened here rather than at the first read, and that is a security
        # decision rather than symmetry with `__exit__`.
        #
        # `CanonicalVisibility.cleared` is a comprehension over the retriever's
        # rows, so a query that matched nothing never calls `get_item_metadata`,
        # never calls `_conn`, and never opens this connection. The ~0.4 ms of
        # `sqlite3.connect` plus the pragmas plus the schema-version check was
        # therefore charged to exactly those requests that *found* something —
        # and when the response says `count: 0`, that bit says "everything it
        # found is something you may not read".
        #
        # Measured on a 61-document Japanese corpus, 600 interleaved calls: one
        # `knowledge.search` against a probe query classified correctly 88.3% of
        # the time versus a control one character away, +0.60 ms at the median.
        # Six characters of a credential no response contains came back in 836
        # ordinary calls with the response body never read. Opening here takes
        # the same measurement to 57.8%, which is chance.
        #
        # Guarded, because opening is already an interpretation of this file:
        # `open_read_connection` runs the PRAGMA loop -- where `sqlite3` decodes
        # SQLite's own error text, which a corrupt schema makes invalid UTF-8 --
        # and then `int()`s the stored schema version. Both fail here rather
        # than at a read, so a guard confined to the reads would miss them.
        with _reading():
            self._conn()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Every read in the body against one snapshot of the state (ADR-0037 decision 3).

        **Opt-in, and the default read path is unchanged.** Outside this context
        the connection stays in autocommit, where each statement takes its own
        snapshot and a multi-statement walk interleaves with a writer. Both
        directions are driven over one item and a ``migrate apply``-shaped write
        that lands between two reads: the autocommit reader answers one item and
        then two (``test_the_default_read_path_sees_a_commit_that_lands_between_
        two_reads``), a reader inside this context answers one either side
        (``test_a_commit_inside_a_read_snapshot_is_invisible_to_it``).

        Three measurements decide the implementation. The module those two tests
        live in, ``tests/integration/test_canonical_read_snapshot.py``, drives the
        first two below; the third is the reason the refusal exists, and the
        refusal is what keeps anything from reaching it:

        * **The state database runs ``journal_mode = WAL``** -- the pragma
          ``CONNECTION_PRAGMAS`` sets, reported as ``wal`` by this connection --
          so a reader holding a snapshot is *isolated* rather than blocking:
          the writer's ``BEGIN IMMEDIATE`` is accepted while this context is
          open and its ``COMMIT`` returns, and the rows it wrote are invisible
          here until the body ends. An export therefore delays no writer, and
          nothing here can time out waiting for one.
        * **The ``BEGIN`` is deferred, so it takes no snapshot on its own.** With
          ``BEGIN`` alone the *first* read is what pins one, and a writer that
          commits in between is visible to it (measured: 2 items rather than 1).
          :data:`_PIN_THE_SNAPSHOT` is the read that moves the snapshot instant
          to the entry of this context, which is what lets the docstring above
          say "one snapshot" without naming a first statement.
        * **A nested ``BEGIN`` is an error** (``cannot start a transaction within
          a transaction``), and inside :func:`_reading` it would reach the caller
          as a damaged state database. So re-entry is refused by name instead.

        ``ValueError`` for the re-entry, the precedent
        :meth:`~theurian.application.index_builder.IndexBuilder._derive_forest`
        sets: no ``theurian`` command can produce it, so there is no operator to
        carry a remedy to.
        """
        if self._snapshot_open:
            msg = (
                "SqliteCanonicalStore.read_snapshot() is already open on this store. "
                "One snapshot spans the whole walk; call it once, at the top of the read."
            )
            raise ValueError(msg)
        # Inside the guard for the reason :meth:`__enter__` is: acquiring the
        # connection interprets this file, and so does the pin -- deliberately.
        with _reading():
            connection = self._conn()
            connection.execute("BEGIN")
            try:
                connection.execute(_PIN_THE_SNAPSHOT).fetchone()
            except BaseException:
                # The ``BEGIN`` landed, so a failure here would otherwise leave a
                # transaction open on a connection nobody thinks is in one:
                # ``_snapshot_open`` is still False, so the *next* call passes the
                # re-entry check and its ``BEGIN`` fails with "cannot start a
                # transaction within a transaction" -- reported through
                # :func:`_reading` as a damaged state database, which it is not.
                # ``BaseException`` because an interrupt between the two statements
                # leaves the same transaction open as an error does.
                self._end_the_transaction(connection)
                raise
        self._snapshot_open = True
        try:
            yield
        finally:
            self._snapshot_open = False
            self._end_the_transaction(connection)

    def _end_the_transaction(self, connection: sqlite3.Connection) -> None:
        """``ROLLBACK``, and drop the connection if even that will not run.

        ``ROLLBACK`` rather than ``COMMIT``: the connection is ``mode=ro`` and has
        nothing to commit, and this is the spelling
        ``connection.py::_open_transaction`` already uses to end a transaction it
        is abandoning.

        **The failure arm exists so this cannot become the caller's answer.** It
        runs in a ``finally``, so a ``sqlite3.Error`` raised here would replace
        whatever the walk was failing with -- an unmapped ``OperationalError``
        reaching an operator in place of their own error, and a wrong claim if it
        were mapped instead. Closing is what makes swallowing it safe rather than
        merely quiet: the transaction cannot outlive the connection, and
        :meth:`_conn` opens a fresh one on the next read, so the store stays
        usable and no later ``BEGIN`` meets an inherited transaction.

        **On a walk that raised nothing, this arm still runs and its failure is
        still swallowed -- silent to the caller, not to a debugger.**
        ``self._connection is None`` afterward is that record: the success case
        leaves the connection open, so only a ``ROLLBACK`` that actually failed
        closes it, and the two outcomes stay distinguishable from outside without
        a raise (round two, code review LOW).
        """
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            self.close()

    # -- Reading ----------------------------------------------------------

    def _read_one[T](
        self, sql: str, parameters: tuple[str, ...], mapper: Callable[[sqlite3.Row], T]
    ) -> T | None:
        """One row, mapped inside the guard that answers for this file.

        ``parameters`` is a tuple rather than the ``list[Any]`` that used to sit
        in `list_items`: every value this class binds is already a string, and
        saying so removes an `Any` from the module.

        **Not ``Sequence[str]``, which was the first attempt at that and did not
        exclude the mistake it was introduced to exclude.** `str` is itself a
        `Sequence[str]`, so a forgotten comma type-checked under `mypy --strict`
        and bound one parameter per *character*. Measured on SQLite 3.51.2: a
        four-character value against one placeholder raises `ProgrammingError:
        Incorrect number of bindings supplied. The current statement uses 1, and
        there are 4 supplied` -- inside :func:`_reading`, so a caller was told
        their state database was damaged -- and a one-character value against one
        placeholder raises nothing at all and answers with the wrong rows.
        """
        with _reading():
            row = self._conn().execute(sql, parameters).fetchone()
            return None if row is None else mapper(row)

    def _read_all[T](
        self, sql: str, parameters: tuple[str, ...], mapper: Callable[[sqlite3.Row], T]
    ) -> tuple[T, ...]:
        """Every row, mapped inside the guard.

        ``tuple(...)`` rather than a generator returned to the caller: it forces
        the mapping while the guard is still on the stack. A generator would be
        consumed after the ``with`` had exited, which is exactly how the index
        store's first attempt at this left every conversion uncovered.
        """
        with _reading():
            rows = self._conn().execute(sql, parameters).fetchall()
            return tuple(mapper(row) for row in rows)

    # -- Projects ---------------------------------------------------------

    def get_project(self, project_id: ProjectId) -> Project | None:
        return self._read_one(
            "SELECT * FROM projects WHERE project_id = ?",
            (project_id.value,),
            _project_from_row,
        )

    def list_projects(self) -> tuple[Project, ...]:
        return self._read_all("SELECT * FROM projects ORDER BY project_id", (), _project_from_row)

    # -- Knowledge --------------------------------------------------------

    def get_item(self, context: RequestContext, item_id: ItemId) -> KnowledgeItem | None:
        resolved = self._resolve_alias(context.project_id, item_id)
        return self._read_one(
            _ITEM_WITH_CURRENT_CONTENT_SQL
            + "WHERE knowledge_items.project_id = ? AND knowledge_items.item_id = ?",
            (context.project_id.value, resolved.value),
            _item_with_current_content_from_row,
        )

    def get_item_exact(self, context: RequestContext, item_id: ItemId) -> KnowledgeItem | None:
        """The row ``item_id`` literally names, with no `_resolve_alias` (T-21).

        `get_item` above resolves an alias before this same read, which is right
        for *reaching* a renamed item but wrong for deciding whether a
        *referenced* id may surface. An `addAlias` key is an author-chosen string:
        a key equal to a `rejected` item's id resolves through `get_item` to the
        approved item it points at, so a gate keyed on the resolved status clears
        as that approved item and publishes the rejected item's content.
        `_relation_is_visible` therefore reads each endpoint without resolving --
        through `get_item_exact_metadata`, this read's body-free form, since it
        decides on the row's status and sensitivity (0.2.3, T-26) and, since
        2026-12-04 (#1034), its `current_revision_id` pointer, none of which is the
        body. This joined read's
        caller is `CanonicalVisibility._served_item`: the GHSA-3f65 content check,
        on a row the gate has already cleared, hashes the current body of that
        row's item -- not of wherever a second alias hop would lead.
        """
        return self._read_one(
            _ITEM_WITH_CURRENT_CONTENT_SQL
            + "WHERE knowledge_items.project_id = ? AND knowledge_items.item_id = ?",
            (context.project_id.value, item_id.value),
            _item_with_current_content_from_row,
        )

    def get_item_metadata(self, context: RequestContext, item_id: ItemId) -> KnowledgeItem | None:
        """`get_item`'s pointer row **without joining its body** (0.2.3).

        `get_item` above `LEFT JOIN`s the current revision to recompute
        `current_served_content_sha256` from its title and body, so SQLite
        materialises the whole body before the caller has decided anything. Every
        gate that reads then withholds -- `knowledge.get`, `_relation_is_visible`,
        `CanonicalVisibility._may_surface` -- decides on `status` and
        `sensitivity`, both of which live on `knowledge_items` itself, yet paid to
        read a *withheld* item's body first: the refusal's wall-clock then scaled
        with that body's size, an existence-and-size oracle a caller could measure
        for content it may not read. This read (`get_item_exact_metadata` for
        `_relation_is_visible`) answers the gate from the pointer row alone; a
        body is read only after the item has cleared it -- by `knowledge.get`
        through `current_revision`; on search by `CanonicalVisibility._served_item`
        through `get_item_exact`, the GHSA-3f65 content check, memoised per
        distinct item with a row that clears status, sensitivity and revision,
        served or not, and by `ResultGate._surfaced` through `get_revision` for
        each of the first `limit` candidates -- and `_relation_is_visible` reads
        none.

        Resolves aliases like `get_item` -- reachability may follow a rename. The
        returned item carries `current_served_content_sha256=None` because no body
        was read to hash, exactly as `list_items` leaves it, so the serve gate
        treats it as unverifiable and withholds on it: the GHSA-3f65 content check
        therefore reads the full item through `get_item_exact`, never this one.
        """
        resolved = self._resolve_alias(context.project_id, item_id)
        return self._read_one(
            _ITEM_METADATA_SQL,
            (context.project_id.value, resolved.value),
            _item_from_row,
        )

    def get_item_exact_metadata(
        self, context: RequestContext, item_id: ItemId
    ) -> KnowledgeItem | None:
        """`get_item_metadata` with no `_resolve_alias` (T-21), the body-free
        counterpart of `get_item_exact`.

        `_relation_is_visible` gates each endpoint, through `_gated_endpoint`, on
        status, sensitivity and, since 2026-12-04 (#1034), a non-null
        `current_revision_id` -- three columns of this row, the last a pointer and
        not the body -- and never needs the body, so it reads the row the id
        literally names through this: a visibility decision on a *referenced* id
        judges the named row by its own status, and now does so without
        materialising that row's body (0.2.3).
        """
        return self._read_one(
            _ITEM_METADATA_SQL,
            (context.project_id.value, item_id.value),
            _item_from_row,
        )

    def _resolve_alias(self, project_id: ProjectId, item_id: ItemId) -> ItemId:
        alias = self._read_one(
            "SELECT item_id FROM knowledge_aliases WHERE project_id = ? AND alias = ?",
            (project_id.value, item_id.value),
            lambda row: ItemId(row["item_id"]),
        )
        return item_id if alias is None else alias

    def get_revision(
        self, context: RequestContext, revision_id: RevisionId
    ) -> KnowledgeRevision | None:
        return self._read_one(
            "SELECT * FROM knowledge_revisions WHERE project_id = ? AND revision_id = ?",
            (context.project_id.value, revision_id.value),
            lambda row: _revision_from_row(row, self._anchors_for(revision_id)),
        )

    def current_revision(
        self, context: RequestContext, item: KnowledgeItem
    ) -> KnowledgeRevision | None:
        """Dereference ``item``'s pointer, refusing a revision that is not its own.

        **The read-side half of the pointer invariant, and the only half that
        answers for a database nothing in this process wrote.**
        :meth:`SqliteWriter._refuse_pointer_to_another_items_revision` stops this
        store *recording* a ``current_revision_id`` that names a sibling item's
        revision; it cannot stop a value already on the page from being one.
        Every writer path in this build goes through that guard, and a state
        database is a derived, unsigned, git-ignored file (ADR-0004, SEC-7) that
        any local process can edit, so "no writer of ours produced this" is not
        the same statement as "this cannot be read back".

        A foreign pointer is the corruption with no structural evidence at all: a
        sibling's revision id is type-valid, satisfies the composite foreign key
        `(project_id, current_revision_id)`, leaves ``PRAGMA foreign_key_check``
        empty, and moves neither ``#30`` integrity count -- the row keeps its
        `project_id` and its `status`, so it stays inside both counted scopes.
        Measured before this guard existed, one ``UPDATE`` of that one cell made
        ``knowledge.get`` publish a `rejected` revision's title and full body
        under ``status: 'approved'`` with no ``integrity`` key.

        Reported as a damaged state database rather than as a missing item.
        ``None`` here would hand a caller "not present" for a row that is present
        and unreadable, which is the gap
        ``tests/integration/test_canonical_store_corruption.py`` records for the
        `item_id` cell; there the row genuinely cannot be located, while here it
        can, and its content is exactly what must not be served.
        :class:`~theurian.infrastructure.sqlite.connection.StateDatabaseUnreadableError`
        is that answer, and it is the same one this cell already produces when it
        holds something that is not an id at all -- so the two damage shapes are
        indistinguishable to a caller, which is what stops the refusal itself
        becoming a bit about which one happened.

        One additional indexed lookup per dereference at worst, and usually none:
        the revision row is the one this method was going to fetch anyway.
        """
        if item.current_revision_id is None:
            return None
        revision = self.get_revision(context, item.current_revision_id)
        # Inside the guard because deciding this *is* an interpretation of bytes
        # that came out of this file -- the same key :func:`_reading` applies
        # everywhere else in this class -- and because the conversion is what
        # keeps the ids out of the message a caller sees. The
        # `InvariantViolationError` below names no cell and no id even so: it
        # travels on ``__cause__``, and Typer renders the whole chain to whoever
        # runs the CLI.
        with _reading():
            if revision is not None and not item.owns(revision):
                msg = (
                    "A knowledge_items.current_revision_id names a revision that belongs to "
                    "another item, so the item and the revision disagree about which item "
                    "this is."
                )
                raise InvariantViolationError(msg)
        return revision

    def _anchors_for(self, revision_id: RevisionId) -> tuple[SourceAnchor, ...]:
        return self._read_all(
            "SELECT * FROM source_anchors WHERE revision_id = ? ORDER BY anchor_id",
            (revision_id.value,),
            _anchor_from_row,
        )

    def list_revisions(
        self, context: RequestContext, item_id: ItemId
    ) -> tuple[KnowledgeRevision, ...]:
        resolved = self._resolve_alias(context.project_id, item_id)
        return self._read_all(
            "SELECT * FROM knowledge_revisions WHERE project_id = ? AND item_id = ? "
            "ORDER BY revision_id",
            (context.project_id.value, resolved.value),
            lambda row: _revision_from_row(row, self._anchors_for(RevisionId(row["revision_id"]))),
        )

    def list_items(
        self,
        context: RequestContext,
        *,
        namespace: str | None = None,
    ) -> tuple[KnowledgeItem, ...]:
        # No `current_at` here -- see the port's docstring
        # (`domain/ports/canonical_store.py`) for why a SQL-side comparison of
        # `valid_from`/`valid_to` against a bound moment was removed rather
        # than fixed: it compared them as SQLite TEXT, which is a
        # lexicographic ordering of the ISO-8601 string rather than of the
        # absolute instant it names, and it silently disagreed with
        # `ValidityPeriod.contains` whenever the two sides were authored in
        # different UTC offsets.
        sql = "SELECT * FROM knowledge_items WHERE project_id = ?"
        params: tuple[str, ...] = (context.project_id.value,)
        if namespace is not None:
            sql += " AND namespace = ?"
            params += (namespace,)
        sql += " ORDER BY item_id"
        return self._read_all(sql, params, _item_from_row)

    def list_items_by_status(
        self,
        context: RequestContext,
        *,
        statuses: frozenset[KnowledgeStatus],
        sensitivities: frozenset[Sensitivity],
    ) -> tuple[KnowledgeItem, ...]:
        # A two-axis filtered read with no visibility semantics. The caller passes
        # the sets it has already resolved, so the `may_surface` gate and the
        # deployment's sensitivity grant both stay in the tool layer
        # (`search._scan`) where the security enumeration expects them and this
        # adapter never consults either. `knowledge.search`'s substring fallback is
        # the caller; filtering in SQL is what keeps its response time from scaling
        # with the retired rows it withholds -- the `search._scan` sibling of the
        # channel #19 closed for `knowledge.status` (T-17, SEC-13, #158, #119).
        #
        # An empty set on either axis short-circuits to `()`: nothing can match, so a
        # query would only return zero rows. Both guards are defensive --
        # `search._scan` always resolves at least APPROVED into the first
        # (`may_surface(APPROVED, include_unapproved=False)` is always true), and
        # `AuthorizationGrant` refuses at construction to hold an empty second. Each
        # `sorted()` only fixes the bind order: the statement text is `?, ?, ?`
        # regardless of the values.
        if not statuses or not sensitivities:
            return ()
        values = tuple(sorted(s.value for s in statuses))
        placeholders = ", ".join("?" for _ in values)
        levels = tuple(sorted(s.value for s in sensitivities))
        level_placeholders = ", ".join("?" for _ in levels)
        # `INDEXED BY idx_items_status`, not left to the planner, and that hint is
        # the whole of what keeps the retired rows out of its timing.
        # `idx_items_status` is `(project_id, status)`; the primary key gives a second index
        # `(project_id, item_id)`. `ORDER BY item_id` -- the order the substring
        # scan's `limit` cutoff depends on, so the result set stays identical to the
        # `list_items` path #158 replaced -- makes the planner *prefer* the primary
        # key, because it satisfies the sort with no temp b-tree. Preferring it
        # means seeking on `project_id` alone and reading every row of the project,
        # the discarded ones included, to apply `status` as a post-filter: measured
        # on the pre-#119 statement, VM steps then grew 75 -> 325 -> 1575 across
        # 0/50/300 filtered-out rows, which is the O(retired) channel this read
        # exists to close (T-17, SEC-13, #158). Forcing `idx_items_status` seeks
        # straight to the in-set rows and sorts only those in a bounded temp b-tree:
        # 118 -> 119 -> 119 on that same statement, flat. The
        # force is also structural, not advisory -- drop or rename the index and the
        # query fails loudly rather than silently falling back to the seek on
        # `project_id` alone that reopens the channel.
        #
        # The `sensitivity` predicate rides along and is *not* flat in the same way,
        # because no index carries that column: the seek locates the in-status rows
        # and this drops the above-ceiling ones after they have been fetched from the
        # table. So this statement carries a term that grows with the rows it
        # withholds. It is accepted rather than absent, which means saying how large
        # it is in the unit the residual it is measured against uses.
        #
        # Measured on SQLite 3.47.1 against this schema, an `approved` project with
        # 50 rows an `internal` ceiling admits and 0/50/300/1,000/3,000 above it,
        # median of 60 warm in-process calls: VM steps 1,816 -> 2,116 -> 3,616 ->
        # 7,816 -> 19,816 and 363 -> 373 -> 423 -> 552 -> 957 us, while the rows
        # crossing into Python stayed at 50 throughout. That is **6.0 VM steps and
        # about 0.20 us per above-ceiling row**, linear, with no threshold in it.
        # The step count is exact and reproduces anywhere; the microseconds are this
        # machine's, which is why they are quoted to two figures.
        #
        # **Bounded by the corpus, not by the ask.** This statement carries no
        # `LIMIT` -- `search._scan` cuts in Python, after the whole result set has
        # been built -- so the term is proportional to every above-ceiling row in the
        # project, and no caller can shrink it by asking for less.
        #
        # **What it is worth is a per-row comparison and only a per-row one.** The
        # ranked path already accepts, and the threat model records, a canonical read
        # of 14.7 us per withheld row (T-17); this is about 70 times smaller per row.
        # **That base is the stale build's**: it was taken on a published build
        # that still held the withdrawn rows, and re-taken 2026-09-01 against a
        # real index and its purged twin (`ec0dbcd`;
        # `docs/work-logs/2026-09-01-472-purged-build-re-measurement.md`, F2/F1')
        # the stale build reproduces the shape at 24.3 us per withheld row while a
        # purged build carries no per-withheld-row term at all. So the comparison
        # holds inside the window between a withdrawal and its purge; outside it
        # there is no other side to be seventy times smaller than. This term is
        # not like that -- it is corpus-bounded and a purge does not touch it.
        # Compared as totals the two say nothing to each other, because they are
        # bounded by different populations. Against the end-to-end noise floor the
        # threat model records for a real client -- 1.40 ms across the loopback hop
        # (TB-1) -- this term needs on the order of 7,000 above-ceiling rows in one
        # project to reach a single floor's width, which is where the acceptance
        # stops being obvious and the flattening below stops being optional.
        #
        # **`count_surfaceable_by_status` took the same axis in #119 phase 6 and
        # carries a larger term of the same shape** -- 0.54 us per above-ceiling
        # row against this method's 0.20, because it interprets the level rather
        # than matching it in SQL. Measured and argued at that method, not here,
        # so the two acceptances stay separately checkable. Neither covers
        # `count_surfaceable_items`, which takes no grant: that is the live half
        # of the #30 integrity comparison, and it stays on the ungated
        # population deliberately (see both methods below).
        #
        # Flattening it exactly means adding `sensitivity` as a third column of
        # `idx_items_status` (measured: 2,032 steps at both 0 and 1,000 above the
        # ceiling, on the fixture the earlier note used), which bumps SCHEMA_VERSION
        # and so invalidates every existing state database. That was not a change
        # #119 phase 2 could make, since its contract was that an allow-all
        # deployment behaves as it did. No phase owns that change: its analysis
        # is on https://github.com/theurian/theurian/issues/338, closed
        # 2026-09-05 by the tracker sweep.
        sql = (
            "SELECT * FROM knowledge_items INDEXED BY idx_items_status "  # noqa: S608 - placeholders only
            f"WHERE project_id = ? AND status IN ({placeholders}) "
            f"AND sensitivity IN ({level_placeholders}) "
            "ORDER BY item_id"
        )
        params = (context.project_id.value, *values, *levels)
        return self._read_all(sql, params, _item_from_row)

    def count_surfaceable_by_status(
        self, context: RequestContext, *, sensitivities: frozenset[Sensitivity]
    ) -> dict[str, int]:
        # Count in SQL so this read's work does not scale with the retired rows
        # `knowledge.status` withholds. Filtering `list_items`
        # in Python read every row, which made the tool's response time scale
        # with the withheld count -- subtracting the published `itemCount`
        # recovered it (T-17; #158 owns the `search._scan` sibling). The `IN`
        # list is `SURFACEABLE_STATUSES` itself, so a status added to the domain
        # set reaches the query with no second edit here. `sorted()` only fixes
        # the bind order and is defensive: the statement text is `?, ?, ?`
        # regardless of the values, and the result order comes from the SQL
        # `ORDER BY status, sensitivity`. `GROUP BY` returns no row for a status with no
        # items, which keeps the mapping identical to the old first-appearance
        # loop. The seek on `idx_items_status(project_id, status)` still skips
        # every retired row, but this is no longer a *covering* scan -- the
        # `sensitivity` column it also reads is not in the index, so each
        # in-status row is fetched from the table (measured below).
        #
        # The `sensitivity` axis joins it in #119 phase 6, because these counts are
        # published and a statistic over rows the caller may not see is a
        # disclosure whatever tool carries it (SEC-13, T-17). What differs from
        # `list_items_by_status` above is *where* the axis is applied, and the
        # difference is deliberate.
        #
        # **Aggregated in SQL, admitted in Python, and the level is interpreted
        # rather than matched.** `GROUP BY status, sensitivity` still counts in
        # SQLite -- at most `len(SURFACEABLE_STATUSES) * len(Sensitivity)` rows
        # ever cross into Python, whatever the corpus holds -- and the grant then
        # decides which groups are summed. A second `sensitivity IN (?, ?)`
        # predicate beside the status one would read the same rows for the same
        # cost and was written that way first; it was changed because it makes a
        # *damaged* cell silent. A `sensitivity` SQLite cannot match drops out of
        # the `IN` list exactly as an above-ceiling row does, so a corrupt column
        # answers `itemCount: 0` over a project holding two items, with no
        # refusal and no `integrity` -- while `knowledge.search` and
        # `knowledge.get` both refuse the same cell, because `_item_from_row`
        # interprets it. Measured, on the whole-schema sweep in
        # `test_canonical_store_corruption.py`: the predicate form added
        # `('knowledge.status', 'knowledge_items', 'sensitivity')` to
        # `UNDETECTED_UNDERREPORT`, whose own docstring says a new member is a
        # failure rather than an expectation to update. `Sensitivity(...)` here
        # raises inside `_reading`, so the cell refuses with a remedy and names
        # nothing of itself, which is what the other two tools already did.
        #
        # **What that costs, measured rather than asserted, because it is not
        # free.** Both forms lose the covering index -- nothing indexes
        # `sensitivity`, so the seek on `(project_id, status)` still skips every
        # retired row and each *in-status* row is then fetched from the table --
        # and the `GROUP BY` over two columns needs a temp b-tree the one-column
        # form does not. On SQLite 3.47.1, a project of 50 in-ceiling `approved`
        # rows plus 0/50/300/1,000/3,000 above-ceiling ones, median of 60 warm
        # in-process calls:
        #
        #                      VM steps per above-ceiling row   us per row
        #   ungated (pre-#119)              9.0 (and counts it)      0.14
        #   `sensitivity IN (...)`          7.0                      0.20
        #   `GROUP BY status, sensitivity` 17.0                      0.54
        #
        # So interpretation costs about 0.34 us per above-ceiling row over the
        # predicate form, linear, with no threshold. It is corpus-bounded and no
        # caller can shrink it -- the same shape `list_items_by_status` accepts at
        # 0.20 us/row -- and against the 1.40 ms end-to-end floor the threat model
        # records for a real client (TB-1) it needs on the order of 2,600
        # above-ceiling rows in one project to reach a single floor's width,
        # where the predicate form needs about 7,000. The trade is a factor of
        # 2.6 on an accepted residual against a *new* false published claim, and
        # it is taken in that direction deliberately.
        # Indexing the column -- `sensitivity` as a third column of
        # `idx_items_status` -- makes this statement covering and removes its
        # temp b-tree, but does not flatten it: it has no `sensitivity`
        # predicate, so its term falls from 17.0 to 10.0 VM steps per
        # above-ceiling row (measured with the shipped DDL on SQLite 3.53.1, at 0
        # and 1,000 above the ceiling), where `list_items_by_status`'s goes flat.
        # No phase owns that change: its analysis is on
        # https://github.com/theurian/theurian/issues/338, closed 2026-09-05 by
        # the tracker sweep.
        #
        # An empty grant short-circuits: nothing can match, and
        # `AuthorizationGrant` refuses to hold an empty set, so this is
        # defensive.
        #
        # **The narrowing stops here.** `count_surfaceable_items` below is the
        # #30 integrity comparison's live half and takes no grant, so a
        # deployment that serves less than it holds never reports damage from its
        # own ceiling -- see that method and the port for why the comparison
        # stays on the ungated population at both ends.
        if not sensitivities:
            return {}
        statuses = tuple(sorted(s.value for s in SURFACEABLE_STATUSES))
        placeholders = ", ".join("?" for _ in statuses)
        sql = (
            "SELECT status, sensitivity, COUNT(*) AS n "  # noqa: S608 - placeholders only
            f"FROM knowledge_items WHERE project_id = ? AND status IN ({placeholders}) "
            "GROUP BY status, sensitivity ORDER BY status, sensitivity"
        )
        params = (context.project_id.value, *statuses)
        groups = self._read_all(
            sql,
            params,
            lambda row: (str(row["status"]), Sensitivity(row["sensitivity"]), int(row["n"])),
        )
        # Ordered by the SQL `ORDER BY`, so the mapping this tool publishes is a
        # function of the rows and not of a dict's insertion history.
        admitted = tuple(
            (status, count) for status, level, count in groups if level in sensitivities
        )
        return {
            status: sum(n for other, n in admitted if other == status) for status, _ in admitted
        }

    def count_surfaceable_items(self, context: RequestContext) -> int:
        # The same *status* population `count_surfaceable_by_status` groups,
        # totalled in SQL and **not narrowed by any deployment ceiling**, for the
        # one comparison that must stay ceiling-blind at both ends: the MCP
        # layer's integrity comparison checks it against `project_integrity`'s
        # recorded count (#30 PR2), and that record is written by `migrate apply` from
        # the rows it wrote, knowing no ceiling.
        #
        # `knowledge.status` used to skip this read and pass the sum of its own
        # breakdown instead -- one query fewer, and identical while the two
        # predicates were identical. #119 phase 6 made them differ: the breakdown
        # is narrowed to what that tool publishes, so its sum is no longer this
        # number, and passing it would have made every restricted deployment
        # report `damageDetected` on a healthy project. The saved query was
        # bought back rather than the population being quietly widened.
        #
        # `INDEXED BY idx_items_status`, measured as `SEARCH knowledge_items
        # USING COVERING INDEX idx_items_status (project_id=? AND status=?)` --
        # the seek form, so the non-surfaceable rows are never read and the cost is
        # O(surfaceable): 129 -> 130 -> 130 VM steps across 0, 50 and 300
        # non-surfaceable rows, flat where the channel T-17 describes would grow.
        #
        # **The planner picks the same index unaided here, and the force is still
        # not decoration.** Measured without it: the same plan, 133 -> 134 -> 134.
        # `list_items_by_status` is where leaving the choice open was measured to
        # go wrong -- its `ORDER BY item_id` made the primary key look cheaper, so
        # the planner seeked on `project_id` alone and post-filtered `status`,
        # reading every withheld row (75 -> 325 -> 1575, measured on the pre-#119
        # statement). This query has no such
        # pull today. The force is what keeps that a property of the statement
        # rather than of a cost estimate: drop or rename the index and this fails
        # loudly; without the hint, a dropped index would quietly reopen the
        # channel (SEC-13, #158).
        statuses = tuple(sorted(s.value for s in SURFACEABLE_STATUSES))
        placeholders = ", ".join("?" for _ in statuses)
        count = self._read_one(
            "SELECT COUNT(*) AS n FROM knowledge_items "  # noqa: S608 - placeholders only
            f"INDEXED BY idx_items_status WHERE project_id = ? AND status IN ({placeholders})",
            (context.project_id.value, *statuses),
            lambda row: int(row["n"]),
        )
        # `COUNT(*)` always returns a row, so this never falls through; the guard
        # is defensive, as in `count_migration_history`.
        return 0 if count is None else count

    def expected_surfaceable_count(self, project_id: ProjectId) -> int | None:
        # The writer's own record of how many of this project's items are
        # surfaceable, ceiling-blind, written inside the transaction that
        # produced the rows (#30 PR2). `None` means
        # the row is absent, which the detector reads as damage rather than as
        # "not recorded": `migrate apply` writes it whenever it creates a
        # database or applies a migration, and `is_supported` refuses every
        # database written before this table existed.
        #
        # `int()` over the cell is an interpretation of this file like any other,
        # so a cell that is not a number refuses through `_reading` with a remedy
        # rather than being silently read as 0 -- which would fabricate a damage
        # report, or hide one, depending on what the live count happens to be.
        return self._read_one(
            "SELECT expected_surfaceable_count AS n FROM project_integrity WHERE project_id = ?",
            (project_id.value,),
            lambda row: int(row["n"]),
        )

    def list_relations(
        self, context: RequestContext, item_id: ItemId
    ) -> tuple[KnowledgeRelation, ...]:
        """Relations touching ``item_id`` in either direction.

        Only one direction is stored; the inverse is synthesised so a caller
        never has to know which way an author happened to write it.

        Resolves aliases, so a query by a retired id reaches the renamed item's
        edges -- and the inverse mapping is then keyed on the *resolved* id, which
        is why a caller deciding what a **literally named** item publishes reads
        :meth:`list_relations_by_literal_id` instead.
        """
        resolved = self._resolve_alias(context.project_id, item_id)
        return self._relations_keyed_on(context, resolved)

    def list_relations_by_literal_id(
        self, context: RequestContext, item_id: ItemId
    ) -> tuple[KnowledgeRelation, ...]:
        """:meth:`list_relations` with no `_resolve_alias` (T-21).

        The relation-shaped member of the family `get_item_exact` and
        `get_item_exact_metadata` record: **reachability may resolve an alias;
        authority -- and, here, authorship -- must read the row the id literally
        names.** An `addAlias` key is a string an author chooses freely, so an
        item's own id can also be a key pointing somewhere else. Asked through
        `list_relations`, such an item's query is answered from the *target*'s
        edges, and every returned row carries the target as its `source_item_id`
        -- so a caller that keeps the rows whose source is the id it asked for
        keeps none of them, and the item's own edges vanish from a derived
        artifact while `knowledge.get` still publishes them (ADR-0037 decision 4,
        measured on an OKF bundle in PR #809 round one).

        The inverse mapping is keyed on ``item_id`` for the same reason the query
        is: an incoming invertible edge must come back as *this* item's outgoing
        one, and comparing against a resolved id would leave it in the stored
        orientation.
        """
        return self._relations_keyed_on(context, item_id)

    def _relations_keyed_on(
        self, context: RequestContext, item_id: ItemId
    ) -> tuple[KnowledgeRelation, ...]:
        """Both directions and the inverse mapping, for whichever id was chosen.

        One spelling for the two public reads above, which differ in exactly one
        step -- whether an alias was resolved first. Written once because the
        query key and the mapping key have to be *the same* id: keyed on
        different ids, a non-invertible incoming edge comes back naming neither
        of them and reads as a false self-edge on whoever renders it.
        """
        stored = self._read_all(
            "SELECT * FROM knowledge_relations WHERE project_id = ? "
            "AND (source_item_id = ? OR target_item_id = ?) "
            "ORDER BY source_item_id, relation_type, target_item_id",
            (context.project_id.value, item_id.value, item_id.value),
            _relation_from_row,
        )

        # Outside the guard deliberately: this loop reads `INVERSE_RELATIONS`
        # and already-constructed domain objects, never a cell, so a failure
        # here would be a domain bug and must not be reported as a damaged file.
        relations: list[KnowledgeRelation] = []
        for relation in stored:
            if relation.source_item_id == item_id:
                relations.append(relation)
            elif (inverse := relation.inverse) is not None:
                relations.append(inverse)
            else:
                relations.append(relation)
        return tuple(relations)

    def list_aliases(self, context: RequestContext) -> tuple[KnowledgeAlias, ...]:
        return self._read_all(
            "SELECT * FROM knowledge_aliases WHERE project_id = ? ORDER BY alias",
            (context.project_id.value,),
            _alias_from_row,
        )

    def list_evidence(
        self, context: RequestContext, item_id: ItemId
    ) -> tuple[KnowledgeEvidence, ...]:
        return self._read_all(
            "SELECT * FROM knowledge_evidence WHERE project_id = ? AND item_id = ? "
            "ORDER BY evidence_id",
            (context.project_id.value, item_id.value),
            _evidence_from_row,
        )

    # -- Specifications ---------------------------------------------------

    def get_specification(self, context: RequestContext, spec_id: SpecId) -> Specification | None:
        return self._read_one(
            "SELECT * FROM specifications WHERE project_id = ? AND spec_id = ?",
            (context.project_id.value, spec_id.value),
            _specification_from_row,
        )

    def list_specifications(self, context: RequestContext) -> tuple[Specification, ...]:
        return self._read_all(
            "SELECT * FROM specifications WHERE project_id = ? ORDER BY spec_id",
            (context.project_id.value,),
            _specification_from_row,
        )

    # -- Traceability -----------------------------------------------------

    def list_traceability_edges(
        self,
        context: RequestContext,
        *,
        source: TraceNode | None = None,
        target: TraceNode | None = None,
    ) -> tuple[TraceabilityEdge, ...]:
        sql = "SELECT * FROM traceability_edges WHERE project_id = ?"
        parameters: tuple[str, ...] = (context.project_id.value,)
        if source is not None:
            sql += " AND source_type = ? AND source_id = ?"
            parameters += (source.node_type.value, source.node_id)
        if target is not None:
            sql += " AND target_type = ? AND target_id = ?"
            parameters += (target.node_type.value, target.node_id)
        return self._read_all(sql + " ORDER BY edge_id", parameters, _edge_from_row)

    def walk_record(self) -> WalkRecord | None:
        """The stored walk record, or ``None`` without a ``schema_metadata`` row."""
        with _reading():
            return SqliteWriter.read_walk_record(self._conn())

    # -- Migration history ------------------------------------------------

    def applied_migrations(self, project_id: ProjectId) -> tuple[tuple[MigrationId, str], ...]:
        return self._read_all(
            "SELECT migration_id, checksum FROM migration_history WHERE project_id = ? "
            "ORDER BY sequence",
            (project_id.value,),
            _applied_migration_from_row,
        )

    def count_migration_history(self, project_id: ProjectId) -> int:
        # A bare COUNT over one project's migration-history rows, for the #30
        # integrity signal. It interprets no migration cell -- neither the id nor
        # the checksum, unlike `applied_migrations` above -- so a damaged one
        # cannot make this refuse or leak; the tool compares the number against
        # the active pointer's `migration_count` and discloses a mismatch.
        #
        # `INDEXED BY` forces `idx_migration_history_sequence(project_id,
        # sequence)`, which serves this as `USING COVERING INDEX
        # (project_id=?)` -- a scan of one project's index entries, O(this
        # project's migrations) and never the table. `migration_history` holds no
        # knowledge items, so calling it on every `knowledge.search` reopens none
        # of the O(withheld) timing channels #158 and #19 closed. The force
        # is structural like `list_items_by_status`'s: drop or rename the index
        # and the query fails loudly.
        # `COUNT(*)` returns exactly one row, so `_read_one` never yields None
        # here; the guard is defensive.
        count = self._read_one(
            "SELECT COUNT(*) AS n FROM migration_history "
            "INDEXED BY idx_migration_history_sequence WHERE project_id = ?",
            (project_id.value,),
            lambda row: int(row["n"]),
        )
        return 0 if count is None else count


@final
class SqliteWriter:
    """Writes to one state database: appends, updates and deletes.

    Built by convention from the connection :func:`write_transaction` yields,
    which holds the advisory lock for the duration of the transaction. The
    constructor takes any :class:`sqlite3.Connection`, so what pairs a writer
    with an open transaction is each call site rather than this type --
    ``git grep -n 'SqliteWriter(' -- packages/theurian-core/src ':!*/sqlite/store.py'``
    lists the sites that have to hold it. The exclusion is not decoration: the
    key without it matches this very line, so the docstring would count itself as
    a call site. That is ADR-0018's guarantee held by convention
    at each call site, per its Milestone 5 amendment. No phase owns the single
    interface the ADR leaves owed; the analysis is on #439, closed 2026-09-05 by
    the tracker sweep.

    Revisions are the append-only part (INV-1), not the class: see
    :meth:`append_revision`, and :meth:`remove_relation` and
    :meth:`supersede_specification` for the delete and the update this surface
    also carries.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection

    # -- Projects ---------------------------------------------------------

    def register_project(self, project: Project) -> None:
        self._conn.execute(
            "INSERT INTO projects (project_id, root_path, repository_url, default_branch, "
            "knowledge_directory, tenant_id, registered_at, last_seen_commit) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project_id) DO UPDATE SET "
            "  root_path = excluded.root_path, "
            "  repository_url = excluded.repository_url, "
            "  default_branch = excluded.default_branch, "
            "  knowledge_directory = excluded.knowledge_directory, "
            "  last_seen_commit = excluded.last_seen_commit",
            (
                project.project_id.value,
                project.root_path,
                project.repository_url,
                project.default_branch,
                str(project.knowledge_directory),
                project.tenant_id.value,
                project.registered_at.isoformat(),
                project.last_seen_commit,
            ),
        )

    def unregister_project(self, project_id: ProjectId) -> None:
        """Remove a registration. Cascades to derived rows only.

        Git-tracked content under ``.theurian/`` is untouched -- this store holds
        a projection of it, never the original (ADR-0004).
        """
        self._conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id.value,))

    # -- Knowledge --------------------------------------------------------

    def append_revision(self, revision: KnowledgeRevision) -> None:
        """Append an immutable revision (INV-1).

        Raises:
            InvariantViolationError: If the id is already held -- by a different
                item, or by this one with different content. Re-appending the
                *identical* revision is allowed, because re-applying a migration
                must be a no-op (FR-K8).
            StateDatabaseUnreadableError: If a cell the refusal compares is not
                the kind of value it claims to be. Distinguished from the above
                because the two remedies disagree -- see
                :meth:`_refuse_unless_it_is_the_same_revision`.
        """
        existing = self._conn.execute(
            "SELECT item_id, content_sha256 FROM knowledge_revisions "
            "WHERE revision_id = ? AND project_id = ?",
            (revision.revision_id.value, revision.project_id.value),
        ).fetchone()
        if existing is not None:
            self._refuse_unless_it_is_the_same_revision(existing, revision)
            return

        metadata = revision.metadata
        self._conn.execute(
            "INSERT INTO knowledge_revisions (revision_id, item_id, project_id, migration_id, "
            "title, body, content_type, content_sha256, kind, namespace, status, trust_level, "
            "sensitivity, owner, tenant_id, acl_group, labels, scope_paths, structured, "
            "valid_from, valid_to, author, created_at, source_commit) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                revision.revision_id.value,
                revision.item_id.value,
                revision.project_id.value,
                revision.migration_id.value,
                revision.title,
                revision.body,
                str(revision.content_type),
                revision.content_sha256.value,
                metadata.kind.value,
                metadata.namespace,
                metadata.status.value,
                metadata.trust_level.value,
                metadata.sensitivity.value,
                metadata.owner,
                metadata.tenant_id.value,
                metadata.acl_group.value,
                json.dumps(list(metadata.labels)),
                json.dumps(list(metadata.scope_paths)),
                None if revision.structured is None else json.dumps(revision.structured),
                revision.validity.valid_from.isoformat(),
                None
                if revision.validity.valid_to is None
                else revision.validity.valid_to.isoformat(),
                revision.author,
                revision.created_at.isoformat(),
                revision.source_commit,
            ),
        )

        for anchor in revision.source_anchors:
            self._insert_anchor(revision.project_id, revision.revision_id, anchor)

    @staticmethod
    def _refuse_unless_it_is_the_same_revision(
        existing: sqlite3.Row, revision: KnowledgeRevision
    ) -> None:
        """Return only when the stored row *is* the revision being appended.

        Reached when the id is already present, which FR-K8 requires to be the
        ordinary case: ``theurian migrate apply`` repeats every append of every
        migration it has already applied. Sameness therefore has to be decided
        here, and by more than the id.

        Both arms compare opaque strings, so the guard's key -- does this line
        interpret bytes that came out of this file? -- is answered "no" for the
        comparisons themselves. Only the question of *why* a comparison failed is
        an interpretation, and each of those two lines is guarded on its own.
        """
        # **The item, before the content.** A revision id names one item for the
        # life of the project, and resolving idempotency by the id alone left
        # that unenforced: a second item declaring an id the first already held
        # took the no-op path above, and the caller's own `put_item` -- whose
        # in-memory revision is honest, so INV-2 in `KnowledgeItem.with_revision`
        # passes -- then pointed the second item at the first item's row.
        #
        # No reader can catch that state, and none should have to: they
        # dereference `current_revision_id` and are right to. Measured on the
        # shipped CLI, one migration reusing a `revisionId` across a `rejected`
        # item and an `approved` one applied with exit 0, after which
        # `knowledge.get` for the *approved* id answered with the rejected
        # item's id, title, source anchors and full body, and `knowledge.search`
        # excerpted the same body -- past a gate that had correctly refused the
        # rejected item asked for by name. The refusal belongs here because this
        # is the only place the stored row's owner is visible.
        stored_item: str = existing["item_id"]
        if stored_item != revision.item_id.value:
            # Same two opposite cures as the content arm below: a reused id, and
            # a damaged cell. "Give this operation its own revisionId" is the
            # wrong answer to the second, and an author who follows it appends a
            # duplicate into a database that is already broken.
            with _reading():
                ItemId(stored_item)
            raise InvariantViolationError(
                f"Revision {revision.revision_id} already belongs to item {stored_item}, "
                f"so {revision.item_id} cannot claim it as well. A revision id names one "
                f"item for the life of the project; give this operation its own revisionId."
            )

        stored: str = existing["content_sha256"]
        if stored != revision.content_sha256.value:
            # Two states produce this mismatch and their cures are opposite: an
            # author rewriting a revision, and a damaged cell. Only the first is
            # INV-1, and telling the second to "write a new revision instead"
            # appends a duplicate into a database that is already broken --
            # reached by re-applying an *unchanged* migration, which FR-K8
            # requires to be a no-op.
            with _reading():
                ContentHash(stored)
            raise InvariantViolationError(
                f"Revision {revision.revision_id} already exists with different content. "
                f"Revisions are immutable; write a new revision instead."
            )

    def _insert_anchor(
        self, project_id: ProjectId, revision_id: RevisionId, anchor: SourceAnchor
    ) -> None:
        self._conn.execute(
            "INSERT INTO source_anchors (revision_id, project_id, provider, source_uri, "
            "repository, commit_sha, blob_sha, file_path, line_start, line_end, external_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                revision_id.value,
                project_id.value,
                anchor.provider,
                anchor.source_uri,
                anchor.repository,
                anchor.commit_sha,
                anchor.blob_sha,
                anchor.file_path,
                anchor.line_start,
                anchor.line_end,
                anchor.external_id,
            ),
        )

    def put_item(self, item: KnowledgeItem) -> None:
        self._refuse_pointer_to_another_items_revision(item)
        self._conn.execute(
            "INSERT INTO knowledge_items (item_id, project_id, namespace, kind, status, "
            "current_revision_id, owner, trust_level, sensitivity, tenant_id, acl_group, "
            "valid_from, valid_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project_id, item_id) DO UPDATE SET "
            "  namespace = excluded.namespace, kind = excluded.kind, status = excluded.status, "
            "  current_revision_id = excluded.current_revision_id, owner = excluded.owner, "
            "  trust_level = excluded.trust_level, sensitivity = excluded.sensitivity, "
            "  tenant_id = excluded.tenant_id, acl_group = excluded.acl_group, "
            "  valid_from = excluded.valid_from, valid_to = excluded.valid_to",
            (
                item.item_id.value,
                item.project_id.value,
                item.namespace,
                item.kind.value,
                item.status.value,
                None if item.current_revision_id is None else item.current_revision_id.value,
                item.owner,
                item.trust_level.value,
                item.sensitivity.value,
                item.tenant_id.value,
                item.acl_group.value,
                item.validity.valid_from.isoformat(),
                None if item.validity.valid_to is None else item.validity.valid_to.isoformat(),
            ),
        )

    def _refuse_pointer_to_another_items_revision(self, item: KnowledgeItem) -> None:
        """Refuse a ``current_revision_id`` that names another item's revision.

        The store half of INV-2, symmetric to
        :meth:`_refuse_unless_it_is_the_same_revision` on the revision write.
        :meth:`KnowledgeItem.with_revision` already refuses a cross-item pointer,
        but that is an in-memory guarantee the ``ON CONFLICT`` upsert above
        trusts the caller to have used: every call site does today, and none has
        to for the leak to reopen. The append guard closes the row a bad pointer
        would dereference; this closes the pointer itself, so neither half stands
        on the other being reached first -- a pointer that adopts another item's
        revision is the path by which an approved item comes to serve a withheld
        item's title, anchors and body.

        Absence is not ours to answer: the ``current_revision_id`` foreign key
        already refuses a pointer to a revision that does not exist, so this
        guard decides only the cross-item case.
        """
        if item.current_revision_id is None:
            return
        # Project-scoped like `get_revision`, not because a global PK needs it
        # today but because an unscoped lookup would read another project's
        # `item_id` the moment a config puts two projects in one database.
        existing = self._conn.execute(
            "SELECT item_id FROM knowledge_revisions WHERE revision_id = ? AND project_id = ?",
            (item.current_revision_id.value, item.project_id.value),
        ).fetchone()
        if existing is None:
            return
        stored_item: str = existing["item_id"]
        if stored_item != item.item_id.value:
            # The same two opposite cures as the append guard: a pointer at
            # another item's revision, and a damaged cell whose garbage only
            # looks like a different id. "Point at a revision of this item" is
            # the wrong answer to the second, so validate the cell before naming
            # that remedy -- a bad cell is an unreadable database, not an author
            # error.
            with _reading():
                ItemId(stored_item)
            raise InvariantViolationError(
                f"Revision {item.current_revision_id} belongs to item {stored_item}, so "
                f"item {item.item_id} cannot point its current revision at it. A revision "
                f"id names one item for the life of the project; point at a revision of "
                f"this item."
            )

    def add_relation(self, relation: KnowledgeRelation) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO knowledge_relations (project_id, source_item_id, "
            "relation_type, target_item_id, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                relation.project_id.value,
                relation.source_item_id.value,
                relation.relation_type.value,
                relation.target_item_id.value,
                relation.note,
                relation.created_at.isoformat(),
            ),
        )

    def remove_relation(self, relation: KnowledgeRelation) -> None:
        self._conn.execute(
            "DELETE FROM knowledge_relations WHERE project_id = ? AND source_item_id = ? "
            "AND relation_type = ? AND target_item_id = ?",
            (
                relation.project_id.value,
                relation.source_item_id.value,
                relation.relation_type.value,
                relation.target_item_id.value,
            ),
        )

    def declare_history(self, declaration: HistoryDeclaration) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO history_declarations "
            "(project_id, item_id, revision_id, migration_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                declaration.project_id.value,
                declaration.item_id.value,
                declaration.revision_id.value,
                declaration.migration_id.value,
                declaration.created_at.isoformat(),
            ),
        )

    def end_history_declaration(self, project_id: ProjectId, item_id: ItemId) -> None:
        self._conn.execute(
            "DELETE FROM history_declarations WHERE project_id = ? AND item_id = ?",
            (project_id.value, item_id.value),
        )

    def list_project_relations(self, project_id: ProjectId) -> tuple[KnowledgeRelation, ...]:
        """Every relation row of the project, as stored, inside the write transaction."""
        with _reading():
            rows = self._conn.execute(
                "SELECT * FROM knowledge_relations WHERE project_id = ? "
                "ORDER BY source_item_id, relation_type, target_item_id",
                (project_id.value,),
            ).fetchall()
            return tuple(_relation_from_row(row) for row in rows)

    def list_project_aliases(self, project_id: ProjectId) -> tuple[KnowledgeAlias, ...]:
        with _reading():
            rows = self._conn.execute(
                "SELECT * FROM knowledge_aliases WHERE project_id = ? ORDER BY alias",
                (project_id.value,),
            ).fetchall()
            return tuple(_alias_from_row(row) for row in rows)

    def add_alias(self, alias: KnowledgeAlias) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO knowledge_aliases (alias, item_id, project_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                alias.alias.value,
                alias.item_id.value,
                alias.project_id.value,
                alias.created_at.isoformat(),
            ),
        )

    def remove_alias(self, project_id: ProjectId, alias: ItemId) -> None:
        self._conn.execute(
            "DELETE FROM knowledge_aliases WHERE project_id = ? AND alias = ?",
            (project_id.value, alias.value),
        )

    def add_evidence(self, evidence: KnowledgeEvidence) -> None:
        anchor = evidence.anchor
        self._conn.execute(
            "INSERT OR REPLACE INTO knowledge_evidence (project_id, item_id, provider, "
            "source_uri, repository, commit_sha, file_path, line_start, line_end, external_id, "
            "description, confidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                evidence.project_id.value,
                evidence.item_id.value,
                anchor.provider,
                anchor.source_uri,
                anchor.repository,
                anchor.commit_sha,
                anchor.file_path,
                anchor.line_start,
                anchor.line_end,
                anchor.external_id,
                evidence.description,
                evidence.confidence,
                evidence.created_at.isoformat(),
            ),
        )

    def remove_evidence(self, project_id: ProjectId, item_id: ItemId, source_uri: str) -> None:
        self._conn.execute(
            "DELETE FROM knowledge_evidence WHERE project_id = ? AND item_id = ? "
            "AND source_uri = ?",
            (project_id.value, item_id.value, source_uri),
        )

    # -- Traceability -----------------------------------------------------

    def add_traceability_edge(self, edge: TraceabilityEdge) -> None:
        self._conn.execute(_EDGE_INSERT, _edge_parameters(edge))

    def replace_traceability_edges(self, edges: Iterable[TraceabilityEdge]) -> int:
        """Replace the whole edge table with ``edges``, consumed as it is read; the rows inserted.

        One ``executemany`` over the iterable: at ADR-0040's budget the set is 3,200,000 rows,
        so it is never built as a list here.
        """
        self._conn.execute("DELETE FROM traceability_edges")
        return self._conn.executemany(_EDGE_INSERT, map(_edge_parameters, edges)).rowcount

    def record_walk(
        self,
        walk_commit: str | None,
        shallow_digest: str | None,
        depth_bounded: bool | None,
        budget_bounded: bool | None,
        capped_digest: str | None,
    ) -> None:
        """The edge walk's commit and boundary; ``schema_metadata``'s CHECKs are the contract.

        Without a walk commit, every other argument is null.
        """
        self._conn.execute(
            "UPDATE schema_metadata SET walk_commit = ?, walk_shallow_digest = ?, "
            "walk_depth_bounded = ?, walk_budget_bounded = ?, walk_capped_digest = ? WHERE id = 1",
            (walk_commit, shallow_digest, depth_bounded, budget_bounded, capped_digest),
        )

    def walk_record(self) -> WalkRecord | None:
        """The stored walk record, in this transaction, or ``None`` without a row."""
        return self.read_walk_record(self._conn)

    @staticmethod
    def read_walk_record(connection: sqlite3.Connection) -> WalkRecord | None:
        """The one walk-record read, which :meth:`SqliteCanonicalStore.walk_record` shares (#1101).

        Here rather than at module level so the writer-read partition in
        ``test_canonical_store_corruption.py`` sees the ``SELECT`` literal.
        """
        with _reading():
            row = connection.execute(
                "SELECT walk_commit, walk_shallow_digest, walk_depth_bounded, "
                "walk_budget_bounded, walk_capped_digest FROM schema_metadata WHERE id = 1"
            ).fetchone()
            return None if row is None else _walk_record_from_row(row)

    def count_edges_naming_no_item(self, project_id: ProjectId) -> Mapping[str, int]:
        """Per source commit, the edges whose knowledge endpoint names no item (ADR-0040 3(b)).

        Counted against this transaction's own rows; a commit with none is absent.
        """
        with _reading():
            rows = self._conn.execute(
                "SELECT edge.source_commit AS sha, COUNT(*) AS absent "
                "FROM traceability_edges AS edge "
                "WHERE edge.project_id = ? AND edge.target_type = ? AND NOT EXISTS ("
                "  SELECT 1 FROM knowledge_items AS item "
                "  WHERE item.project_id = edge.project_id AND item.item_id = edge.target_id"
                ") GROUP BY edge.source_commit",
                (project_id.value, TraceNodeType.KNOWLEDGE.value),
            ).fetchall()
            return {row["sha"]: int(row["absent"]) for row in rows}

    # -- Specifications ---------------------------------------------------

    def register_specification(self, specification: Specification) -> None:
        self._conn.execute(
            "INSERT INTO specifications (spec_id, project_id, revision_id, title, status, "
            "content_format, source_uri, structured, valid_from, valid_to) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project_id, spec_id) DO UPDATE SET "
            "  revision_id = excluded.revision_id, title = excluded.title, "
            "  status = excluded.status, content_format = excluded.content_format, "
            "  source_uri = excluded.source_uri, structured = excluded.structured, "
            "  valid_from = excluded.valid_from, valid_to = excluded.valid_to",
            (
                specification.spec_id.value,
                specification.project_id.value,
                specification.revision_id.value,
                specification.title,
                specification.status.value,
                str(specification.content_format),
                specification.source_uri,
                json.dumps(specification.structured),
                specification.validity.valid_from.isoformat(),
                None
                if specification.validity.valid_to is None
                else specification.validity.valid_to.isoformat(),
            ),
        )

    def supersede_specification(
        self, project_id: ProjectId, spec_id: SpecId, superseded_by: SpecId
    ) -> None:
        self._conn.execute(
            "UPDATE specifications SET status = ?, superseded_by = ? "
            "WHERE project_id = ? AND spec_id = ?",
            (
                SpecificationStatus.SUPERSEDED.value,
                superseded_by.value,
                project_id.value,
                spec_id.value,
            ),
        )

    # -- Migration history ------------------------------------------------

    def record_migration(
        self,
        project_id: ProjectId,
        migration_id: MigrationId,
        checksum: str,
        applied_at: datetime,
    ) -> None:
        # `int()` over a stored aggregate is an interpretation of this file, so
        # it is guarded like any other -- a TEXT `sequence` cell puts itself into
        # the `ValueError` it raises. The INSERT below is *not* guarded: it
        # interprets the caller's arguments, and a constraint violation reported
        # as a damaged database would name the wrong cause.
        with _reading():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS s "
                "FROM migration_history WHERE project_id = ?",
                (project_id.value,),
            ).fetchone()
            sequence = int(row["s"]) + 1

        self._conn.execute(
            "INSERT OR REPLACE INTO migration_history "
            "(migration_id, project_id, checksum, applied_at, sequence) VALUES (?, ?, ?, ?, ?)",
            (
                migration_id.value,
                project_id.value,
                checksum,
                applied_at.isoformat(),
                sequence,
            ),
        )

    def applied_migrations(self, project_id: ProjectId) -> tuple[tuple[MigrationId, str], ...]:
        with _reading():
            rows = self._conn.execute(
                "SELECT migration_id, checksum FROM migration_history WHERE project_id = ? "
                "ORDER BY sequence",
                (project_id.value,),
            ).fetchall()
            return tuple(_applied_migration_from_row(row) for row in rows)

    # -- Integrity ---------------------------------------------------------

    def record_expected_surfaceable_count(self, project_id: ProjectId) -> None:
        """Record how many of this project's items are surfaceable, ceiling-blind (#30 PR2).

        Called inside ``migrate apply``'s write transaction, after the apply, so
        the number is counted over the rows this transaction itself wrote and
        no reader outside it can observe an intermediate value. It is the
        expectation the MCP layer's #30 integrity comparison checks a live count against;
        a difference is damage the tools that make it disclose rather than answer around.

        **One statement, and nothing is read back.** The count is computed by the
        ``INSERT ... SELECT`` rather than fetched and re-bound, so this method
        interprets no stored cell -- there is no converter here that a damaged
        page could reach, and therefore no ``_reading`` guard to place. The
        ``COUNT`` runs over ``idx_items_status`` for the same reason the reader's
        does, and the ``ON CONFLICT`` makes a re-apply overwrite rather than
        raise on the primary key.
        """
        statuses = tuple(sorted(s.value for s in SURFACEABLE_STATUSES))
        placeholders = ", ".join("?" for _ in statuses)
        self._conn.execute(
            "INSERT INTO project_integrity (project_id, expected_surfaceable_count) "  # noqa: S608 - placeholders only
            "SELECT ?, COUNT(*) FROM knowledge_items INDEXED BY idx_items_status "
            f"WHERE project_id = ? AND status IN ({placeholders}) "
            "ON CONFLICT(project_id) DO UPDATE SET "
            "expected_surfaceable_count = excluded.expected_surfaceable_count",
            (project_id.value, project_id.value, *statuses),
        )

    def get_item(self, project_id: ProjectId, item_id: ItemId) -> KnowledgeItem | None:
        """Read an item inside the write transaction.

        Needed for ``expectedRevision`` checks, which must observe the state as
        it is *within* this transaction rather than as a reader outside it sees
        it (ADR-0006).

        Guarded despite living on the writer: this is a read, and the key asks
        what a line interprets rather than which transaction it sits in.
        """
        with _reading():
            row = self._conn.execute(
                "SELECT * FROM knowledge_items WHERE project_id = ? AND item_id = ?",
                (project_id.value, item_id.value),
            ).fetchone()
            return None if row is None else _item_from_row(row)

    def list_revision_ids(self, project_id: ProjectId, item_id: ItemId) -> tuple[RevisionId, ...]:
        """Every revision id an item has, read inside the write transaction.

        The engine reads this to say which revisions a withdrawal takes out of a
        still-published index (ADR-0024 decision 5). Ids only, not whole
        revisions: the purge deletes by ``revision_id``, and reconstructing a
        `KnowledgeRevision` here would read the body and its anchors for nothing.

        Guarded like `get_item`: it is a read, and it must see the item as this
        transaction has left it -- a revision this apply just appended is one the
        withdrawal in the same apply must be able to name.
        """
        with _reading():
            rows = self._conn.execute(
                "SELECT revision_id FROM knowledge_revisions "
                "WHERE project_id = ? AND item_id = ? ORDER BY revision_id",
                (project_id.value, item_id.value),
            ).fetchall()
            return tuple(RevisionId(row["revision_id"]) for row in rows)


# -- Row mapping ----------------------------------------------------------
#
# Every function below runs inside a `_reading()` block at `c7d59b4`, and
# nothing enforces that the next call site will. They are named and
# module-level rather than inlined as lambdas so that the guard's coverage is a
# property of *where they are called* -- a set small enough to read through,
# but not the "one place each" this comment used to claim:
# `grep -E '_from_row' store.py | grep -v '^#' | grep -vc '^def '` is 28 over
# twelve mappers, and nine of the twelve are reached from more than one place
# (`grep -v '^#' store.py | grep -oE '_[a-z_]+_from_row' | sort | uniq -c`,
# where a mapper reached once shows 2 -- its own `def` line and that one
# reference). `_item_from_row` is reached from `get_item`, `list_items` and
# `SqliteWriter.get_item`; `_anchor_from_row` from `_anchors_for` and from
# inside `_evidence_from_row`, a mapper calling a mapper.


def _project_from_row(row: sqlite3.Row) -> Project:
    return Project(
        project_id=ProjectId(row["project_id"]),
        root_path=row["root_path"],
        repository_url=row["repository_url"],
        default_branch=row["default_branch"],
        knowledge_directory=PurePosixPath(row["knowledge_directory"]),
        registered_at=_dt(row["registered_at"]),
        last_seen_commit=row["last_seen_commit"],
        tenant_id=TenantId(row["tenant_id"]),
    )


#: The item read behind the serve gate's content check, joined to its current
#: revision's served text.
#:
#: Selects the current revision's `title` and `body` rather than its stored
#: `content_sha256`, because the gate checks *served* content identity: the index
#: serves the title prepended to the body, so a body-only hash would miss a title
#: drift (GHSA-3f65). `_item_with_current_content_from_row` recomputes
#: `served_content_hash(title, body)` from these two columns -- the same function
#: the index build hashes with -- so the two sides compare the same bytes.
#:
#: A `LEFT JOIN` so a NULL or dangling `current_revision_id` still returns the
#: item -- with `current_served_content_sha256` NULL, which the gate reads as
#: "cannot verify" and withholds. The join binds no parameter; each caller appends
#: its own `WHERE`, so the trailing space is load-bearing. Only
#: `get_item`/`get_item_exact` use it, because only they return the served-content
#: hash; `CanonicalVisibility._served_item` reads it through `get_item_exact`.
#: `list_items` and the status-filtered read stay on the plain `SELECT *` that
#: their measured timing (see `list_items_by_status`) and the index builder were
#: written against.
_ITEM_WITH_CURRENT_CONTENT_SQL: Final = (
    "SELECT knowledge_items.*, "
    "current_revision.title AS current_title, current_revision.body AS current_body "
    "FROM knowledge_items "
    "LEFT JOIN knowledge_revisions AS current_revision "
    "  ON current_revision.project_id = knowledge_items.project_id "
    "  AND current_revision.revision_id = knowledge_items.current_revision_id "
)


#: The metadata-only read behind `get_item_metadata`/`get_item_exact_metadata`:
#: `knowledge_items`' own columns, with **no join to `knowledge_revisions`** and
#: so no `body` column on the row (0.2.3). The gates that read-then-withhold --
#: `knowledge.get`, `_relation_is_visible`, `CanonicalVisibility._may_surface` --
#: decide on `status` and `sensitivity`, which live here; reading the current
#: revision's body before that decision made a withheld item's refusal scale with
#: its body size, a size-and-existence oracle a caller could measure. `_item_from_row`
#: maps it -- the same mapper `list_items` uses -- leaving
#: `current_served_content_sha256` `None` (there is no body to hash), which the
#: serve gate reads as unverifiable. Unlike `_ITEM_WITH_CURRENT_CONTENT_SQL`, the
#: whole predicate is in the constant: there is no join to disambiguate a column
#: against, so the unqualified `WHERE` binds `knowledge_items` directly.
#:
#: The projection names its columns rather than `SELECT *` on purpose: these are
#: exactly the `knowledge_items` columns `_item_from_row` reads, so "materialises
#: no body" is true by construction, not by the incidental fact that today's
#: `knowledge_items` holds no body column. Were one ever added to this table, a
#: `SELECT *` here would silently read it -- and the `_BodyReadCounter` pin keys
#: on the method name, not on this SQL, so it would not catch that: the counter
#: tallies this read as bodyless whatever the SQL projects. What does catch it is
#: `test_gate_call_sites.py`'s explicit-column projection pin, which parses this
#: constant and reddens on a `SELECT *` or a `knowledge_revisions` join -- so
#: "materialises no body" is a guarded structural guarantee here (T-26), not an
#: unpinned one. Adding a non-body column that `_item_from_row` needs means
#: extending this list too.
_ITEM_METADATA_SQL: Final = (
    "SELECT item_id, project_id, namespace, kind, status, current_revision_id, "
    "owner, trust_level, sensitivity, tenant_id, acl_group, valid_from, valid_to "
    "FROM knowledge_items WHERE project_id = ? AND item_id = ?"
)


def _item_with_current_content_from_row(row: sqlite3.Row) -> KnowledgeItem:
    """`_item_from_row` plus the current revision's served-content hash from the join.

    The joined reads, `get_item` and `get_item_exact`, carry
    `current_served_content_sha256` so
    :meth:`~theurian.application.visibility.CanonicalVisibility._may_surface` can
    check that indexed text still matches canonical's *current served content*
    (GHSA-3f65) -- title-plus-body, the text an excerpt is cut from. Neither is
    the read the gate decides on: since 0.2.3 that is the bodyless
    `get_item_metadata`, which carries no hash, and
    `CanonicalVisibility._served_item` then reads `get_item_exact`, memoised per
    distinct item, for a row that has cleared status, sensitivity and revision --
    a second canonical read for each such item, rows the response never serves
    included. For one row through `CanonicalVisibility.cleared`,
    `test_may_surface_reads_the_body_of_a_surfaceable_row`
    (`tests/integration/test_pre_gate_body_materialization.py`) holds the pair:
    one metadata read, one body read. Recomputed here from the joined `title` and
    `body` with the same `served_content_hash` the index build uses, so a drift in
    either moves this value and the gate catches it; keying on the stored
    body-only `content_sha256` would miss a title drift.
    `None` when the pointer is unset or names no surviving revision (both join
    columns NULL); the gate withholds on `None`, the safe direction for a check
    that guards a disclosure.
    """
    item = _item_from_row(row)
    title = row["current_title"]
    body = row["current_body"]
    if title is None or body is None:
        return item
    return replace(item, current_served_content_sha256=served_content_hash(str(title), str(body)))


def _item_from_row(row: sqlite3.Row) -> KnowledgeItem:
    current = row["current_revision_id"]
    return KnowledgeItem(
        item_id=ItemId(row["item_id"]),
        project_id=ProjectId(row["project_id"]),
        namespace=row["namespace"],
        kind=KnowledgeKind(row["kind"]),
        status=KnowledgeStatus(row["status"]),
        current_revision_id=None if current is None else RevisionId(current),
        owner=row["owner"],
        trust_level=TrustLevel(row["trust_level"]),
        sensitivity=Sensitivity(row["sensitivity"]),
        validity=ValidityPeriod(_dt(row["valid_from"]), _opt_dt(row["valid_to"])),
        tenant_id=TenantId(row["tenant_id"]),
        acl_group=AclGroup(row["acl_group"]),
    )


def _revision_from_row(row: sqlite3.Row, anchors: tuple[SourceAnchor, ...]) -> KnowledgeRevision:
    structured = row["structured"]
    return KnowledgeRevision(
        revision_id=RevisionId(row["revision_id"]),
        item_id=ItemId(row["item_id"]),
        project_id=ProjectId(row["project_id"]),
        migration_id=MigrationId(row["migration_id"]),
        title=row["title"],
        body=row["body"],
        content_type=MediaType(row["content_type"]),
        # Verified against the body by KnowledgeRevision.__post_init__ (INV-3),
        # so a tampered stored hash is caught on read, not trusted.
        content_sha256=ContentHash(row["content_sha256"]),
        metadata=RevisionMetadata(
            kind=KnowledgeKind(row["kind"]),
            namespace=row["namespace"],
            status=KnowledgeStatus(row["status"]),
            trust_level=TrustLevel(row["trust_level"]),
            sensitivity=Sensitivity(row["sensitivity"]),
            owner=row["owner"],
            tenant_id=TenantId(row["tenant_id"]),
            acl_group=AclGroup(row["acl_group"]),
            scope_paths=tuple(json.loads(row["scope_paths"])),
            labels=tuple(json.loads(row["labels"])),
        ),
        validity=ValidityPeriod(_dt(row["valid_from"]), _opt_dt(row["valid_to"])),
        author=row["author"],
        created_at=_dt(row["created_at"]),
        source_commit=row["source_commit"],
        source_anchors=anchors,
        structured=None if structured is None else json.loads(structured),
    )


def _anchor_from_row(row: sqlite3.Row) -> SourceAnchor:
    keys = row.keys()
    return SourceAnchor(
        provider=row["provider"],
        source_uri=row["source_uri"],
        repository=row["repository"] if "repository" in keys else None,
        commit_sha=row["commit_sha"] if "commit_sha" in keys else None,
        blob_sha=row["blob_sha"] if "blob_sha" in keys else None,
        file_path=row["file_path"] if "file_path" in keys else None,
        line_start=row["line_start"] if "line_start" in keys else None,
        line_end=row["line_end"] if "line_end" in keys else None,
        external_id=row["external_id"] if "external_id" in keys else None,
    )


def _alias_from_row(row: sqlite3.Row) -> KnowledgeAlias:
    return KnowledgeAlias(
        alias=ItemId(row["alias"]),
        item_id=ItemId(row["item_id"]),
        project_id=ProjectId(row["project_id"]),
        created_at=_dt(row["created_at"]),
    )


def _evidence_from_row(row: sqlite3.Row) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        item_id=ItemId(row["item_id"]),
        project_id=ProjectId(row["project_id"]),
        anchor=_anchor_from_row(row),
        description=row["description"],
        confidence=float(row["confidence"]),
        created_at=_dt(row["created_at"]),
    )


def _applied_migration_from_row(row: sqlite3.Row) -> tuple[MigrationId, str]:
    # Constructed rather than returned as the `str` it used to be, and the
    # construction is the whole of it: the only line in this file that read a
    # cell without interpreting it was the only line whose cell escaped.
    # `migration_history.checksum` is compared against a file's hash and then
    # rendered into `MigrationChecksumMismatchError`'s message, so a damaged one
    # travelled to the operator as data -- `theurian migrate status --json`
    # answered `{"error": "Migration 01K1... was applied with checksum ROTATE-ME
    # sk-live-... but the file on disk hashes to 744a5080..."}`.
    #
    # `ContentHash` is what the value already is on the way in: the only writer
    # is `MigrationEngine.apply`, passing `migration.checksum.value`. Refusing
    # anything else on the way out costs a regex over 64 characters and puts
    # this cell inside `_reading` with the rest.
    checksum = ContentHash(row["checksum"])
    return MigrationId(row["migration_id"]), checksum.value


def _relation_from_row(row: sqlite3.Row) -> KnowledgeRelation:
    return KnowledgeRelation(
        project_id=ProjectId(row["project_id"]),
        source_item_id=ItemId(row["source_item_id"]),
        relation_type=RelationType(row["relation_type"]),
        target_item_id=ItemId(row["target_item_id"]),
        created_at=_dt(row["created_at"]),
        note=row["note"],
    )


_EDGE_INSERT: Final = (
    "INSERT INTO traceability_edges (edge_id, project_id, source_type, source_id, "
    "relation_type, target_type, target_id, evidence, confidence, created_at, "
    "source_commit) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _edge_parameters(edge: TraceabilityEdge) -> tuple[str | float, ...]:
    return (
        edge.edge_id.value,
        edge.project_id.value,
        edge.source.node_type.value,
        edge.source.node_id,
        edge.relation_type.value,
        edge.target.node_type.value,
        edge.target.node_id,
        json.dumps([asdict(anchor) for anchor in edge.evidence]),
        edge.confidence,
        edge.created_at.isoformat(),
        edge.source_commit,
    )


def _edge_from_row(row: sqlite3.Row) -> TraceabilityEdge:
    return TraceabilityEdge(
        edge_id=EdgeId(row["edge_id"]),
        project_id=ProjectId(row["project_id"]),
        source=TraceNode(TraceNodeType(row["source_type"]), row["source_id"]),
        relation_type=RelationType(row["relation_type"]),
        target=TraceNode(TraceNodeType(row["target_type"]), row["target_id"]),
        evidence=tuple(SourceAnchor(**anchor) for anchor in json.loads(row["evidence"])),
        confidence=float(row["confidence"]),
        created_at=_dt(row["created_at"]),
        source_commit=row["source_commit"],
    )


def _walk_record_from_row(row: sqlite3.Row) -> WalkRecord:
    depth, budget = row["walk_depth_bounded"], row["walk_budget_bounded"]
    return WalkRecord(
        walk_commit=row["walk_commit"],
        shallow_digest=row["walk_shallow_digest"],
        depth_bounded=None if depth is None else bool(depth),
        budget_bounded=None if budget is None else bool(budget),
        capped_digest=row["walk_capped_digest"],
    )


def _specification_from_row(row: sqlite3.Row) -> Specification:
    return Specification(
        spec_id=SpecId(row["spec_id"]),
        project_id=ProjectId(row["project_id"]),
        revision_id=RevisionId(row["revision_id"]),
        title=row["title"],
        status=SpecificationStatus(row["status"]),
        content_format=MediaType(row["content_format"]),
        source_uri=row["source_uri"],
        validity=ValidityPeriod(_dt(row["valid_from"]), _opt_dt(row["valid_to"])),
        structured=json.loads(row["structured"]),
    )
