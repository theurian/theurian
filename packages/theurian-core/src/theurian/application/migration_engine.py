"""The knowledge migration engine (ADR-0005, ADR-0006, ADR-0018).

Applies an ordered migration set to a canonical store, enforcing the guarantees
that make the store trustworthy:

- an applied migration is frozen (checksum mismatch is fatal, never repaired);
- ``expectedRevision`` conflicts are reported, never merged;
- re-applying an applied migration applies none of its operations again, so the
  engine is safe to run repeatedly; every apply still runs INV-6's guard over
  the relations the project holds (ADR-0040 decision 5);
- all operations in one migration share one transaction.

This module depends on the domain and on a writer protocol. It never imports an
adapter, so the same engine runs against SQLite today and PostgreSQL later.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Protocol

from theurian.application.migration_alias_guards import refuse_alias_item_id_collision
from theurian.application.migration_body_guards import refuse_duplicate_content_files
from theurian.application.migration_relation_guards import refuse_relation_cycles
from theurian.application.permissive_moves import LabelWriters, Overwrite, PermissiveMove
from theurian.domain.enums import (
    HISTORY_STATUSES,
    TERMINAL_STATUSES,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    may_disclose,
    may_surface,
)
from theurian.domain.errors import (
    MigrationChecksumMismatchError,
    MigrationError,
    MigrationHistoryMissingError,
    RevisionConflictError,
    ScopeViolation,
    StatusTransitionError,
    UnenforceableScopeError,
)
from theurian.domain.identifiers import ItemId, MigrationId, ProjectId, RevisionId, SpecId
from theurian.domain.knowledge import (
    KnowledgeAlias,
    KnowledgeEvidence,
    KnowledgeItem,
    KnowledgeRelation,
    KnowledgeRevision,
    RevisionMetadata,
)
from theurian.domain.migration import (
    AddAlias,
    AddEvidence,
    AddRelation,
    ChangeOwner,
    ChangeSensitivity,
    CreateItem,
    DeprecateItem,
    HistoryDeclaration,
    Migration,
    MigrationSet,
    Operation,
    RegisterSpecification,
    RemoveAlias,
    RemoveEvidence,
    RemoveRelation,
    RestoreItem,
    SupersedeSpecification,
    UpsertRevision,
)
from theurian.domain.ports import Clock
from theurian.domain.specification import EdgeCollection, Specification
from theurian.domain.values import AclGroup, ContentHash, TenantId, ValidityPeriod


class MigrationWriter(Protocol):
    """The write surface the engine needs.

    Narrower than the full store: the engine appends and reads back within one
    transaction, and nothing more. A narrow protocol is also what makes an
    in-memory fake practical to write.
    """

    def append_revision(self, revision: KnowledgeRevision) -> None: ...
    def put_item(self, item: KnowledgeItem) -> None: ...
    def get_item(self, project_id: ProjectId, item_id: ItemId) -> KnowledgeItem | None: ...
    def list_revision_ids(
        self, project_id: ProjectId, item_id: ItemId
    ) -> tuple[RevisionId, ...]: ...
    def add_relation(self, relation: KnowledgeRelation) -> None: ...
    def remove_relation(self, relation: KnowledgeRelation) -> None: ...
    def list_project_relations(self, project_id: ProjectId) -> tuple[KnowledgeRelation, ...]: ...
    def list_project_aliases(self, project_id: ProjectId) -> tuple[KnowledgeAlias, ...]: ...
    def add_alias(self, alias: KnowledgeAlias) -> None: ...
    def remove_alias(self, project_id: ProjectId, alias: ItemId) -> None: ...
    def add_evidence(self, evidence: KnowledgeEvidence) -> None: ...
    def remove_evidence(self, project_id: ProjectId, item_id: ItemId, source_uri: str) -> None: ...
    def register_specification(self, specification: Specification) -> None: ...
    def supersede_specification(
        self, project_id: ProjectId, spec_id: SpecId, superseded_by: SpecId
    ) -> None: ...
    def record_migration(
        self,
        project_id: ProjectId,
        migration_id: MigrationId,
        checksum: str,
        applied_at: datetime,
    ) -> None: ...
    def applied_migrations(self, project_id: ProjectId) -> tuple[tuple[MigrationId, str], ...]: ...
    def declare_history(self, declaration: HistoryDeclaration) -> None: ...
    def end_history_declaration(self, project_id: ProjectId, item_id: ItemId) -> None: ...


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    """What applying a set would do, without doing it."""

    pending: tuple[Migration, ...]
    already_applied: tuple[MigrationId, ...]
    total: int

    @property
    def is_empty(self) -> bool:
        return not self.pending


@dataclass(frozen=True, slots=True)
class WithdrawalCandidate:
    """An item a withdrawal touched, and its final canonical state.

    Enough for the purge to decide -- at the *published index's own build flavor*,
    which only the index pointer records -- which of the item's revisions that
    index must stop holding (ADR-0024 decision 5). The engine cannot make that
    decision on its own, and the flavor has **two** axes: whether a ``draft`` is
    withheld depends on ``--include-unapproved``, and whether a ``confidential``
    item is withheld depends on the ceiling that build ran under (#119, ADR-0025
    part 2). The engine reads neither -- it never opens the index -- so it gathers
    the final state here and `revisions_to_purge` reduces it against the flavor
    the pointer carries.

    :attr:`sensitivity` is the item's **final** class, read off canonical state
    with everything else, which is what makes a reclassification-then-undo within
    one apply cancel exactly the way a deprecate-then-restore already does.
    """

    status: KnowledgeStatus
    sensitivity: Sensitivity
    current_revision_id: str | None
    revision_ids: tuple[str, ...]


@dataclass(slots=True)
class ApplyReport:
    """The outcome of an apply run."""

    applied: list[MigrationId] = field(default_factory=list)
    skipped: list[MigrationId] = field(default_factory=list)
    operations_applied: int = 0
    #: The items this apply moved into or out of a withdrawn state, each with its
    #: **final** canonical state (status, disclosure class, current and all
    #: revisions) -- gathered after the apply commits, never accumulated per
    #: operation. The purge reduces these to a purge set against the published
    #: index's own flavor (`revisions_to_purge`), because whether a ``draft`` is
    #: withheld, and whether a ``confidential`` item is, are both properties of the
    #: *index* and not of the store. Reading final state is what makes a restore
    #: cancel a deprecation, a reject-in-place withdraw an item whose revision id
    #: never changed, and a full replay idempotent.
    withdrawn_candidates: list[WithdrawalCandidate] = field(default_factory=list)
    #: The labels an upsert this apply ran loosened, on items the upsert's migration left
    #: looser at its end than it found them, and those a migration ended below the level of the
    #: field's largest-id writer before the migration, that id being larger than its own, after
    #: finding it at or above that level, in replay order (GHSA-v2qg-23fc-7fqp, GHSA-wwq9).
    #: Reported, never refused. A write moving an item out of ``rejected`` raises
    #: ``StatusTransitionError`` before it is recorded here (ADR-0041).
    permissive_moves: list[PermissiveMove] = field(default_factory=list)
    #: In replay order, for ``accept``.
    overwrites: list[Overwrite] = field(default_factory=list)
    #: Set by ``cli/migration_pipeline.py``'s collector; the engine leaves it ``None``.
    traceability: EdgeCollection | None = None
    #: The stored walk commit an apply kept instead of collecting, ``traceability`` then
    #: ``None`` (#1101). Set beside it, by the same module.
    kept_walk: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def verify_no_applied_migration_changed(
    recorded: Mapping[MigrationId, str], migration_set: MigrationSet
) -> None:
    """Assert every already-applied migration still hashes to what was recorded.

    Raises:
        MigrationChecksumMismatchError: On the first mismatch.

    This must be checked against **any** history that recorded a migration, not
    only the history of the state currently being built.

    The reason is an interaction between two decisions. Editing a migration
    changes the state hash (ADR-0016), which routes the next command to a fresh,
    empty database -- where nothing has been applied and nothing looks wrong. The
    evidence that an applied migration was edited lives only in the *previously
    active* database. Checking just the current one would make the guarantee in
    ADR-0005 silently unenforceable exactly when it matters.
    """
    for migration in migration_set:
        recorded_checksum = recorded.get(migration.migration_id)
        if recorded_checksum is not None and recorded_checksum != migration.checksum.value:
            raise MigrationChecksumMismatchError(
                migration.migration_id, recorded_checksum, migration.checksum.value
            )


def verify_no_applied_migration_removed(
    applied: Sequence[tuple[MigrationId, str]], migration_set: MigrationSet
) -> None:
    """Assert every recorded applied migration still has a file in the set.

    The reverse direction of :func:`verify_no_applied_migration_changed`, and the
    tampering that one misses (issue #116). The checksum check iterates the files
    that *exist* and binds each to its recorded hash, so a deleted applied
    migration -- present in the recorded history, absent from the files -- is
    never reached and passes silently. This iterates the recorded history
    instead, closing the asymmetry: FR-K5's tamper-evidence must cover removal,
    the strongest tampering, not only in-place edits.

    Like the forward check, this must run against the **previously active**
    history, not the state currently being built. Deleting a migration changes
    the state hash (ADR-0016) and routes the next command to a fresh database
    where nothing was ever applied and nothing looks missing; the evidence lives
    only in the previous database, reached through the active-state pointer
    (``cli/commands.py::_verify_history``).

    Takes ``applied`` as an **ordered** ``Sequence`` -- the raw
    ``applied_migrations`` result, which reads ``ORDER BY sequence`` -- rather
    than a ``Mapping``, so the earliest-applied migration whose file is gone is
    named first *by construction*. The forward check gets its determinism from
    iterating the ordered ``MigrationSet`` and reading ``recorded`` only for
    lookup; a ``Mapping`` here would have rested the named culprit on the
    caller's dict-iteration order, which the type does not promise. Naming the
    earliest gone is the one a reader restores to make the rest resolvable.

    Raises:
        MigrationHistoryMissingError: On the first recorded migration whose file
            is absent from ``migration_set``.
    """
    present = {migration.migration_id for migration in migration_set}
    for migration_id, _checksum in applied:
        if migration_id not in present:
            raise MigrationHistoryMissingError(migration_id)


#: The only tenant and ACL group a document may name until a real
#: `AuthorizationProvider` exists (issue #63). Read off `TenantId`/`AclGroup`'s
#: own defaults rather than duplicated as literals, so the enforced value and
#: the domain type's documented default cannot drift apart.
_ENFORCED_TENANT_ID: Final = TenantId().value
_ENFORCED_ACL_GROUP: Final = AclGroup().value


def refuse_unenforceable_scope(migration_set: MigrationSet) -> None:
    """Refuse a revision naming a tenant or ACL group nothing routes on.

    An `AuthorizationProvider` implementation exists since #119 --
    `application/authorization.StaticAuthorizationProvider` -- and it answers a
    *deployment* serving profile: one tenant, one ACL group, and a sensitivity
    ceiling. Nothing routes on either of these two fields, so a revision naming a
    tenant other than `local` or an ACL group other than `default` would read as a
    security boundary while nothing checks it. Refused at write time (issue #63)
    rather than accepted silently -- and that refusal is what discharges the two
    axes rather than a predicate (ADR-0025), which is why
    `test_authorization_provider.py` binds the provider's grant to
    :data:`_ENFORCED_TENANT_ID` and :data:`_ENFORCED_ACL_GROUP` rather than to a
    literal: the argument holds only while the provider grants exactly what this
    refuses to depart from.

    Called on the *whole* `migration_set`, not merely what is still pending --
    :meth:`MigrationEngine.apply` calls this after planning (a checksum tamper
    against the current database is reported first; see `apply`'s own
    docstring), and `migrate validate` calls it directly on the same
    `LoadedMigrations.migration_set` with no store and no engine involved.
    Checking the same input the same way is what keeps `migrate validate` and
    `migrate apply` in agreement for this one statically decidable rule (issue
    #36's class: a property visible to one and not the other).

    `migrate status`, the third and non-gating consumer of a migration set,
    does not call this -- see `unenforceable_scope_violations`, which reports
    every violation instead of stopping at the first, and never raises.

    Raises:
        UnenforceableScopeError: On the first revision naming an unenforced
            tenant or ACL group, in migration and operation order.
    """
    for migration in migration_set:
        for operation in migration.operations:
            if isinstance(operation, UpsertRevision):
                _refuse_operation_scope(migration.migration_id, operation)


def run_static_migration_guards(migration_set: MigrationSet) -> None:
    """Every whole-set rule decidable from the files alone, in one place, in order.

    Four call sites ran these three guards, each with its own hand-written list:
    :meth:`MigrationEngine.apply`, ``rehearse_migration_set``, ``migrate
    validate``/``apply`` in ``cli/commands.py``, and ``_check_migrations`` in
    ``cli/setup_commands.py`` -- the checker `doctor` consults. Nothing pinned
    the lists to each other, so a fourth guard would reach some of them and be
    discovered missing from the rest only when the answers diverged: issue #36's
    class, and the shape #91 already found once between `doctor` and `migrate
    validate`.

    The order is load-bearing and not alphabetical. The scope refusal names one
    migration as wrong, while the other two are statements about the *set*, and
    reporting the narrower fault first is what keeps a reader from being sent to
    a second migration that is not the one to edit (see
    :meth:`MigrationEngine.apply`'s ``Raises``).

    "Static" means decidable from the migration files alone: nothing here opens
    a state database, so FR-K5's history verification is not among these and is
    reached by ``migrate validate`` through ``_require_project`` instead.

    Raises:
        UnenforceableScopeError: A revision names a tenant or ACL group nothing
            can yet enforce (issue #63).
        DuplicateContentFileError: Two operations reference one body file
            (issue #210).
        AliasItemCollisionError: An ``addAlias`` key equals the id of an item
            whose final status is not ``deprecated`` (SEC-13, T-21).
    """
    refuse_unenforceable_scope(migration_set)
    refuse_duplicate_content_files(migration_set)
    refuse_alias_item_id_collision(migration_set)


def unenforceable_scope_violations(migration_set: MigrationSet) -> tuple[MigrationId, ...]:
    """Every migration id `refuse_unenforceable_scope` would refuse, without raising.

    `migrate status` reports observation, not a gate (issue #63's MEDIUM-3): a
    migration set containing an unenforceable tenant or ACL group is still a
    reachable set worth reporting on (`stateBuilt`, `pending`, `applied` all
    keep their meaning), so `status` must not raise the way `validate`/`apply`
    do. It still needs to say *which* migrations carry the problem -- the
    property this module exists to surface must not become invisible on the
    one consumer that keeps going.

    Returns ids in migration order, once each, even when a single migration
    carries more than one violating revision.
    """
    refused: list[MigrationId] = []
    for migration in migration_set:
        if any(
            _scope_violations(operation)
            for operation in migration.operations
            if isinstance(operation, UpsertRevision)
        ):
            refused.append(migration.migration_id)
    return tuple(refused)


def _refuse_operation_scope(migration_id: MigrationId, operation: UpsertRevision) -> None:
    violations = _scope_violations(operation)
    if violations:
        raise UnenforceableScopeError(migration_id, operation.revision_id, violations)


def _scope_violations(operation: UpsertRevision) -> tuple[ScopeViolation, ...]:
    """Every unenforced scope field on one ``upsertRevision``, without raising.

    Both fields are collected rather than stopping at the first: a revision
    naming a foreign tenant *and* a foreign ACL group is one problem a reader
    fixes once, not two errors discovered one `migrate validate` at a time.
    """
    metadata = operation.metadata
    violations: list[ScopeViolation] = []
    if metadata.tenant_id != _ENFORCED_TENANT_ID:
        violations.append(ScopeViolation("tenantId", metadata.tenant_id, _ENFORCED_TENANT_ID))
    if metadata.acl_group != _ENFORCED_ACL_GROUP:
        violations.append(ScopeViolation("aclGroup", metadata.acl_group, _ENFORCED_ACL_GROUP))
    return tuple(violations)


class MigrationEngine:
    """Applies migrations to a canonical store.

    ``content_by_hash`` is supplied by the loader, which has already read and
    hashed every body file. The engine therefore performs no file I/O inside a
    transaction (NFR-8): holding a write transaction across disk reads blocks
    every other writer for the duration.
    """

    def __init__(self, clock: Clock, content_by_hash: dict[str, str]) -> None:
        self._clock = clock
        self._content = content_by_hash

    # -- Planning ---------------------------------------------------------

    def plan(
        self, writer: MigrationWriter, project_id: ProjectId, migration_set: MigrationSet
    ) -> MigrationPlan:
        """Decide what to apply, and verify nothing already applied has changed.

        Raises:
            MigrationChecksumMismatchError: If an applied migration's file no
                longer matches its recorded checksum. Fatal: the recorded
                history and the file on disk make different claims about what
                was applied, and only a human can say which is right.
        """
        recorded = dict(writer.applied_migrations(project_id))
        verify_no_applied_migration_changed(recorded, migration_set)

        pending: list[Migration] = []
        already: list[MigrationId] = []

        for migration in migration_set:
            if migration.migration_id in recorded:
                already.append(migration.migration_id)
            else:
                pending.append(migration)

        return MigrationPlan(
            pending=tuple(pending),
            already_applied=tuple(already),
            total=len(migration_set),
        )

    # -- Application ------------------------------------------------------

    def apply(
        self, writer: MigrationWriter, project_id: ProjectId, migration_set: MigrationSet
    ) -> ApplyReport:
        """Apply every pending migration in order.

        The caller supplies ``writer`` from an open write transaction. Applying
        the same set twice produces an empty report rather than an error
        (FR-K8): idempotence is a property of the engine, not something each
        migration author has to implement.

        Raises:
            MigrationChecksumMismatchError: Checked first, via `plan`. A
                tampered checksum against the current database takes priority
                over the scope refusal below, matching `_verify_history`'s
                precedence at the CLI layer against the *previously* active
                database (issue #63's HIGH-3) -- a reader who sees this error
                should never have to wonder whether a hidden scope problem is
                the real reason an edit went unreported.
            UnenforceableScopeError: If any revision -- already applied or
                still pending -- names a tenant or ACL group nothing can yet
                enforce (issue #63). Checked over the whole set, after
                planning but before any write, so it never depends on what
                has already been written.
            DuplicateContentFileError: If two operations reference one body
                file (issue #210). Checked over the same whole set: the scope
                refusal above names a specific migration as wrong, while this
                one is a statement about the set, and reporting the narrower
                fault first is what keeps a reader from being sent to a second
                migration that is not the one to edit.
            AliasItemCollisionError: If an ``addAlias`` key equals the id of an
                item whose final status is not ``deprecated`` (SEC-13, T-21).
                Checked last and whole-set: a store that resolves the alias
                before a status lookup would let the retired item surface under
                the approved item the alias points at. The CLI refuses this
                before ``create_database`` too, so a refused apply leaves no
                state database behind.
            RelationCycleError: If the relations the apply leaves -- pending or
                not -- form a cycle INV-6 forbids (ADR-0040 decision 5). Checked
                after the pending loop, so the caller's transaction rolls back
                every write this apply made.
            StatusTransitionError: If an operation would move an item out of
                ``rejected`` (ADR-0041 decision 1).
        """
        plan = self.plan(writer, project_id, migration_set)
        run_static_migration_guards(migration_set)
        report = ApplyReport(skipped=list(plan.already_applied))

        # The items whose surfaceability or current revision an operation could
        # have moved. Their *final* state is gathered below and reduced to a purge
        # set by the flavor-aware `revisions_to_purge`, never accumulated per
        # operation.
        affected: set[ItemId] = set()
        labels = LabelWriters()
        for migration in plan.pending:
            for operation in migration.operations:
                self._apply_operation(writer, project_id, migration, operation, labels)
                report.operations_applied += 1
                item_id = _withdrawal_affected_item(operation)
                if item_id is not None:
                    affected.add(item_id)
            writer.record_migration(
                project_id,
                migration.migration_id,
                migration.checksum.value,
                self._clock.now(),
            )
            report.applied.append(migration.migration_id)

        rows = writer.list_project_relations(project_id) + writer.list_project_aliases(project_id)
        refuse_relation_cycles(rows)
        report.withdrawn_candidates = _gather_withdrawal_candidates(writer, project_id, affected)
        report.permissive_moves = list(labels.moves)
        report.overwrites = list(labels.overwrites)
        return report

    def _apply_operation(  # noqa: PLR0912 -- a flat dispatch over 14 closed operations
        self,
        writer: MigrationWriter,
        project_id: ProjectId,
        migration: Migration,
        operation: Operation,
        labels: LabelWriters,
    ) -> None:
        match operation:
            case CreateItem():
                created = self._create_item(writer, project_id, operation)
                if created is not None:
                    labels.wrote(migration.migration_id, operation, prior=None, landed=created)
            case UpsertRevision():
                prior, landed = self._upsert_revision(writer, project_id, migration, operation)
                labels.upserted(migration.migration_id, prior, landed)
            case DeprecateItem():
                prior, landed = self._set_status(
                    writer, project_id, migration, operation, KnowledgeStatus.DEPRECATED
                )
                labels.wrote(migration.migration_id, operation, prior=prior, landed=landed)
                if operation.superseded_by is not None:
                    writer.add_relation(
                        KnowledgeRelation(
                            project_id=project_id,
                            source_item_id=operation.superseded_by,
                            relation_type=RelationType.SUPERSEDES,
                            target_item_id=operation.item_id,
                            created_at=self._clock.now(),
                            note=operation.reason,
                        )
                    )
            case RestoreItem():
                prior, landed = self._set_status(
                    writer, project_id, migration, operation, KnowledgeStatus.APPROVED
                )
                labels.wrote(migration.migration_id, operation, prior=prior, landed=landed)
            case AddRelation():
                writer.add_relation(
                    KnowledgeRelation(
                        project_id=project_id,
                        source_item_id=operation.source_item_id,
                        relation_type=operation.relation_type,
                        target_item_id=operation.target_item_id,
                        created_at=self._clock.now(),
                        note=operation.note,
                    )
                )
            case RemoveRelation():
                writer.remove_relation(
                    KnowledgeRelation(
                        project_id=project_id,
                        source_item_id=operation.source_item_id,
                        relation_type=operation.relation_type,
                        target_item_id=operation.target_item_id,
                        created_at=self._clock.now(),
                    )
                )
            case AddAlias():
                writer.add_alias(
                    KnowledgeAlias(
                        alias=operation.alias,
                        item_id=operation.item_id,
                        project_id=project_id,
                        created_at=self._clock.now(),
                    )
                )
            case RemoveAlias():
                writer.remove_alias(project_id, operation.alias)
            case ChangeSensitivity():
                item = self._require_item(writer, project_id, operation.item_id, migration)
                landed = _replace_item(item, sensitivity=operation.sensitivity)
                writer.put_item(landed)
                labels.wrote(migration.migration_id, operation, prior=item, landed=landed)
            case ChangeOwner():
                item = self._require_item(writer, project_id, operation.item_id, migration)
                writer.put_item(_replace_item(item, owner=operation.owner))
            case RegisterSpecification():
                self._register_specification(writer, project_id, operation, migration)
            case SupersedeSpecification():
                writer.supersede_specification(
                    project_id, operation.spec_id, operation.superseded_by
                )
            case AddEvidence():
                writer.add_evidence(
                    KnowledgeEvidence(
                        item_id=operation.item_id,
                        project_id=project_id,
                        anchor=operation.anchor,
                        description=operation.description,
                        confidence=operation.confidence,
                        created_at=self._clock.now(),
                    )
                )
            case RemoveEvidence():
                writer.remove_evidence(project_id, operation.item_id, operation.source_uri)
            case _:  # pragma: no cover - the loader rejects unknown operations
                raise MigrationError(
                    f"{migration.migration_id}: unsupported operation {operation.kind}"
                )

    # -- Operation implementations ----------------------------------------

    def _create_item(
        self, writer: MigrationWriter, project_id: ProjectId, operation: CreateItem
    ) -> KnowledgeItem | None:
        """The item created, or ``None`` when it already existed."""
        existing = writer.get_item(project_id, operation.item_id)
        if existing is not None:
            # Not an error: re-applying a migration must be a no-op (FR-K8), and
            # the create is the first thing a re-run would repeat.
            return None

        now = self._clock.now()
        created = KnowledgeItem(
            item_id=operation.item_id,
            project_id=project_id,
            namespace=operation.namespace,
            kind=operation.kind_,
            status=KnowledgeStatus.DRAFT,
            current_revision_id=None,
            owner=operation.owner,
            trust_level=operation.trust_level,
            sensitivity=operation.sensitivity,
            validity=ValidityPeriod(valid_from=now),
        )
        writer.put_item(created)
        return created

    def _upsert_revision(
        self,
        writer: MigrationWriter,
        project_id: ProjectId,
        migration: Migration,
        operation: UpsertRevision,
    ) -> tuple[KnowledgeItem | None, KnowledgeItem]:
        """Land the revision; return the item as it was before, and as it is now."""
        prior = writer.get_item(project_id, operation.item_id)
        self._check_expected_revision(prior, operation)

        if operation.content_sha256 is None:  # pragma: no cover - loader always sets it
            raise MigrationError(
                f"{migration.migration_id}: {operation.revision_id} has no content hash"
            )
        body = self._content.get(operation.content_sha256.value)
        if body is None:  # pragma: no cover - loader populates every referenced body
            raise MigrationError(
                f"{migration.migration_id}: body for {operation.revision_id} was not loaded"
            )

        metadata = operation.metadata
        now = self._clock.now()
        valid_from = metadata.valid_from or now

        revision = KnowledgeRevision(
            revision_id=operation.revision_id,
            item_id=operation.item_id,
            project_id=project_id,
            migration_id=migration.migration_id,
            title=metadata.title,
            body=body,
            content_type=metadata.content_type,
            content_sha256=ContentHash.of_text(body),
            metadata=RevisionMetadata(
                kind=metadata.kind,
                namespace=metadata.namespace,
                status=metadata.status,
                trust_level=metadata.trust_level,
                sensitivity=metadata.sensitivity,
                owner=metadata.owner,
                tenant_id=TenantId(metadata.tenant_id),
                acl_group=AclGroup(metadata.acl_group),
                scope_paths=metadata.scope_paths,
                labels=metadata.labels,
            ),
            validity=ValidityPeriod(valid_from=valid_from, valid_to=metadata.valid_to),
            author=migration.author,
            created_at=migration.created_at,
            source_anchors=metadata.source_anchors,
        )
        writer.append_revision(revision)

        item = prior
        if item is None:
            item = KnowledgeItem(
                item_id=operation.item_id,
                project_id=project_id,
                namespace=metadata.namespace,
                kind=metadata.kind,
                status=metadata.status,
                current_revision_id=None,
                owner=metadata.owner,
                trust_level=metadata.trust_level,
                sensitivity=metadata.sensitivity,
                validity=ValidityPeriod(valid_from=valid_from),
            )
        landed = item.with_revision(revision)
        if prior is not None:
            _refuse_leaving_terminal(migration, operation, prior, landed)
        writer.put_item(landed)
        _declare_or_end_history(writer, migration, operation, landed)
        return prior, landed

    @staticmethod
    def _check_expected_revision(item: KnowledgeItem | None, operation: UpsertRevision) -> None:
        """Optimistic concurrency (ADR-0006).

        A mismatch is reported with both revisions, never merged: automatically
        reconciling two versions of a design decision produces text nobody
        approved.
        """
        actual = None if item is None else item.current_revision_id

        if operation.expected_revision is None:
            # Absent means "this creates the first revision". Applying it over an
            # existing revision would silently discard whatever is there --
            # unless it is a re-run of the very same revision, which is a no-op.
            if actual is not None and actual != operation.revision_id:
                raise RevisionConflictError(operation.item_id, None, actual)
            return

        if actual != operation.expected_revision:
            raise RevisionConflictError(operation.item_id, operation.expected_revision, actual)

    def _set_status(
        self,
        writer: MigrationWriter,
        project_id: ProjectId,
        migration: Migration,
        operation: DeprecateItem | RestoreItem,
        status: KnowledgeStatus,
    ) -> tuple[KnowledgeItem, KnowledgeItem]:
        """Set ``status``; return the item as it was before, and as it is now."""
        item = writer.get_item(project_id, operation.item_id)
        if item is None:
            raise MigrationError(f"Cannot change the status of unknown item {operation.item_id}")
        expected = operation.expected_revision if isinstance(operation, DeprecateItem) else None
        if expected is not None and expected != item.current_revision_id:
            raise RevisionConflictError(operation.item_id, expected, item.current_revision_id)
        landed = item.with_status(status)
        _refuse_leaving_terminal(migration, operation, item, landed)
        writer.put_item(landed)
        _declare_or_end_history(writer, migration, operation, landed)
        return item, landed

    @staticmethod
    def _require_item(
        writer: MigrationWriter,
        project_id: ProjectId,
        item_id: ItemId,
        migration: Migration,
    ) -> KnowledgeItem:
        item = writer.get_item(project_id, item_id)
        if item is None:
            raise MigrationError(f"{migration.migration_id} references unknown item {item_id}")
        return item

    def _register_specification(
        self,
        writer: MigrationWriter,
        project_id: ProjectId,
        operation: RegisterSpecification,
        migration: Migration,
    ) -> None:
        item = self._require_item(writer, project_id, operation.item_id, migration)
        if item.current_revision_id is None:
            raise MigrationError(
                f"{migration.migration_id}: cannot register {operation.spec_id} against "
                f"{operation.item_id}, which has no revision yet"
            )
        writer.register_specification(
            Specification(
                spec_id=operation.spec_id,
                project_id=project_id,
                revision_id=item.current_revision_id,
                title=operation.spec_id.value,
                status=operation.status,
                content_format=operation.content_format,
                source_uri=operation.source_uri,
                validity=ValidityPeriod(valid_from=self._clock.now()),
            )
        )


def _refuse_leaving_terminal(
    migration: Migration, operation: Operation, prior: KnowledgeItem, landed: KnowledgeItem
) -> None:
    if prior.status in TERMINAL_STATUSES and landed.status is not prior.status:
        raise StatusTransitionError(
            migration.migration_id, prior.item_id, prior.status, landed.status, operation.kind
        )


def _declare_or_end_history(
    writer: MigrationWriter,
    migration: Migration,
    operation: UpsertRevision | DeprecateItem | RestoreItem,
    landed: KnowledgeItem,
) -> None:
    """A status or revision write declares or renews the item's declaration, or ends it.

    ADR-0042 decisions 3.1 and 3.3. Called after the terminal guard, so a write it
    refuses records nothing (ADR-0041).
    """
    revision = landed.current_revision_id
    if (
        isinstance(operation, UpsertRevision | DeprecateItem)
        and operation.history_disclosure is not None
        and landed.status in HISTORY_STATUSES
        and revision is not None
    ):
        writer.declare_history(
            HistoryDeclaration(
                landed.project_id,
                landed.item_id,
                revision,
                migration.migration_id,
                migration.created_at,
            )
        )
    else:
        writer.end_history_declaration(landed.project_id, landed.item_id)


def _replace_item(item: KnowledgeItem, **changes: object) -> KnowledgeItem:
    """Return a copy of ``item`` with governance fields changed.

    Deliberately not a general-purpose setter: only fields a migration operation
    is allowed to move are reachable here.
    """
    allowed = {"sensitivity", "owner", "trust_level", "status"}
    unexpected = set(changes) - allowed
    if unexpected:  # pragma: no cover - guards a future caller, not current ones
        raise MigrationError(f"Cannot change {sorted(unexpected)} on an item")
    return dataclasses.replace(item, **changes)  # type: ignore[arg-type]


def _withdrawal_affected_item(operation: Operation) -> ItemId | None:
    """The item an operation could move into (or out of) a withdrawn state.

    The four operations that touch an item's status, its disclosure class, or its
    current revision: a ``deprecateItem``, a ``restoreItem`` (which can *undo* a
    withdrawal, not a rejection), an ``upsertRevision`` (which can supersede an old revision, or --
    reusing a revision id and only changing status -- reject an item in place),
    and a ``changeSensitivity``. The withdrawn set is then read off the final state
    of exactly these items, so an item some *other* apply withdrew and this one
    does not touch is left to the apply that did, and a replay that re-touches all
    of them recomputes the same answer.

    **``changeSensitivity`` is here since #119, and it used to be deliberately
    absent.** The recorded reasoning for excluding it was that a reclassification
    withholds nothing -- its status and current revision are unchanged -- so the
    purge would gather the item and discard it, and that the built index's stale
    ``sensitivity`` column "is read by no gate", making it an unsigned local row
    nothing reads rather than a disclosure (SEC-7). Both halves of that were true
    and the second is now false: #119 phase 3 makes a build write no row above the
    deployment's ceiling, and phase 4 makes every retriever emit
    ``sensitivity IN (…)``, so a *reclassified* row is the only above-ceiling row
    a served build can hold at all. What withholds it today is the canonical
    re-check on the item's current class -- one gate, at read time, over rows whose
    text is still in four FTS5 tables pricing every visible row against it (T-17a
    on this axis). That is the window ADR-0025 part 2 exists to close, and it
    closes here: a reclassification *is* a withdrawal from a deployment that does
    not serve the class it moved to, so it joins the set the purge reduces.

    Joining the set is not purging. `revisions_to_purge` decides, against the
    ceiling the published build actually ran under, and a reclassification that
    stays within it removes nothing -- which is why the operation can be added
    unconditionally here without making every relabelling copy an index.
    """
    match operation:
        case ChangeSensitivity() | DeprecateItem() | RestoreItem() | UpsertRevision():
            return operation.item_id
        case _:
            return None


def _gather_withdrawal_candidates(
    writer: MigrationWriter, project_id: ProjectId, affected: set[ItemId]
) -> list[WithdrawalCandidate]:
    """The final canonical state of each item a withdrawal touched.

    Read once, inside the transaction, from the store rather than accumulated per
    operation -- which is what makes a restore cancel a deprecation, a
    reclassification cancel an earlier one in the same apply, a reject in place
    register though its revision id never moved, and a replay idempotent. The
    purge, not this, decides which revisions to remove, because that depends on
    the *index's* flavor (`revisions_to_purge`).
    """
    candidates: list[WithdrawalCandidate] = []
    for item_id in affected:
        item = writer.get_item(project_id, item_id)
        if item is None:  # pragma: no cover - the affecting op created or requires it
            continue
        current = item.current_revision_id
        candidates.append(
            WithdrawalCandidate(
                status=item.status,
                sensitivity=item.sensitivity,
                current_revision_id=None if current is None else current.value,
                revision_ids=tuple(
                    revision_id.value
                    for revision_id in writer.list_revision_ids(project_id, item_id)
                ),
            )
        )
    return candidates


def revisions_to_purge(
    candidates: Sequence[WithdrawalCandidate],
    *,
    indexes_unapproved: bool,
    indexed_sensitivities: frozenset[Sensitivity],
) -> list[str]:
    """Revision ids a published index must not hold, **at its own build flavor**.

    The class the withdrawal purge converges on (ADR-0024 decision 5): a published
    index holds no revision that is non-holdable *at that index's own build
    flavor*, nor non-current. The flavor has two axes, both read off the index
    pointer and neither knowable to the engine, and a revision goes if it fails
    **either**.

    ``indexes_unapproved`` is the first, and it is load-bearing, because a uniform
    flavor is wrong in one direction each:

    - a **default** index (``indexes_unapproved=False``) holds only approved
      chunks, so a revision now ``draft`` or ``proposed`` -- an in-place status
      change reaching it from ``approved`` -- is non-surfaceable *there* and must
      go, along with ``deprecated``/``rejected``. Testing with the flag *True*
      leaves that now-draft chunk in the file, moving visible-row BM25 rankings
      (T-17a) in the shipped default;
    - an ``--include-unapproved`` index (``True``) was told to hold drafts and
      proposals, so those are surfaceable *there* and survive; only what is
      withheld under every flag -- deprecated, rejected -- and non-current
      revisions go. Testing with the flag *False* would delete a draft that build
      legitimately holds.

    ``indexed_sensitivities`` is the second (#119, ADR-0025 part 2), and it is the
    axis a ``changeSensitivity`` moves. It is the **expanded set the build wrote
    under**, recorded in the pointer as ``indexedSensitivities``, never a ceiling
    word re-expanded here: re-expanding is a second derivation of the predicate
    that decided what is in the file, and the two can disagree without anything
    noticing (`encode_sensitivities`). Compared the same two directions:

    - an item reclassified *above* the build's ceiling -- ``internal`` to
      ``confidential`` under a build made at ``internal`` -- is a row that build
      would not have written today, and it must go. Nothing else can remove it: the
      canonical re-check withholds it from a *result* while its text stays in
      ``chunks_fts``, ``chunks_trigram``, ``nodes_fts`` and ``nodes_trigram``,
      whose collection statistics price every visible row against it;
    - an item reclassified *within* the ceiling -- ``internal`` to ``public`` --
      is a row that build was allowed to write and still is, so nothing goes and
      no index is copied. This is the common case and the reason
      ``changeSensitivity`` can join the candidate set unconditionally.

    So the same two gates a read path applies -- ``may_surface`` and
    ``may_disclose`` -- are applied here against the *index's* own flavor rather
    than the request's or the deployment's, which is what keeps the purge and the
    gates from disagreeing about what "withheld" means for a given build.

    **Downward reclassification is not symmetric, and cannot be** (ADR-0025's
    recorded residual): a build made at ``internal`` never wrote the row for an
    item that was ``restricted`` at build time, and a purge copies a build and
    deletes from the copy -- it has no source for a row that is not there. Such an
    item stays withheld until the next ``index build``, failing toward fewer
    results, which is the same honest direction an approved-after-the-build draft
    already fails in.

    Sorted only for a deterministic result across a replay. No runtime consumer
    observes the order -- the purge deletes by set membership -- so nothing pins
    the sortedness and nothing depends on it.
    """
    purge: set[str] = set()
    for candidate in candidates:
        holdable = may_surface(
            candidate.status, include_unapproved=indexes_unapproved
        ) and may_disclose(candidate.sensitivity, visible=indexed_sensitivities)
        for revision_id in candidate.revision_ids:
            if not holdable or revision_id != candidate.current_revision_id:
                purge.add(revision_id)
    return sorted(purge)


__all__ = [
    "ApplyReport",
    "MigrationEngine",
    "MigrationPlan",
    "MigrationWriter",
    "WithdrawalCandidate",
    "refuse_unenforceable_scope",
    "revisions_to_purge",
    "run_static_migration_guards",
    "unenforceable_scope_violations",
    "verify_no_applied_migration_changed",
    "verify_no_applied_migration_removed",
]
