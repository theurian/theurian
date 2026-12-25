"""Project and migration CLI commands.

Every command supports ``--json``. The JSON shape is a published contract that
the Claude Code plugin depends on (CP-2), validated by ``tests/contract/``.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shlex
import sqlite3
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Final

import typer

from theurian.application.forest_builder import ForestBuilder
from theurian.application.ingestion_service import (
    IngestionRequest,
    IngestionService,
    manifest_from,
)
from theurian.application.migration_alias_guards import alias_item_collision_violations
from theurian.application.migration_body_guards import duplicate_content_file_violations
from theurian.application.migration_engine import (
    MigrationEngine,
    WithdrawalCandidate,
    run_static_migration_guards,
    unenforceable_scope_violations,
    verify_no_applied_migration_changed,
    verify_no_applied_migration_removed,
)
from theurian.application.project_service import (
    ACTIVE_POINTER_REMEDY,
    BuildProvenance,
    ProjectError,
    ProjectPathEscapeError,
    ProjectPaths,
    RegistryFailureArm,
    ensure_gitignore,
    entry_root,
    initialize_project,
    mark_active_index_purge_failed,
    read_active_index_pointer,
    read_active_state,
    registry_deletion_remedy,
    unregister_commands,
    write_active_state,
)
from theurian.application.withdrawal_purge import (
    PURGE_FAILED_REMEDY,
    PURGE_FAILED_UNTAINTED_REMEDY,
    UNREADABLE_POINTER,
    UNREADABLE_PROVENANCE,
    UNTRUSTED_SOURCE_INDEX,
    WithdrawalPurge,
    make_forest_recompute,
    publish_purge_for_withdrawal,
)
from theurian.cli.context import (
    CommandContext,
    current_commit,
    default_branch,
    find_git_root,
    registry,
    repository_url,
    resolve_context,
)
from theurian.cli.index_status_report import index_staleness
from theurian.cli.migration_pipeline import (
    apply_migration_set,
    permissive_moves_in,
    walk_recorded_in,
)
from theurian.cli.output import escape_terminal_controls
from theurian.cli.permissive_move_report import permissive_move_rows
from theurian.domain.errors import (
    AliasItemCollisionError,
    DuplicateContentFileError,
    MigrationChecksumMismatchError,
    MigrationCycleError,
    MigrationError,
    MigrationHistoryMissingError,
    PathEscapeError,
    RevisionConflictError,
    TheurianError,
    UnenforceableScopeError,
)
from theurian.domain.extras import (
    DAEMON_EXTRA,
    DAEMON_EXTRA_REMEDY,
    provided_by_daemon_extra,
)
from theurian.domain.identifiers import MigrationId, ProjectId
from theurian.domain.migration import MIGRATION_ENGINE_VERSION, MigrationSet
from theurian.domain.ports import DaemonManager, ServiceStatus, SourceParser
from theurian.domain.project import DEFAULT_KNOWLEDGE_DIRECTORY, Project
from theurian.domain.specification import EdgeCollection, FlaggedCommit
from theurian.domain.state import ActiveState
from theurian.domain.values import MediaType
from theurian.infrastructure.embedding import HashingEmbedding
from theurian.infrastructure.filesystem.parsers.registry import ParserRegistry, detect_media_type
from theurian.infrastructure.git.committed_check import CommittedMigrationCheck, HeadComparison
from theurian.infrastructure.git.first_parent_walk import GitWalkRefusedError, walk_first_parent
from theurian.infrastructure.raptor.extractive import ExtractiveSummarizer
from theurian.infrastructure.sqlite.connection import (
    EngineVersionMismatchError,
    SchemaVersionMismatchError,
    StateDatabaseNotAFileError,
    StateDatabaseUnreadableError,
    StateDirectoryUnwritableError,
    WriteLock,
    WriteLockTimeoutError,
    WriteTransactionBusyError,
    create_database,
    write_transaction,
)
from theurian.infrastructure.sqlite.index_store import SqliteIndexStore
from theurian.infrastructure.sqlite.schema import SCHEMA_VERSION
from theurian.infrastructure.sqlite.store import (
    SqliteCanonicalStore,
    SqliteWriter,
    applied_migrations_of_any_engine,
)
from theurian.security.existence import exists, is_dir
from theurian.security.json_loading import load_json
from theurian.security.no_follow import (
    is_a_symbolic_link_refusal,
    symbolic_link_remedy,
    write_text_without_following_a_link,
)
from theurian.security.regular_file import read_text_from_a_regular_file

#: Exit code for a knowledge-state problem the user must resolve: a checksum
#: mismatch, a revision conflict, a dependency cycle. Distinct from 1 so a script
#: can tell "your knowledge needs attention" from "the command broke".
#:
#: **SEC-8's input-cap refusals report 1 rather than this, and the load path is
#: therefore not uniformly graded.** `InputTooLargeError` and
#: `IrregularSourceFileError` (#215) are `SecurityError`s that no branch of
#: :func:`_require_project` names, so they take its generic `except
#: TheurianError` branch at 1, while `PathEscapeError` and every `MigrationError`
#: subtype -- `MigrationContentUnreadableError` among them -- are named there and
#: take this code, on refusals that can come from the same `read_source_file`
#: call. That is the shipped contract: 0.1.0.dev9 grades an oversized
#: `contentFile` as 1, and the branch structure that decides it is unchanged
#: since that cut. It is left alone deliberately -- which code a refusal reports
#: is a published contract, and moving one is a compatibility change with its own
#: note, not a detail of adding a refusal.
EXIT_STATE_ERROR = 4

JsonOption = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")]

project_app = typer.Typer(help="Register and inspect projects.", no_args_is_help=True)
migrate_app = typer.Typer(help="Validate and apply knowledge migrations.", no_args_is_help=True)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")
        return
    _render(payload, indent=0)


def _render(payload: dict[str, Any], *, indent: int) -> None:
    pad = "  " * indent
    for key, value in payload.items():
        safe_key = escape_terminal_controls(key)
        if isinstance(value, dict):
            sys.stdout.write(f"{pad}{safe_key}:\n")
            _render(value, indent=indent + 1)
        elif isinstance(value, list):
            sys.stdout.write(f"{pad}{safe_key}:\n")
            for entry in value:
                sys.stdout.write(f"{pad}  - {escape_terminal_controls(entry)}\n")
        else:
            sys.stdout.write(f"{pad}{safe_key}: {escape_terminal_controls(value)}\n")


def _fail(message: str, *, remedy: str, as_json: bool, code: int) -> None:
    """Report a failure on stderr, keeping stdout a clean machine channel."""
    if as_json:
        sys.stderr.write(json.dumps({"error": message, "remedy": remedy}, indent=2) + "\n")
    else:
        sys.stderr.write(
            f"error: {escape_terminal_controls(message)}\n{escape_terminal_controls(remedy)}\n"
        )
    raise typer.Exit(code)


def _fail_a_path_escape(exc: ProjectPathEscapeError, *, as_json: bool) -> None:
    """One grading and one cure for the containment refusals that were measured.

    Not "for every way a path can leave the tree": what this covers is stated at
    the foot of this docstring, and the routes outside it are named there rather
    than absorbed into the sentence above.

    Until #525 the refusal ``ProjectPaths``' containment chokepoint raises was
    graded by whichever handler happened to catch it. The sweep in
    ``tests/integration/test_contained_path_envelope.py`` measured the spread at
    ``491bded6`` -- thirteen plants by nine commands -- and found exit 0 from
    ``project status`` over a pointer it degraded about, exit 1 from nineteen
    positions, exit 4 from the state-database faces (#483, #518), and six
    positions catching nothing at all and publishing a Rich traceback. A caller
    scripting against these commands had to know *which file* was doctored to
    learn that anything was.

    ``EXIT_STATE_ERROR``, and not by majority: it is the code
    :func:`_require_project` already assigns to ``PathEscapeError`` -- a
    migrations directory symlinked out of the tree, the same doctored-clone
    condition reached through a different guard (#233). Exit 1 is this CLI's "the
    command could not run here"; a working tree carrying a symbolic link
    force-added past ADR-0004's ignore is a knowledge-state problem the user must
    repair, which is what 4 means.

    **The commands that call this are the claim, and they were counted by running
    them.** The sweep covers nine; five more grade the class through their own
    handlers and are outside it, each measured against the real CLI over an
    escaping artefact and each answering ``4`` since this arm reached it. Four
    were measured 2026-09-05: ``init`` (was 1, over ``.theurian/knowledge`` at
    init time), ``findings build`` (was 1, over ``.theurian/runtime``), ``propose
    accept`` (was 1, over ``.theurian/proposals``) and ``propose`` (was **2**,
    and publishing "Correct the option the message names" over the escape's own
    cure). The fifth is ``review ingest``, measured 2026-09-07 over an escaping
    ``.theurian/review``: it is outside the sweep because a run that lands
    anything writes evidence files into the corpus the next plant would be
    measured against. Anything reached by neither route is unmeasured, and this
    docstring does not speak for it.

    **A second guard reaches here since #550**, and it arrives from a different
    place in the run: :meth:`ProjectPaths.of`'s join check, which refuses
    ``.theurian`` *itself* while the command context is still resolving, before
    any helper derives a path. Its callers are the fourteen commands that resolve
    a project. Thirteen of them were measured together -- twelve at 1 and
    ``project status`` at **0** with a payload calling the project registered,
    against 4 from the identical link one level deeper; ``review ingest`` is the
    fourteenth and joined afterwards.
    ``test_escaping_knowledge_dir_grading.py``
    derives that population from the source and drives every graded member of it,
    so the number above is a reading of that file's ``REACHED_BY`` rather than a
    count anybody keeps in step by hand.

    ``exc.remedy`` bare rather than through :func:`_context_remedy`: all four
    ``raise ProjectPathEscapeError`` sites pass a ``remedy`` -- the two in
    ``_contain`` (via ``_contained``'s ``ProjectPaths._escape_remedy``, keyed on
    the refused path) and the two in ``ProjectPaths.of`` (``KNOWLEDGE_DIR_ESCAPE_REMEDY``,
    since #550 routes ``of``'s refusals here too) -- so there is no arrival here
    with an empty one for a default to answer, and ``_context_remedy`` would
    return ``exc.remedy`` anyway. The enumeration is the guard, because
    ``TheurianError.remedy`` defaults to ``""``: a fifth raise site that forgot a
    remedy would publish a blank one. That the ``_contained`` key survives is
    pinned by
    ``test_every_containment_refusal_publishes_the_remedy_for_the_path_it_refused``,
    which went RED under a mutation flattening ``_escape_remedy`` to one text.

    Does not return -- :func:`_fail` raises -- but is typed the way this
    module's other callers of it are, so the call sites keep their explicit
    ``return``.
    """
    _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)


def _symbolic_link_write_refusal(path: Path, *, artifact: str) -> str:
    """What to publish when ``O_NOFOLLOW`` declined a link at a derived write target.

    One spelling for the three commands whose writers were converted for #523 and
    #394 -- ``migrate apply``'s active pointer, ``index build``'s index pointer
    and secret-scan record, and ``ingest``'s manifest. ``artifact`` names which
    of them it was, because the errno cannot: every one of them arrives here as
    ``ELOOP`` from the same flags, and a message that said only "a write was
    refused" would leave the reader to guess which file to look at.

    ``str(exc)`` is deliberately not what gets published. The platform's own text
    for ``ELOOP`` is "Too many levels of symbolic links", which describes a chain
    that never terminates and is false of the single link this actually refuses --
    the misdescription :func:`~theurian.security.no_follow.is_a_symbolic_link_refusal`
    records the errno's real meaning under these flags for.

    **Names the leaf rather than its absolute path, and the reason is narrower
    than the one written here first.** That sentence said "every payload in this
    module keeps operators' absolute paths out", which is false of this module:
    :func:`_fail_a_path_escape` publishes ``str(exc)`` from a refusal whose whole
    message is two absolute paths, and it is not alone: ``git grep -n
    '_fail(str(exc)' packages/theurian-core/src/theurian/cli/commands.py``
    returned **14 lines** on 2026-09-05 -- four of them prose in this file
    (including this sentence), leaving ten call sites in that spelling, of which
    ``_fail_a_path_escape`` is one, so **nine more** than it. An earlier version
    of this paragraph said "ten more", counting the prose out but not itself out
    (round two, code review). What is true is that **two payloads keep them out
    on purpose**
    -- ``_purge_fields``' failure reason and ``_record_the_scan``'s warning, each
    recording why at its own definition -- and this follows those two rather than
    a module-wide rule that does not exist.

    The ``remedy`` beside it
    (:func:`~theurian.security.no_follow.symbolic_link_remedy`) carries the full
    path regardless, because a cure has to be typeable. So the pair is deliberate
    rather than accidental: the ``error`` field is the thing quoted into a bug
    report, and the ``remedy`` is the thing pasted into a shell.
    """
    return (
        f"{artifact} is a symbolic link ({path.name}), not a file Theurian wrote. Writing "
        f"through it would replace whatever it names, so Theurian refused rather than "
        f"touching that file."
    )


#: Cure for a canonical state database this build cannot open or interpret.
#:
#: State is derived and git-ignored (ADR-0004) and is never migrated in place
#: (ADR-0017), so the answer is always to discard the file and replay the
#: Git-tracked migrations. Repeats what ``StateDatabaseUnreadableError`` already
#: says in its own message on purpose: ``remedy`` is a field a caller reads
#: without parsing ``error``, and a contract field that is sometimes empty is one
#: every caller eventually stops checking.
STATE_REBUILD_REMEDY: Final = (
    "Delete `.theurian/state/` and run `theurian migrate apply` to rebuild it from the "
    "Git-tracked migrations. Nothing authored is lost."
)

#: Cure for an OS or driver fault met *at* the state database -- the class
#: ``(OSError, sqlite3.Error)`` names and ``StateDatabaseUnreadableError`` does
#: not (#484).
#:
#: **What reaches it, measured rather than reasoned -- and this paragraph has now
#: been wrong twice, so it names its configurations.** The two clauses that
#: publish this wrap a whole ``write_transaction`` call, so their reach is every
#: statement inside it and not the open alone; an earlier draft said "the file was
#: never opened", which the contention fault falsified by arriving after the open.
#: The draft that replaced it then offered *an unwritable state directory* as a
#: measured member, and that is false in every configuration. Measured
#: 2026-09-03 against the real CLI, one row per configuration of
#: `.theurian/state/`:
#:
#: * **directory 0555, database present** -- the connect succeeds and ``PRAGMA
#:   journal_mode = WAL`` fails trying to create the sidecars. Until #530 that
#:   published ``STATE_REBUILD_REMEDY``, telling the operator to delete state
#:   over a permission bit; ``_prepare`` now raises
#:   ``StateDirectoryUnwritableError``, whose own cure names the directory and
#:   the ``chmod``. Neither this constant nor the rebuild one.
#: * **directory 0555, never applied** -- ``migrate status`` exits 0 (there is no
#:   database to open) and ``migrate apply`` is answered by section A's
#:   ``_LOCKED_WRITE_FAULT_REMEDY``.
#: * **database file 0000** -- ``sqlite3.connect`` itself fails, outside
#:   ``_prepare``'s conversion, and *this* constant is published. This is the
#:   honest second member: a state database **file** the process cannot open.
#: * **a directory at the database path** -- the same, and the arm the suite
#:   drives.
#:
#: So both measured members are open-time failures of ``sqlite3.connect`` that
#: arrive as the driver's own ``SQLITE_CANTOPEN``. The unwritable-*directory*
#: cases land in the three other places above, and #530 settled the first of
#: them; the remaining split between the "never applied" row and this constant's
#: own file-level row is between genuinely different faults, not one graded two
#: ways.
#:
#: **What must never reach it is a transient fault**, and that is now structural
#: rather than a matter of wording here: a write conflict is converted at its
#: source into ``WriteTransactionBusyError``, a ``TheurianError`` caught by the
#: clause *above* each of these, carrying a wait-and-retry cure. Both places a
#: conflict can surface before a caller's own statements are covered -- the
#: pragmas and schema read inside ``_prepare``, and ``BEGIN IMMEDIATE``/``COMMIT``
#: in ``_open_transaction``. This constant instructs deleting derived state, so
#: every fault that keeps it has to be one that leaves the state genuinely
#: unusable.
#:
#: Composed from :data:`STATE_REBUILD_REMEDY` rather than restating it, so the
#: sentence that deletes something has one spelling in this module. The
#: precondition leads and the rebuild trails, the shape
#: ``FindingsStoreError``'s write remedy and ``_LOCK_ACQUIRE_REMEDY`` both take:
#: a cure that opens with "delete your state" for what is really a permissions
#: problem sends the reader past the thing that is actually wrong.
_STATE_DATABASE_FAULT_REMEDY: Final = (
    "Check that `.theurian/state/` is writable, on a supported filesystem (not NFS; "
    f"ADR-0018), and holds a state database rather than something else. {STATE_REBUILD_REMEDY}"
)

#: Cure for `UnenforceableScopeError` when the offending revision has not yet
#: been applied (issue #63). Editing the migration file is unconditionally
#: safe here: nothing has recorded a checksum for it, so nothing can trip
#: FR-K5's tamper check. Named once and shared by `migrate validate` and
#: `migrate apply`'s "unapplied" branch, which is what keeps the fix they
#: point at the same -- the remedy field is a contract callers read without
#: parsing `error`.
UNENFORCEABLE_SCOPE_REMEDY_UNAPPLIED: Final = (
    "Set tenantId to 'local' and aclGroup to 'default' in the revision's metadata, "
    "then retry. A later milestone lifts this refusal once a hosted deployment has "
    "a real AuthorizationProvider to enforce other values against (issue #63)."
)

#: Cure for `UnenforceableScopeError` when the offending revision was already
#: applied -- only reachable on a project built by a version older than this
#: refusal (`0.1.0.dev0`, `0.1.0.dev1`). Editing the field in place would
#: change the migration file's checksum and trip FR-K5's tamper check instead
#: of this one, and that check's own remedy says to restore the file --
#: looping the reader between two remedies with no documented way out (issue
#: #63's HIGH-1). The only procedure verified end to end: edit the field(s),
#: then rebuild state from empty rather than try to reconcile it in place.
UNENFORCEABLE_SCOPE_REMEDY_APPLIED: Final = (
    "This revision was already applied, by an earlier build that did not refuse it. "
    "Edit tenantId to 'local' and aclGroup to 'default' in every migration naming "
    "another value, delete `.theurian/state/`, then run `theurian migrate apply` to "
    "rebuild canonical state from the edited migrations -- state is fully "
    "reconstructible from the Git-tracked migrations (FR-K4). This discards FR-K5's "
    "tamper-evidence for every migration applied before that point, so do this once, "
    "deliberately, not as a routine fix (issue #63)."
)


#: Cure for `DuplicateContentFileError` (issue #210). One string rather than
#: the applied/unapplied pair `UnenforceableScopeError` needs: the fix here is
#: an edit to the *later* migration, and a later migration that has already
#: been applied is only reachable from a build older than this refusal, so the
#: rebuild procedure is named as the second half of one remedy instead of being
#: selected by a store read. Naming it is not optional -- editing an applied
#: migration trips FR-K5's checksum guard, whose own remedy says to restore the
#: file, and a remedy that stopped at "edit it" would loop the reader between
#: the two the way issue #63's HIGH-1 did.
DUPLICATE_CONTENT_FILE_REMEDY: Final = (
    "Give the later revision a body file of its own: copy the body to a new path under "
    "`.theurian/knowledge/` and point that migration's contentFile at it, then retry. "
    "Pin both bodies with contentSha256 while you are there, so a later edit to either is "
    "refused rather than silently adopted. If that migration was already applied, editing "
    "it also trips the applied-migration checksum guard -- delete `.theurian/state/` after "
    "the edit and run `theurian migrate apply`, which rebuilds canonical state from the "
    "corrected migrations (FR-K4)."
)


#: Cure for `AliasItemCollisionError` (SEC-13, T-21). An alias key and an item id
#: must not be the same string, or a lookup for the retired id resolves to the
#: item the alias points at and surfaces content the retired item withholds. The
#: one shape this allows is a rename: deprecate the old item first, then alias it.
#: Names the rebuild path as the second half of one remedy for the same reason
#: `DUPLICATE_CONTENT_FILE_REMEDY` does -- editing an applied migration trips
#: FR-K5's checksum guard, so a remedy that stopped at "edit it" would loop the
#: reader between the two (issue #63's HIGH-1).
ALIAS_ITEM_COLLISION_REMEDY: Final = (
    "Remove the addAlias, or give the item a distinct id -- an alias key and an item id must "
    "not be the same string. If this is a rename, deprecate the old item first "
    "(deprecateItem), the one shape this allows: the retired id then resolves to its "
    "successor without exposing withheld content. If the offending migration was already "
    "applied, editing it also trips the applied-migration checksum guard -- delete "
    "`.theurian/state/` after the edit and run `theurian migrate apply`, which rebuilds "
    "canonical state from the corrected migrations (FR-K4)."
)


#: Fallback cure for a whole-set guard refusal :func:`_refuse_a_set_a_static_guard_rejects`
#: has no dedicated branch for -- a *fourth* guard added to
#: :func:`~theurian.application.migration_engine.run_static_migration_guards` whose
#: error type this function does not name. Generic on purpose: only the guard that
#: raised knows the exact fix, so the new error's own ``.remedy`` is preferred when
#: it carries one, and this is the honest floor when it does not.
_UNNAMED_GUARD_REFUSAL_REMEDY: Final = (
    "Fix the migration set the guard refused, then retry. `theurian migrate validate` "
    "reports what can be checked without touching state."
)


#: Cure for an apply refused because a migration file is not committed at HEAD
#: (ADR-0034, T-15). Names both a runnable cure -- commit the file, then retry --
#: and the `--allow-uncommitted` flag the refusal is escaped by, with the artifact
#: it acts on (the file under `.theurian/migrations/`). The flag is named as a
#: flag on purpose: it is not a configuration key, so the choice to skip the check
#: is visible in the command that ran, in shell history and in a CI log (decision
#: 2). What the check enforces is *committed*, not *reviewed* -- a local commit
#: satisfies it -- so a rewrite of an already-committed file is answered by a new
#: commit, never by editing an applied migration (which trips FR-K5's own guard).
_UNCOMMITTED_MIGRATION_REMEDY: Final = (
    "Commit the migration before applying it -- this project's approval model is the "
    "merge (ADR-0013), so `git add` and `git commit` the file under "
    "`.theurian/migrations/`, then run `theurian migrate apply` again. For development "
    "or recovery, where a migration is written and applied before it is committed, pass "
    "`theurian migrate apply --allow-uncommitted` to apply it anyway; that is a flag and "
    "not a configuration key so the choice stays visible in the command that ran."
)


#: Every canonical-state database this project has ever built. Excludes
#: `theurian-index-*.sqlite`, which lives in the same directory
#: (`ProjectPaths.state`) but is a different schema entirely.
_STATE_DATABASE_GLOB: Final = "theurian-state-*.sqlite"


def _applied_migration_ids(paths: ProjectPaths, project_id: ProjectId) -> frozenset[MigrationId]:
    """Migration ids recorded as applied in *any* canonical-state database on disk.

    Read-only, and never the authority for whether a migration is safe to
    apply -- that is :meth:`MigrationEngine.plan`'s job, inside a real write
    transaction, against the one database currently being written to. Used
    only to choose which `UnenforceableScopeError` remedy to print (issue
    #63's HIGH-1): editing a migration nobody has ever applied is a routine
    fix; editing one some database already recorded trips FR-K5's checksum
    guard instead, and needs a different, honest procedure.

    **Checks every database in `paths.state`, not only the one for the
    current state hash (HIGH-1, recurred).** A revision applied under an
    earlier, unrefusing build was recorded in the database for the state hash
    *at that time*. Adding any further migration afterward shifts the state
    hash (ADR-0016) -- `database_for(current_hash)` then names a database
    that has never been built, and checking only that one database made an
    applied revision read as unapplied the moment anything else was added on
    top of it: exactly the ordinary shape of issue #63's own upgrade path,
    not an edge case.

    A migration id counts as applied here if *any* still-on-disk database
    recorded it -- deliberately broader than what FR-K5 itself checks
    (`_verify_history` guards only the *active* database, via the
    active-state pointer, not every database on disk). That breadth is a
    **safe over-correction, not an exact correspondence with FR-K5**: it
    cannot pick the unapplied-case remedy for a migration genuinely recorded
    somewhere, which is the direction that matters -- reopening HIGH-1's
    loop. The risk it takes on instead is the harmless one: offering the
    always-valid, always-safe applied-case procedure (edit, delete state,
    rebuild) to a revision whose only on-disk record sits in some
    long-abandoned, non-active database, where the simpler unapplied-case
    edit would in principle have sufficed. That costs a reader one
    unnecessary `rm -rf .theurian/state/` on a contrived history; it never
    costs a false "nothing was ever applied".

    Any failure opening one database is treated as "nothing recorded there"
    rather than surfaced, and the remaining databases are still checked: the
    caller is already reporting a different failure (`UnenforceableScopeError`),
    and replacing it with an unrelated crash from a code path whose only job
    is choosing a string would be worse than picking the more common remedy.
    """
    if not paths.state.is_dir():
        return frozenset()
    ids: set[MigrationId] = set()
    for database in sorted(paths.state.glob(_STATE_DATABASE_GLOB)):
        try:
            try:
                with SqliteCanonicalStore(database) as store:
                    applied = store.applied_migrations(project_id)
            except EngineVersionMismatchError:
                # Another engine's history still records what was applied (#853);
                # another schema's is skipped below.
                applied = applied_migrations_of_any_engine(database, project_id)
        except (
            SchemaVersionMismatchError,
            StateDatabaseNotAFileError,
            StateDatabaseUnreadableError,
            StateDirectoryUnwritableError,
            WriteTransactionBusyError,
        ):
            # `WriteTransactionBusyError` joins the two above because the store
            # stopped re-wrapping it (#484 round three): without it, a database
            # another process happens to hold would escape this loop and crash a
            # helper whose only job is choosing a remedy string -- exactly the
            # "unrelated crash" the docstring above refuses. Skipping the held
            # database is the same safe over-correction as skipping an unreadable
            # one, and for the same reason.
            #
            # `StateDirectoryUnwritableError` (#530) and
            # `StateDatabaseNotAFileError` (#526) join for that reason again. The
            # state directory is the same one for every database this loop opens,
            # so a mode that denies the write denies it for all of them; and a
            # stray artefact at one database's path says nothing about the
            # migration ids recorded in the others. Neither is reported from a
            # helper whose only job is choosing a remedy string.
            continue
        ids.update(migration_id for migration_id, _ in applied)
    return frozenset(ids)


def _unenforceable_scope_remedy(
    exc: UnenforceableScopeError, paths: ProjectPaths, project_id: ProjectId
) -> str:
    """Which of the two `UnenforceableScopeError` remedies applies (issue #63)."""
    if exc.migration_id in _applied_migration_ids(paths, project_id):
        return UNENFORCEABLE_SCOPE_REMEDY_APPLIED
    return UNENFORCEABLE_SCOPE_REMEDY_UNAPPLIED


def _refuse_a_set_a_static_guard_rejects(context: CommandContext, *, as_json: bool) -> None:
    """Report whichever whole-set guard refuses, identically at both commands.

    **The guards are not listed here.** They come from
    :func:`run_static_migration_guards`, which is the one place that decides
    which rules are decidable from the migration files alone and in what order.
    ``migrate validate`` and ``migrate apply`` used to name them -- the scope
    refusal inline with its own ``try``, the other two through a wrapper each --
    while ``_check_migrations`` in ``cli/setup_commands.py``, the checker
    `doctor` consults, kept a third list. Nothing pinned the lists to one
    another, so a fourth guard would reach some of them and be found missing from
    the rest only once the two commands disagreed about the same directory:
    issue #36's class, and the shape #91 already found between `doctor` and
    `migrate validate`.

    What stays here is the **translation**, which is the CLI's own and not the
    guards': each refusal keeps the exit code and the remedy this command already
    published, and ``UnenforceableScopeError``'s remedy is still chosen by
    whether the offending migration has been applied (issue #63). A probe cannot
    use any of it -- ``_fail`` exits the process -- which is exactly why the
    verdict half had to live somewhere both could call.

    One function rather than a ``try``/``except`` in each command, so `apply`
    keeps its own return-statement budget while refusing before
    ``create_database`` runs and leaving no state database behind (issue #210,
    T-21).
    """
    try:
        run_static_migration_guards(context.loaded.migration_set)
    except UnenforceableScopeError as exc:
        _fail(
            str(exc),
            remedy=_unenforceable_scope_remedy(exc, context.paths, context.project_id),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
    except DuplicateContentFileError as exc:
        _fail(
            str(exc),
            remedy=DUPLICATE_CONTENT_FILE_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
    except AliasItemCollisionError as exc:
        _fail(
            str(exc),
            remedy=ALIAS_ITEM_COLLISION_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
    except MigrationError as exc:
        # Terminal net for the guard set. A *fourth* whole-set guard added to
        # `run_static_migration_guards` raises a `MigrationError` subclass this
        # function has no dedicated branch for, and without this it would escape as
        # a Rich traceback -- exit 1, empty stdout, no `{error, remedy}` document
        # even under `--json`, the CP-2 shape every branch above exists to avoid.
        # The three guard errors are each a *direct* `MigrationError` subclass with
        # no mutual inheritance, so the specific branches above always win for the
        # three that exist; this catches only a type they do not name. It prefers
        # the new error's own `.remedy` over the generic pointer, since only the
        # guard that raised knows the exact fix.
        _fail(
            str(exc),
            remedy=exc.remedy or _UNNAMED_GUARD_REFUSAL_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )


def _refuse_an_uncommitted_migration(context: CommandContext, *, as_json: bool) -> None:
    """Refuse an apply whose migration files are not committed at HEAD (ADR-0034, T-15).

    The predicate, per migration, is decision 1's: the file is tracked by git and
    the bytes the engine will apply hash -- under the path's gitattributes -- to the
    id git committed at ``HEAD``. It is evaluated against ``migration.source_bytes``
    -- the loader's read of the bytes the engine will apply -- not a second read of
    the file, so there is no check-to-load race for an untrusted same-UID process to
    win (:class:`CommittedMigrationCheck`).

    Called only when ``--allow-uncommitted`` was not passed, and seated in
    ``migrate apply`` before ``create_database`` so a refused apply leaves no state
    database behind -- the same band, and the same reason, as
    :func:`_refuse_a_set_a_static_guard_rejects` (decision 4). A tree with no git
    never reaches here: ``resolve_context`` already refused it (decision 3), so the
    escape hatch this refusal names governs exactly one case -- a git tree whose
    migration file is not committed.
    """
    check = CommittedMigrationCheck(context.paths.root)
    for migration in context.loaded.migration_set.migrations:
        source_path = migration.source_path
        source_bytes = migration.source_bytes
        # `load_migrations` always sets both `source_path` and `source_bytes`
        # (`_load_one`); a `None` in either is an in-memory set no file backs, which
        # cannot be proven committed -- treated as NOT_TRACKED so it refuses rather
        # than being waved through.
        comparison = (
            HeadComparison.NOT_TRACKED
            if source_path is None or source_bytes is None
            else check.compare_to_head(source_path, source_bytes)
        )
        if comparison is HeadComparison.COMMITTED:
            continue
        label = source_path if source_path is not None else str(migration.migration_id)
        # The headline is split by verdict: a MODIFIED file *is* committed -- it was
        # committed once and edited since, so an "is not committed" headline was
        # false of it (round-1 code-review/security) -- while a NOT_TRACKED file
        # genuinely never was. Both name the file, carry the same escape-hatch
        # remedy, and echo no file content (SEC-7).
        message = (
            f"{label} differs from the version committed at HEAD: the bytes that would "
            f"apply are not the committed ones. This project's approval model is the "
            f"merge (ADR-0013), so `migrate apply` refuses a migration whose applied "
            f"bytes differ from HEAD."
            if comparison is HeadComparison.MODIFIED
            else f"{label} is not committed: git does not track it at HEAD, so it was "
            f"never committed. This project's approval model is the merge (ADR-0013), so "
            f"`migrate apply` refuses a migration that has not been committed."
        )
        _fail(
            message,
            remedy=_UNCOMMITTED_MIGRATION_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return


def _refused_migration_ids(migration_set: MigrationSet) -> list[str]:
    """Every migration id `migrate validate`/`apply` would refuse, for `status`.

    Three gating rules feed `refusedIds`: the tenant/ACL scope rule (issue #63),
    the one-body-one-revision rule (issue #210), and the alias/item-id collision
    rule (SEC-13, T-21). Each has a non-throwing enumerator split from its
    throwing refusal precisely so `status` can report without gating -- reporting
    only some of them told a reader `refusedIds: []` for a set `validate`/`apply`
    exit 4 on. Deduplicated in first-seen order (a migration can carry more than
    one fault), so the field is stable.
    """
    seen: dict[str, None] = {}
    for migration_id in (
        *unenforceable_scope_violations(migration_set),
        *duplicate_content_file_violations(migration_set),
        *alias_item_collision_violations(migration_set),
    ):
        seen.setdefault(str(migration_id), None)
    return list(seen)


def _state_remedy(exc: TheurianError) -> str:
    """What to run after a command failed while reaching the canonical store.

    **Called from a catch-all, because a guard's promise reaches only as far as
    the exception is caught.** ``StateDatabaseUnreadableError`` keeps the
    corrupted cell out of its own message and keeps the real exception on
    ``__cause__``; Typer then renders a Rich traceback that prints ``__cause__``
    one line below it. Measured against the real CLI with one cell overwritten,
    ``theurian migrate status --json`` and ``theurian migrate apply --json``
    published it from six positions that way -- ``DomainError: ContentHash must
    be 64 lowercase hex characters, got '<the cell>'`` -- each with exit 1 and an
    empty stdout where ``--json`` promises a document (CP-2). Converting the
    escape is what makes the guard's withholding worth anything, so the ``except``
    is over ``TheurianError`` rather than over the types known to arrive today.

    Three unrelated families reach it: a file this build cannot interpret,
    another process holding the write lock, and a migration set the store
    refused. One cure for all three would send two of the three callers to the
    wrong file -- and :data:`STATE_REBUILD_REMEDY` is the one that deletes
    something, so it is the one that must never be the default.

    A fourth arrived with #481 -- a symbolic link at the lock path, whose cure is
    to remove that link -- and it is answered by ``exc.remedy`` rather than by a
    fifth ``isinstance``, which is the #205 rule ``_context_remedy`` already
    applies: a self-describing subtype carries its own cure, including subtypes
    this function has never heard of. It sits at the tail, below the two branches
    above, so the recorded decision that ``STATE_REBUILD_REMEDY`` is never a
    default is untouched -- and it changes nothing for the types named above,
    neither of which sets a remedy. ``WriteLockTimeoutError`` does set one, and
    it is byte-identical to its branch here (#404 R1-5).
    """
    if isinstance(exc, StateDatabaseUnreadableError | SchemaVersionMismatchError):
        return STATE_REBUILD_REMEDY
    if isinstance(exc, WriteLockTimeoutError):
        return "Wait for the other `theurian` process to finish, then retry."
    return exc.remedy or (
        "Fix the migration set, then retry. `theurian migrate validate` reports what can "
        "be checked without touching state."
    )


def _context_remedy(exc: TheurianError, *, default: str) -> str:
    """The remedy that matches why resolving the project actually failed.

    ``resolve_context`` does three things — find the Git working tree, ask the
    registry which project this root is, and load and validate every migration —
    so a fixed "run this inside a Git repository" told a user with a malformed
    migration to go looking for a ``.git`` directory that was already there.

    A non-empty ``exc.remedy`` wins over everything below it, checked first
    rather than per type. Before ``TheurianError.remedy`` existed, this
    function hand-enumerated every self-describing subtype —
    ``isinstance(exc, ProjectError)``, then a second, growing
    ``isinstance(exc, MigrationContentUnreadableError |
    MigrationFileUnreadableError)`` added when the second one joined the
    first — a list that had to be remembered and extended at every new
    self-describing error (issue #205). Checking the attribute once replaces
    an open-ended list with a property every such error already satisfies by
    construction, including ones this function has never heard of, like
    ``SchemaUnreadableError``.
    """
    if exc.remedy:
        return exc.remedy
    if isinstance(exc, MigrationCycleError):
        return "Break the dependency cycle shown above, then retry."
    if isinstance(exc, MigrationError):
        return "Fix the migration file, then retry."
    return default


@dataclass(frozen=True, slots=True)
class _RegistryRead:
    """What the registry could say, including that it could say nothing.

    A file whose top level does not parse holds no set of ids, so ``unreadable``
    -- which names *which* entries are broken -- cannot be computed at all, and
    ``failure`` carries the refusal in its place. Both arrive as values rather
    than as an exception because ``project status`` answers at exit 0: it reports
    for repositories that are not projects at all, and a raise from the registry
    read replaced its entire ``--json`` payload with a Rich traceback.
    """

    entries: dict[str, dict[str, str]]
    unreadable: tuple[str, ...]
    failure: TheurianError | None
    path: Path

    def failure_fields(self, *, reason_key: str, remedy_key: str) -> dict[str, str]:
        """Why the registry could not be read and what cures it, or nothing.

        Emitted beside a ``registered`` of ``None`` and never alone, on **both**
        branches of ``project status``: a payload that says "cannot know"
        without saying why is a status a user cannot act on.

        **The two branches spell the keys differently**, which is why they are
        arguments here rather than literals. On the resolved branch the registry
        is the file whose failure ``reason``/``remedy`` is about, so it takes
        them. On the unresolved branch it is not: :func:`_unresolved_status`
        publishes the *resolution* failure's prose under those names, and
        ``resolve_context`` loads and validates the migrations before it asks
        the registry which project this root is -- so a broken migration raises
        first, and that payload paired a ``registered: null`` with migration
        prose while naming the file the null came from nowhere (issue #381).
        That branch takes ``registryReason``/``registryRemedy`` instead, beside
        the resolution failure's own pair rather than in place of it.

        Not the only reason ``registered`` can be ``None`` -- see
        :meth:`holds_root`, whose other case is
        :meth:`unreadable_entry_fields`'s. Gated on :attr:`failure` rather than
        on that null for exactly that reason: the cure below offers to delete a
        file whose only problem may be one entry ``theurian project unregister``
        removes.

        The ``default`` is
        :func:`~theurian.application.project_service.registry_deletion_remedy`
        itself rather than a cure written here, because a destructive offer
        spelled once per layer is what drifts across a seam (PR #596's family,
        recorded in :mod:`theurian.infrastructure.review_evidence.cures`). The
        arm is ``UNKNOWN`` and can be nothing else: a ``default`` renders only
        for an error carrying no ``remedy``, so this surface cannot know what
        opened and what did not -- the member's own note says the rest.
        """
        if self.failure is None:
            return {}
        return {
            reason_key: str(self.failure),
            remedy_key: _context_remedy(
                self.failure,
                default=registry_deletion_remedy(self.path, RegistryFailureArm.UNKNOWN),
            ),
        }

    def unreadable_entry_fields(self) -> dict[str, str]:
        """The *other* cause of a null ``registered``, said out loud (issue #384).

        :meth:`failure_fields`' exclusive twin. That one answers for a registry
        this process could not read at all; this one answers for a file that
        parsed and holds entries :meth:`ProjectRegistry.unreadable_ids` reports,
        which is the second condition :meth:`holds_root` refuses on. The two
        cannot both fire: :func:`_read_registry` builds its failure arm with an
        empty :attr:`unreadable`, and it is the only thing that constructs this
        class. ``git grep -n '_RegistryRead('`` answers three lines -- that
        function's two arms, and this sentence quoting the search. The guard
        below restates the exclusion anyway rather than leaving the emit site to
        order two producers that never overlap.

        Measured at ``28f5f115``, the resolved payload for a registry holding
        one hand-edited entry was the full shape with ``registered: null``, the
        offending id under ``unreadable``, and no ``reason`` or ``remedy``
        anywhere in it, while ``theurian project list`` over the same file
        printed the ``theurian project unregister`` cure. So this payload
        withheld an answer and left the reader to work out both why it was
        withheld and what to do about it -- the defect issue #381 fixed one
        branch over, arriving here through the other cause of the same null.

        **The cure is per entry, and the whole-file one must not reach it.**
        The file parsed; one line in it is bad, and
        :func:`~theurian.application.project_service.registry_deletion_remedy`
        offers to unregister every project on the machine and re-derive every id
        from a directory name. ``unregister_commands`` is imported from the
        module that renders the registry's own refusals rather than re-spelled
        here, so this surface cannot forget either of the two things a
        hand-edited key needs -- the ``shlex.quote`` that makes it one shell
        word, and the ``--`` that makes that word an argument rather than an
        option. That the two texts stay apart is checked rather than
        intended: ``test_cli_commands.py``'s
        ``_assert_this_is_not_the_whole_file_deletion_cure`` walks
        ``THE_PINNED_CURE_LEADS`` -- whose key set is asserted to *be*
        ``RegistryFailureArm``'s member set, so a fifth arm joins the walk the
        day it is added -- and refuses this remedy if it carries any of them, or
        the shared tail, or its cost sentence, or its re-registration.

        **"Each removes only the entry it names" is the one claim this text makes
        about a command it does not run**, and
        ``test_a_reader_of_the_unreadable_entry_cure_recovers_by_following_it``
        is its key: that test reads the invocation out of this remedy's own
        backticks, runs it against a two-entry registry, and asserts the other
        entry survived -- ``registered`` back to ``True`` with ``unreadable``
        empty. It goes RED if this ever stops being true of
        :meth:`ProjectRegistry.unregister`.

        Published only from the resolved branch, and what is *held* about the
        unresolved one is narrower than "nothing there is missing". For a
        **rootless** entry it is held. :meth:`ProjectRegistry.ids_for_root`
        refuses every root while one exists, so that state resolves nowhere,
        and ``test_a_rootless_entry_keeps_the_refusals_own_per_entry_cure``
        plants exactly that entry and asserts that the payload is the
        unresolved shape, that ``remedy`` *is* the refusal's own text, and that
        the text backticks one well-formed ``unregister`` naming the id. A pair
        rendered from here would break the middle one. The **unusable-key**
        kind can reach that branch as well, beside an unrelated resolution
        failure, and there its ``unreadable`` id is explained by nothing; that
        gap was reproduced in PR #626's round one and is issue #628's, not this
        method's.
        """
        if self.failure is not None or not self.unreadable:
            return {}
        return {
            # **The cause named here is `holds_root`'s own, and no other**
            # (PR #626 round one). The text this replaces offered two, and
            # neither survived. "An entry that names no root" is not what
            # reaches this branch: `ids_for_root` refuses every root while one
            # exists, so resolution fails and the payload is
            # `_unresolved_status`' instead -- only the window between that read
            # and `_read_registry`'s own can leave a rootless id in this list,
            # and a race is not a cause to lead a diagnosis with. The second was
            # worse than unreachable, it was contradicted: for the unusable-key
            # kind that *does* reach here, `ids_for_root` over the same file
            # reads that entry's `rootPath`, sees some other directory, and ends
            # its refusal "Every other project on this machine is unaffected" --
            # so the product held two disagreeing sentences about one registry
            # at one instant, and the half printed here is the one that same
            # file refutes.
            #
            # What is true of either kind is weaker, and is the whole of it: the
            # membership answer is computed from what `load` returned, `load`
            # drops an entry it cannot read, and nothing left in it can say what
            # a dropped entry registers. That is `holds_root`'s own argument for
            # the null, said in the field that explains the null.
            #
            # The ids are `repr`-quoted, as `ids_for_root`'s unusable-key refusal
            # already spells them over the same file, so an empty-string key
            # renders as `''` rather than turning the list into `()`.
            "reason": (
                f"{self.path} holds entries that cannot be read "
                f"({', '.join(repr(pid) for pid in self.unreadable)}), and this answer is "
                f"computed from the entries it could load, which are not those. What a "
                f"dropped entry registers is unreadable, so whether this root is registered "
                f"is unanswerable from what is left -- and reporting it as unregistered "
                f"would be a claim rather than an answer."
            ),
            # One more site that spells `theurian project unregister` at a user,
            # and the neighbours are named because the standing temptation is to
            # share one sentence between them. Re-locate rather than trusting
            # any line number written here:
            #
            #   git grep -n 'theurian project unregister' -- packages/theurian-core/src
            #
            # `ProjectRegistry.ids_for_root`'s two refusals render through this
            # same `unregister_commands`, so they are one text at two call sites
            # and the end-of-options marker reached them for free. `project_list`
            # below renders the `<id>` placeholder instead: it has a list of ids
            # beside it and no single one to name, so there is nothing there for
            # a marker to protect. `mcp/tools.py`'s `_unresolvable` keeps a
            # private `shlex.quote` render and so still carries the
            # option-shaped-id defect this one just lost (#629). What differs
            # *here* is where the text lands -- not as a raised error's `remedy`
            # but as a field of a payload this command emits at exit 0, beside
            # the `registered: null` it explains -- which is why it is written
            # out rather than borrowed from a refusal that is not being raised.
            # Folding the renders onto one helper is recorded as a consolidation
            # candidate on #622 rather than taken here.
            "remedy": (
                f"Remove them: {unregister_commands(self.unreadable)}. Each removes only the "
                f"entry it names. `theurian project list` shows them under `unreadable`."
            ),
        }

    def holds_root(self, root: Path) -> bool | None:
        """Whether any entry registers this root, or ``None`` where it cannot say.

        **The single rule behind every ``registered`` field ``project status``
        emits from inside a Git working tree, on both of its branches.** Outside
        one this is never called: :func:`_unresolved_status` short-circuits on
        ``find_git_root`` and publishes the literal ``False`` it initialised the
        payload with, because a directory in no working tree is not a project
        whatever the registry says, and no entry could be about it -- so even a
        registry that does not parse leaves that ``False`` standing. Every rule
        below is a rule about the in-tree case.

        It replaced a pair of id-keyed answers, and each was wrong in its own
        direction.

        The unresolved branch asked "is *anything* registered?" -- there is no id
        to ask about when ``resolve_context`` has failed -- and a healthy
        registry answers that ``False``. Since that failure is usually nothing to
        do with registration (an unreadable ``.theurian/migrations``, a malformed
        migration, a state schema that will not parse), the command contradicted
        ``project list`` about the same file in the same breath and told a user
        to run ``project register`` in a repository already registered.

        The resolved branch asked about ``context.project_id``, which is only a
        *proposal*: with no registry entry for the root, ``resolve_context``
        falls back to the directory name. Two teams checking out ``api`` were
        enough -- an unregistered ``team-two/api`` reported ``registered: true``
        off ``team-one``'s entry. That is the misrouting
        :meth:`ProjectRegistry.ids_for_root` exists to refuse, arrived at by the
        one field that was not asking it. Both issue #226.

        The root is normalised through :func:`entry_root`, the predicate
        :meth:`ProjectRegistry.load` and :meth:`ProjectRegistry.ids_for_root`
        already partition the file on, rather than by a second
        ``Path(...).resolve()`` here: two surfaces deriving one fact separately
        is how they come to disagree about it.

        **An unreadable entry overrules a match**, of either kind
        :meth:`ProjectRegistry.unreadable_ids` reports. One that names no root
        cannot be compared against this one, so it cannot be ruled out as a
        *second* registration of this same directory, and answering ``True``
        would settle a question the missing field was the only thing that could
        have settled -- the refusal :meth:`ProjectRegistry.ids_for_root` makes,
        for the same reason, and why it refuses every root rather than only the
        plausible ones. One keyed by an id no consumer accepts *does* name a
        root, and this is deliberately broader there: ``ids_for_root`` can see
        that such an entry belongs to some other directory, while
        :attr:`entries` holds what ``load`` kept and ``load`` kept neither kind,
        so there is nothing here to reason from. "Cannot say" about a partly
        illegible registry is the conservative direction, and :attr:`unreadable`
        names the entry to remove. An id-keyed rule had no equivalent of any of
        this: "is this id a key of this file" stays decidable whatever else is
        wrong.

        **What that costs the resolved branch, which is more than a race.** A
        commit body on this branch claimed a resolved payload could only meet an
        unreadable entry through the window between ``resolve_context``'s
        registry read and this command's own, since ``ids_for_root`` refuses on
        any unreadable entry. It does not refuse on the second kind: an unusable
        key over an absolute ``rootPath`` naming another directory is neither
        rootless nor an unusable id among the entries naming *this* root, so
        resolution succeeds and this returns ``None`` deterministically, with
        ``projectId`` and ``root`` beside it. That is the design above, not an
        accident, and it is pinned by
        ``test_the_resolved_branch_reaches_the_same_null_with_nothing_racing_it``.

        The race is real as well, and it does not only degrade toward ``None``:
        a registration landing mid-window yields ``True`` here beside a
        ``projectId`` derived before it existed. Both are the same property
        stated once -- **this answers about the registry as of its own read,
        while ``projectId`` and ``root`` describe resolution time** -- and the
        two instants are not reconciled, deliberately: making them one read is a
        change to ``resolve_context``'s contract, not to this method.
        """
        if self.failure is not None:
            return None
        if self.unreadable:
            return None
        wanted = root.resolve()
        return any(entry_root(entry) == wanted for entry in self.entries.values())


def _read_registry() -> _RegistryRead:
    """Read the registry, turning a file it cannot parse into a value.

    The failure converted here is raised by ``ProjectRegistry._raw_entries``,
    which *every* reader reaches -- ``load``, ``unreadable_ids``,
    ``ids_for_root``, ``register`` and ``unregister`` alike. Auditing the callers
    of ``load`` alone therefore misses it, and that is precisely how
    ``project status`` came to call ``unreadable_ids()`` from inside the
    ``except`` block handling the raise ``ids_for_root`` had just made: exit 1
    with an empty stdout, from a command whose contract is exit 0 and a payload.
    """
    reg = registry()
    try:
        return _RegistryRead(
            entries=reg.load(), unreadable=reg.unreadable_ids(), failure=None, path=reg.path
        )
    except TheurianError as exc:
        return _RegistryRead(entries={}, unreadable=(), failure=exc, path=reg.path)


def _read_active(paths: ProjectPaths, as_json: bool) -> ActiveState | None:
    """The active state pointer, or an ``{error, remedy}`` exit if it is broken.

    The registry's sibling, and it exists for the same reason ``_read_registry``
    does: ``read_active_state`` raises, and a raise from a state file that
    nothing converts is a Rich traceback with an empty stdout, from a command
    whose contract is a JSON payload (CP-2). Measured before this existed, an
    ``active.json`` holding four bytes of text failed ``theurian migrate
    status``, ``migrate validate``, ``migrate apply``, ``ingest``, ``index
    build`` and ``index status`` that way in one go -- all six through the single
    unguarded read in ``_verify_history``.

    Not folded into ``_require_project``'s ``except`` chain, because the raise
    happens *after* it, in ``_verify_history``; and deliberately reachable from
    ``cli.index_commands`` too, so the two composition roots cannot print
    different cures for the same file.

    **Two root causes arrive at this one call, and they keep different exit
    codes** (#525). ``read_active_state`` resolves ``paths.active_pointer``
    before it reads it, so a ``.theurian/state`` or an ``active.json`` that
    resolves outside the working tree refuses *here* -- a doctored tree, graded
    through :func:`_fail_a_path_escape` like the rest of the class. A pointer that
    merely will not parse is
    derived state to delete, which is this function's own exit 1 and is not
    #525's to regrade. The two ``except`` clauses in order are the whole
    distinction; a single ``except TheurianError`` sees one type and answers one
    way, which is why the escape was answered "delete this file" at exit 1 across
    the six state readers the sweep measures.
    """
    try:
        return read_active_state(paths)
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        raise
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(exc, default=ACTIVE_POINTER_REMEDY),
            as_json=as_json,
            code=1,
        )
        raise


def _unlink_database_and_sidecars(database: Path) -> None:
    """Delete a state database file, its `-wal` and its `-shm`, if present.

    A WAL-mode database (`PRAGMA journal_mode = WAL`) carries committed data in a
    `-wal` sidecar and its shared-memory index in a `-shm` one, so deleting the
    main file alone could leave a poisoned WAL to be replayed against whatever
    is written in its place -- the same replay the read side opens `mode=ro` to
    avoid. All three go; `missing_ok` covers both callers' ordinary cases: a
    clean checkpoint already removed the sidecars, or nothing was ever written
    at all.

    Two callers, two different reasons, both wanting the identical operation
    rather than two copies of it: :func:`_discard_untrusted_state` removes a
    database this installation did not build; `migrate_apply`'s own locked
    section removes whatever its own failed attempt at `create_database` left
    behind (issue #468, the `index_commands.py::_run_build` precedent -- "a
    half-built X is worse than none").
    """
    for sidecar in ("", "-wal", "-shm"):
        database.with_name(f"{database.name}{sidecar}").unlink(missing_ok=True)


def _discard_untrusted_state(database: Path) -> None:
    """Delete a state database this installation did not build, sidecars and all.

    A database file at the name this build would use, that this installation
    did not produce -- a doctored `.theurian/state/` shipped in the repository
    past its ADR-0004 ignore. Applying migrations *into* it would leave its
    injected knowledge rows untouched (an idempotent replay leaves them as they
    are) and then stamp the result as this install's build.
    `git rm --cached` is still the user's job for a tracked copy (the refusal on
    the serve side names it); this only stops the untrusted bytes from being
    adopted here.
    """
    _unlink_database_and_sidecars(database)


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _layout_refusal(exc: OSError) -> str:
    """Why the ``.theurian/`` layout could not be created, naming the path in the way.

    ``exc.filename`` and not ``exc.strerror``, and not ``type(exc).__name__``
    either. ``strerror`` is the bare OS phrase -- ``'File exists'`` for the
    dangling-link plant -- which tells an operator nothing about *which* of the
    thirteen paths ``initialize_project`` creates stopped it, and the remedy
    beside this message sends them to that path. Both are published: the phrase
    says what the OS refused, the filename says where.

    An absolute path is correct on this surface. ``init`` is a terminal command
    whose whole subject is the working directory, every sibling refusal here
    already prints one (``_fail_a_path_escape``, the ``.gitignore`` arms), and
    the rule that keeps operators' paths out is the *MCP* one.
    """
    where = exc.filename or "a path under .theurian/"
    return (
        f"The .theurian/ layout could not be created: {exc.strerror or type(exc).__name__} "
        f"at {where}."
    )


def _resolve_or_refuse(
    as_json: bool, *, start: Path | None = None, project_id: ProjectId | None = None
) -> CommandContext:
    """Resolve a context for the two commands that run *before* a project exists.

    ``init`` and ``project register`` cannot go through :func:`_require_project`:
    that one opens the previously active state database and verifies migration
    history (:func:`_verify_history`, ``database_for``), which is meaningless
    before a build exists, and it calls ``resolve_context()`` argument-less, so it
    cannot carry ``project register``'s ``start`` and explicit ``project_id``.
    Both paths *do* load the migration set -- ``resolve_context`` does that on
    every route, which is why the escape arms below are shared rather than skipped.
    The default remedy is "run this inside a Git repository" because that is the
    failure both of them actually meet.

    Both escape arms go before the generic branch, and have to: each escape type
    is a ``TheurianError``, so a ``.theurian`` a clone delivered as a link out of
    the tree (``ProjectPathEscapeError``) or a ``.theurian/migrations`` it
    delivered the same way (the loader's ``PathEscapeError``) would otherwise fall
    into the generic branch and exit 1 -- publishing "Run this inside a Git
    repository." to somebody standing in one, while the same clone's link one
    level deeper answered ``EXIT_STATE_ERROR`` (#550). The two arms are the same
    grading :func:`_require_project` gives, kept identical by
    ``test_every_cli_resolver_grades_the_same_escape_types``.

    Never returns on the failure paths -- :func:`_fail` raises ``typer.Exit`` --
    and the trailing ``raise`` is what says so to a type checker, the shape
    :func:`_require_project` already takes.
    """
    try:
        return resolve_context(start, project_id)
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        raise
    except PathEscapeError as exc:
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        raise
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(exc, default="Run this inside a Git repository."),
            as_json=as_json,
            code=1,
        )
        raise


def init_command(as_json: JsonOption = False) -> None:
    """Create ``.theurian/`` in the current repository.

    Never overwrites an existing file. Re-running reports an empty change set.
    """
    context = _resolve_or_refuse(as_json)

    try:
        created = initialize_project(context.paths)
    except ProjectPathEscapeError as exc:
        # Measured at exit 1 until this arm: `initialize_project` calls `_contain`
        # directly for every directory it creates, so an escaping
        # `.theurian/knowledge` present at init time -- what a clone delivers --
        # refused here while the identical refusal under a swept command reported
        # 4. `init` is outside `CLI_SWEEP` (it writes `.theurian/` and appends to
        # `.gitignore` in the working directory), which is why the sweep could
        # not see it and a reviewer had to.
        _fail_a_path_escape(exc, as_json=as_json)
        return
    except TheurianError as exc:
        # `initialize_project` now refuses a `.theurian` subtree that a tracked
        # symlink points outside the working tree (#237), rather than `mkdir`-ing
        # the knowledge directories at the link's target. Its `.remedy` names the
        # cure; without this `except` it arrived as a Typer traceback, since the
        # resolve guard (`_resolve_or_refuse`, which `init` calls above) covers
        # only the resolve and not this `initialize_project` call.
        _fail(
            str(exc),
            remedy=_context_remedy(exc, default="Repair the .theurian layout, then re-run."),
            as_json=as_json,
            code=1,
        )
        return
    except OSError as exc:
        # The `mkdir` itself, which containment cannot speak for: a clone
        # carrying a *dangling* `.theurian/cache` link makes `exists()` answer
        # `False` and `mkdir(parents=True)` then raise `FileExistsError`
        # (errno 17) -- `exist_ok` is not passed here and would not help, since
        # it suppresses `EEXIST` only once `is_dir()` agrees, and it follows the
        # link to answer. Measured at `75fe9b4f` against the real CLI: exit 1,
        # **zero bytes on stdout**, a Rich traceback naming this line (#571's
        # second face). A regular file at one of those paths, and a read-only
        # `.theurian/`, arrive the same way.
        _fail(
            _layout_refusal(exc),
            remedy=(
                "Remove or repair whatever sits at the path the message names -- a "
                "clone can deliver it as a symbolic link to nowhere -- then re-run "
                "`theurian init`."
            ),
            as_json=as_json,
            code=1,
        )
        return

    try:
        gitignore_changed, _ = ensure_gitignore(context.paths.root)
    except TheurianError as exc:
        # Two refusals now, both raised by `ensure_gitignore` with their own
        # cures: markers that do not delimit one block (the .gitignore half of
        # #128), and a symbolic link at `.gitignore` itself (#571). Either
        # arrived here as a Typer traceback with the remedy buried in it,
        # because the only `except` in this command wraps `resolve_context`.
        # The directories above are already created and are not undone: they are
        # `.theurian/` and nothing else, and a re-run after the repair adds the
        # ignore block to them.
        _fail(
            str(exc),
            remedy=_context_remedy(exc, default="Repair the .gitignore block, then re-run."),
            as_json=as_json,
            code=1,
        )
        return
    except (OSError, UnicodeDecodeError) as exc:
        # **What still arrives here, after the arm above took the rest** (round
        # two). This comment used to name the symbolic link among the conditions
        # and it no longer reaches this arm at all: `_read_authored_file`
        # converts the `ELOOP` into a `ProjectError`, which the
        # `except TheurianError` above catches. What is left is the ordinary
        # filesystem refusals -- an unreadable or unwritable file, a directory
        # where the file belongs (whose `IsADirectoryError` the link converter
        # re-raises), a full disk -- each of which ended `init --json` in a
        # traceback with an empty machine channel until this arm existed.
        #
        # `UnicodeDecodeError` is kept beside `OSError` defensively and is no
        # longer reachable through this call for `.gitignore` (#367): the
        # `ensure_gitignore` read and write (`_read_authored_file`,
        # `_write_gitignore`) now decode and encode with
        # `errors="surrogateescape"`, which cannot fail to decode -- so a
        # non-UTF-8 `.gitignore` makes `init` succeed rather than raise here.
        # That retires the `.gitignore` decode source alone; the `OSError` arm
        # above it is still live for the filesystem faults this comment already
        # names, and `UnicodeDecodeError` is a `ValueError` an `except OSError`
        # would not have seen anyway, so it stays in the tuple against a decode
        # source this call does not have today.
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else "it is unreadable"
        _fail(
            f"The Theurian block could not be written to .gitignore: {reason}. "
            f"The `.theurian/` directories were created; nothing else was changed.",
            remedy=(
                # No symbolic-link clause: a link never reaches this arm, and a
                # cure naming a condition the reader cannot be in is the
                # wrong-remedy shape this project has shipped three times. No
                # "UTF-8" clause either, for the same reason: since #367 this
                # arm's reachable cause is `OSError` alone, and telling the
                # operator to fix an encoding sends them to inspect a fault
                # this exception is no longer raised for.
                "Make .gitignore a readable, writable regular file, then re-run "
                "`theurian init`. Until it carries the Theurian block, `git status` will "
                "show derived state that ADR-0004 means to keep out of the repository."
            ),
            as_json=as_json,
            code=1,
        )
        return

    _emit(
        {
            "projectId": context.project_id.value,
            "root": str(context.paths.root),
            "knowledgeDirectory": str(DEFAULT_KNOWLEDGE_DIRECTORY),
            "createdPaths": list(created),
            "gitignoreUpdated": gitignore_changed,
            "changed": bool(created) or gitignore_changed,
        },
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------


@project_app.command("register")
def project_register(
    path: Annotated[
        Path | None, typer.Argument(help="Project root. Defaults to the current directory.")
    ] = None,
    project_id: Annotated[
        str | None,
        typer.Option(
            "--project-id",
            help="Override the id. Needed when another project already holds the default.",
        ),
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Register a Git working tree as a project.

    One worktree is one project: two worktrees of the same repository can sit on
    different branches and therefore hold different knowledge (FR-P5).

    The id defaults to the directory name, which is not unique across a machine.
    A clash is refused rather than silently resolved -- see
    :meth:`ProjectRegistry.register` -- and ``--project-id`` is how it is broken.

    ``--project-id`` is not a rename. A repository that already has an id is
    refused a second one, because the id is stamped into canonical rows and index
    chunks when they are written: a second registration would produce a project
    that is addressable and empty.
    """
    # Parsed apart from `resolve_context`, and failed apart from it: a malformed
    # `--project-id` and an unresolvable working tree are different problems with
    # different cures, and folding both into one `except TheurianError` sent an
    # invalid `--project-id` through `_context_remedy`'s default -- "run this
    # inside a Git repository" -- which is true and answers nothing, since the
    # command was already inside one.
    #
    # `if project_id:` on purpose, not `is not None`: an empty string is treated
    # the same as an omitted flag below and falls back to the derived id, and
    # that fallback must stay reachable rather than turning into a parse failure.
    parsed_id: ProjectId | None = None
    if project_id:
        try:
            parsed_id = ProjectId(project_id)
        except TheurianError as exc:
            _fail(
                str(exc),
                remedy=(
                    "--project-id must be lowercase kebab-case (letters, digits, and hyphens), "
                    "e.g. `team-two-api`."
                ),
                as_json=as_json,
                code=1,
            )
            return

    # Through the shared resolver, so this command and `init` cannot disagree
    # about a doctored clone. Registering would record `rootPath` for a project
    # whose whole layout resolves outside the working tree, and every daemon
    # reading that entry would follow the link (#550).
    context = _resolve_or_refuse(as_json, start=path, project_id=parsed_id)

    project = Project(
        project_id=context.project_id,
        root_path=str(context.paths.root),
        repository_url=repository_url(context.paths.root),
        default_branch=default_branch(context.paths.root),
        knowledge_directory=DEFAULT_KNOWLEDGE_DIRECTORY,
        registered_at=context.clock.now(),
        last_seen_commit=current_commit(context.paths.root),
    )

    try:
        changed = registry().register(project)
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(
                exc,
                default=(
                    "Choose a distinct id with `--project-id`, or unregister the other project."
                ),
            ),
            as_json=as_json,
            code=1,
        )
        return

    _emit(
        {
            "projectId": project.project_id.value,
            "root": project.root_path,
            "repositoryUrl": project.repository_url,
            "defaultBranch": project.default_branch,
            "initialized": context.paths.knowledge_dir.is_dir(),
            "changed": changed,
        },
        as_json=as_json,
    )


@project_app.command("unregister")
def project_unregister(
    project_id: Annotated[str, typer.Argument(help="Project id to remove.")],
    as_json: JsonOption = False,
) -> None:
    """Remove a project registration.

    Removes the registration and nothing else. Git-tracked knowledge under
    ``.theurian/`` is untouched.

    This is the terminal command of the remedy chain: ``project list``,
    ``project status``, ``setup``'s registry probe, ``project register`` and
    every MCP tool answer an unreadable registry by naming it. So the remedy it
    prints when it *itself* fails is the last thing a user reads before running
    out of instructions -- and a fixed "check the project id" told a user whose
    registry file does not parse at all to go and check an id that was never the
    problem, in a listing that fails on the same file. ``_context_remedy`` keeps
    the cure attached to the refusal that actually happened, exactly as ``init``,
    ``project register`` and ``_require_project`` already do.

    **The argument is not validated, on purpose.** It used to be parsed as a
    :class:`ProjectId` first, which made this command refuse exactly the ids it
    exists to remove: a registry key is whatever a hand edit left behind, and
    ``theurian project unregister 'Team One/API'`` failed with "check the project
    id with `theurian project list`" -- the listing that had just printed it.
    That is the closed loop this whole remedy chain is built to break. Removing a
    key needs no id semantics; only writing one does, and writing goes through
    ``project register``.
    """
    try:
        removed = registry().unregister(project_id)
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(
                exc, default="Check the project id with `theurian project list`."
            ),
            as_json=as_json,
            code=1,
        )
        return

    _emit(
        {
            "projectId": project_id,
            "removed": removed,
            "knowledgePreserved": True,
            "note": "Git-tracked knowledge under .theurian/ was not touched.",
        },
        as_json=as_json,
    )


def _listed_project(project_id: str, entry: dict[str, str]) -> dict[str, str]:
    """One row of ``project list``: the whole entry, under the id that keys it.

    The id is the registry *key*, and any ``projectId`` the entry itself carries
    is dropped rather than merged. ``{"projectId": pid, **entry}`` published the
    entry's own value instead, because a later key wins -- and the registry is
    hand-editable, which is the premise ``unreadable`` exists for. The result was
    not a cosmetic mislabel. Measured against two registered projects with one
    hand-edited line, ``alpha``'s entry claiming ``projectId: beta``: this
    command listed ``beta`` twice, ``alpha`` appeared on no surface at all so the
    ``theurian project unregister <id>`` that every remedy in this module names
    could not be typed for it, and the id that *was* shown against ``alpha``'s
    row unregistered ``beta``.

    Kept whole rather than narrowed to the fields a caller acts on, which is
    where this deliberately differs from the ``project.list`` MCP tool: this is
    the surface a user reads to see what the registry actually holds, a field
    Theurian itself never writes included.
    """
    return {"projectId": project_id, **{k: v for k, v in entry.items() if k != "projectId"}}


@project_app.command("list")
def project_list(as_json: JsonOption = False) -> None:
    """List registered projects.

    ``unreadable`` names the ids whose entries the registry could not parse.
    They are reported here rather than only where they break something, because
    this is the command a user runs to find out what is registered -- and a
    skipped entry that only this command could show was a project that vanished
    with nothing said. The id is also the argument
    ``theurian project unregister`` needs, which is the remedy every other
    surface prints for them, so hiding it here made that remedy untypable.

    Always emitted, empty list included: a consumer that has to branch on whether
    a key is present will eventually forget to.

    The failure this command cannot recover from -- a file that is not JSON at
    all, so there is no set of ids to partition -- is reported rather than
    raised. It used to escape as a Rich traceback, which mattered more here than
    anywhere else: this is the command every other surface names when it wants a
    user to go and look, `project unregister`'s remedy included, so the one place
    `registry_deletion_remedy` was written for was the one place it never
    reached.
    """
    reg = registry()
    try:
        entries = reg.load()
        unreadable = reg.unreadable_ids()
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(
                exc, default=registry_deletion_remedy(reg.path, RegistryFailureArm.UNKNOWN)
            ),
            as_json=as_json,
            code=1,
        )
        return
    _emit(
        {
            "count": len(entries),
            "projects": [_listed_project(pid, entry) for pid, entry in sorted(entries.items())],
            "unreadable": list(unreadable),
            **(
                {
                    "remedy": (
                        "Remove them with `theurian project unregister <id>`. Until then, "
                        "commands that resolve a project from the current directory refuse "
                        "rather than guess."
                    )
                }
                if unreadable
                else {}
            ),
        },
        as_json=as_json,
    )


def _pointer_failure_fields(failure: TheurianError | None) -> dict[str, str]:
    """Why the state pointer could not be read and what cures it, or nothing.

    The shape :meth:`_RegistryRead.failure_fields` uses, for the other file this
    command reads. Kept as a function rather than a second dataclass because the
    pointer read has no equivalent of :meth:`_RegistryRead.holds_root` -- there
    is one value to lose and no membership question to answer about it.
    """
    if failure is None:
        return {}
    return {
        "reason": str(failure),
        "remedy": _context_remedy(failure, default=ACTIVE_POINTER_REMEDY),
    }


def _state_built_failure_fields(failure: TheurianError | None) -> dict[str, str]:
    """Why ``stateBuilt`` is ``null`` and what clears it, or nothing.

    Its own two keys rather than the pointer's ``reason``/``remedy``, because the
    two failures are independent and either can happen without the other -- and
    sharing one pair meant the loser's text was published nowhere. Named for the
    field they explain, so a reader does not have to know which of several
    "cannot know"s a bare ``reason`` was about.
    """
    if failure is None:
        return {}
    return {"stateBuiltReason": str(failure), "stateBuiltRemedy": failure.remedy}


def _state_database_is_built(
    database: Path, *, rerun: str
) -> tuple[bool | None, TheurianError | None]:
    """Whether the state database is on disk, or ``None`` when the OS would not say.

    Returns the answer and, when there is none, the failure to publish beside it.

    On CPython 3.13 ``Path.exists()`` swallowed only ``{ENOENT, EBADF, ENOTDIR,
    ELOOP}`` (measured) and re-raised everything else, so a ``.theurian/state``
    at mode ``000`` reached ``project status`` as a ``PermissionError`` from
    inside its payload literal (#389, measured at ``75fe9b4f``: exit 1, zero
    bytes on stdout); 3.14's swallows every ``OSError`` and published
    ``stateBuilt: false`` (#1042). The probe is
    :func:`~theurian.security.existence.exists`, and its failure is converted
    rather than swallowed into ``False``: this command's contract is to report
    what it can and name what it could not, and "no built state" is a claim
    whose cure -- `theurian migrate apply` -- cannot run in the condition that
    produced it either.

    **Two of the errnos that reach here have opposite cures**, which is why the
    remedy is chosen rather than fixed. ``EACCES`` is a mode on some directory
    above the file, and the cure is the ``chmod``;
    :data:`ACTIVE_POINTER_REMEDY`'s "delete the pointer" is not something the
    operator can do through an unreadable parent either, which is why that text
    is not borrowed. ``ENAMETOOLONG`` is a checkout whose path is simply too deep
    -- reachable with the state directory perfectly readable, which is how the
    limb is driven -- and `chmod` cures nothing there. Publishing one cure for
    both is the "a remedy that names a non-cause" defect this project has shipped
    three times. ``ELOOP`` has a third cure, and anything else takes
    :func:`_state_probe_remedy`'s fallback.
    """
    try:
        return exists(database), None
    except OSError as exc:
        return None, ProjectError(
            f"Whether {database.name} exists could not be established: "
            f"{exc.strerror or type(exc).__name__}.",
            remedy=_state_probe_remedy(database, exc, rerun=rerun),
        )


def _state_probe_remedy(database: Path, exc: OSError, *, rerun: str) -> str:
    """The cure for the errno that actually stopped the probe.

    Keyed on ``errno`` rather than on the message, for the reason
    :func:`~theurian.security.no_follow.is_a_symbolic_link_refusal` records: the
    kernel's answer for *this* call is the only thing that is not a guess. The
    fallback names neither cure and says what is known instead -- a wrong cure
    costs a reader more than an honest "the OS refused, here is its reason".
    """
    if exc.errno == errno.ENAMETOOLONG:
        return (
            "Move this repository to a shorter path -- the state database's full path "
            "is past the limit the operating system accepts -- then run "
            f"`theurian {rerun}` again."
        )
    if exc.errno == errno.EACCES:
        return (
            f"Make {database.parent} readable -- `chmod u+rx` on it and every directory "
            f"above it -- then run `theurian {rerun}` again."
        )
    if exc.errno == errno.ELOOP:
        return (
            f"The path to {database} runs through a symbolic-link loop, or a chain longer "
            f"than the operating system follows. Find the link with `ls -la` along that "
            f"path and repoint or remove it -- removing a link deletes no file -- then run "
            f"`theurian {rerun}` again."
        )
    return (
        f"Inspect {database.parent} and the directories above it: the operating system "
        f"refused the question rather than answering it. Then run `theurian {rerun}` again."
    )


#: The invocation the appended sentence's "the re-registration above" points at.
#: Restated rather than imported from
#: :mod:`theurian.application.project_service`, whose
#: ``_HOW_TO_RECOVER_FROM_THE_DELETION`` spells it: a private constant read
#: across a layer boundary would make the pointer relax silently with the cure it
#: points at, and what has to hold here is that *this* payload's sentence has an
#: antecedent.
_THE_RE_REGISTRATION_INVOCATION: Final = "re-register each project with"


#: What ``project status`` publishes as ``remedy`` for a resolution failure that
#: describes neither itself nor its type -- :func:`_context_remedy`'s ``default``
#: on the one branch of this command that answers at exit 0.
#:
#: Deliberately names no artefact, and it is the only :func:`_context_remedy`
#: ``default`` in this module that names none. Each of the others knows what its
#: call site was reaching for -- the state pointer, the ``.theurian`` layout, the
#: ``.gitignore`` block, the registry, a Git working tree, a project id, an
#: initialised project -- and says so. Read them rather than trusting that list::
#:
#:     grep -n 'default=' packages/theurian-core/src/theurian/cli/commands.py
#:
#: which answers 14 lines: those twelve ``default`` arguments, one unrelated
#: serialiser argument at the top of this module, and this note's own copy of the
#: command -- a prose self-hit, which is why the total is stated here rather than
#: left to be inferred from the twelve.
#:
#: :func:`_unresolved_status` knows only that ``resolve_context`` refused, and
#: that one call reaches the working tree, the registry, every migration under
#: ``.theurian/migrations`` and the installed schemas alike. Naming one of them
#: here would be a remedy naming a non-cause for every arrival but the one it was
#: written for -- the defect #481, #520 and #525 each shipped. ``reason`` is the
#: field that does say which artefact it was, it is published in the same
#: payload, and pointing at it is the one instruction this branch can give that
#: is true of every arrival.
_UNRESOLVED_STATUS_REMEDY: Final = (
    "Fix the failure `reason` names, then run `theurian project status` again."
)


def _registry_cure_in_repair_order(remedy: str) -> str:
    """The registry cure, plus the order the rest of this payload has to be fixed in.

    **The compound payload's only actionable instruction was a destructive one
    whose recovery is blocked.** ``project status`` on a repository with both a
    broken migration and an unreadable registry publishes the migration's failure
    as ``reason`` and the registry's cure as ``registryRemedy``; where that
    migration raised without a ``remedy`` of its own, that cure was the *only*
    instruction in the payload -- and it is the destructive one. Followed
    verbatim it unregisters every project on the machine, and then the
    ``theurian project register`` it ends with refuses at exit 1:
    ``_resolve_or_refuse`` calls the same ``resolve_context`` that has already
    failed on the migration named in the same payload. Measured against the real
    CLI in that state, ``register`` answered exit 1 with the migration's own
    error. The reader was left with the loss and without the recovery.

    Issue #384 closed the *silence* half of that: :func:`_unresolved_status`
    now answers ``remedy`` through :func:`_context_remedy`, so the malformed
    migration above publishes "Fix the migration file, then retry." beside the
    registry's cure and the payload no longer carries one instruction where it
    owed two. The ordering this function appends is what remains, and it matters
    more rather than less now that there are two instructions to order --
    ``test_the_compound_payload_keeps_the_migrations_cure_apart_from_the_registrys``
    is the pin that they stay distinguishable.

    **Appended at the emit site, not inside the cure.** ``project list`` renders
    the same cure with no ``reason`` beside it -- there is one failure there and
    it is the registry's -- so a sentence pointing at that key belongs to the
    payload that publishes the key, not to the text every surface shares.

    **Appended unconditionally, and every claim it makes is conditional.** The
    append is not gated on whether the resolution failure happens to be the
    registry's, because a gate would have to re-derive which arm this is from two
    independently read exceptions -- the kind of seam-side condition PR #596
    spent four faces learning not to write. What the sentence *says* is gated
    instead, inside its own grammar: the refusal clause sits under "if ``reason``
    names a different failure", because in the registry-only arm there is no such
    failure and ``theurian project register`` does not refuse -- deleting the
    registry there leaves nothing in its way. Until this rewrite the clause's
    second half stood outside that condition and said ``register`` refuses "while
    this repository's project cannot be resolved", which in that arm was a
    warning against the cure's own last step: driven through the real CLI on an
    unparsable registry with healthy migrations, following the cure -- ``rm
    projects.json``, then ``theurian project register`` -- exited 0. In the
    compound arm, where a malformed migration is ``reason``, the same
    ``register`` exited 1 naming that migration.

    Raises:
        ValueError: If ``remedy`` does not carry the re-registration invocation,
            since "the re-registration above" would then point at nothing. The
            population that can reach here is not fixed -- ``_context_remedy``
            returns whatever cure the failing error carries -- so a registry
            error added later with a cure of its own is caught here rather than
            publishing a sentence about an instruction the payload never gave.
    """
    if _THE_RE_REGISTRATION_INVOCATION not in remedy:
        raise ValueError(
            f"the registry cure this sentence is appended to no longer carries "
            f"{_THE_RE_REGISTRATION_INVOCATION!r}, so 'the re-registration above' points at "
            f"nothing. Either keep the invocation in `registry_deletion_remedy`, or stop "
            f"appending this sentence to a cure that does not offer one. Got: {remedy!r}"
        )
    return (
        f"{remedy} If `reason` names a different failure, fix that one first -- while it "
        f"stands, `theurian project register` fails on it too, so the re-registration above "
        f"cannot run."
    )


def _unresolved_status(exc: TheurianError) -> dict[str, Any]:
    """``project status`` for a repository whose project could not be resolved.

    Exit 0 is kept deliberately: unlike every other command here, ``status``
    answers for repositories that are not yet a project at all, and "not
    registered" -- including "not inside a Git repository" -- is a legitimate
    status rather than a command failure. Switching to the ``{error, remedy}`` /
    non-zero contract the other commands use would make a routine "you haven't set
    this up" status look like a crash.

    **Two escape reasons are diverted away from here before it is reached, and are
    not "any reason".** ``project_status`` grades ``ProjectPathEscapeError`` (an
    escaping ``.theurian``) and ``PathEscapeError`` (the loader over an escaping
    ``.theurian/migrations``) at ``EXIT_STATE_ERROR`` in their own arms, because a
    doctored clone is not a repository "not set up yet" -- it is a knowledge-state
    problem the user must repair (#550). So the exception this function receives is
    a genuine "nothing resolved here", never a containment escape.

    But an ambiguous registry is not a routine "nothing here yet": it is a
    problem only the user can fix, and ``exc.remedy`` is the only place
    the ``project unregister`` invocations that fix it are named. Dropping it
    left the command a confused user reaches for *first* reporting a problem with
    no way out. Exit code stays 0; the remedy travels into the payload instead,
    where both a human reading the rendered output and a script reading JSON can
    find it.

    **``remedy`` is always published, and through :func:`_context_remedy`
    rather than from a rule spelled here.** This function answered that question
    itself twice, and each of its own rules turned out narrower than that
    one. It began as ``isinstance(exc, ProjectError) and exc.remedy`` -- this
    function's private copy of the enumeration ``_context_remedy`` was rewritten
    to stop needing, missed when that refactor landed because this handler
    belongs to a *third*, separate caller of ``resolve_context`` and decided the
    remedy itself instead of asking that function. So
    ``MigrationsDirectoryUnreadableError`` and its siblings reached this payload
    with ``reason`` and no ``remedy`` (issue #205).

    A bare ``if exc.remedy:`` fixed that arrival and left the next one: an
    exception describing *nothing* still got silence, and a malformed migration
    -- the ordinary case -- is exactly that exception. ``migrate status`` grades
    the same ``MigrationError`` through ``_require_project``, which spells
    ``exc.remedy or "Fix the migration file, then retry."``, so one repository
    state answered by two commands gave two different amounts of help and the
    command a confused user reaches for *first* gave less (issue #384).
    ``test_status_and_migrate_status_publish_one_cure_for_one_broken_migration``
    is the pin: it asserts the parity by invoking both commands, never by
    transcribing either sentence, so the two spellings of that cure cannot drift
    apart without going RED.

    :data:`_UNRESOLVED_STATUS_REMEDY` answers for what is left: an arrival
    carrying no ``remedy`` that is neither of ``_context_remedy``'s two named
    types. That it names no artefact is the decision rather than a hole, and its
    own note beside the constant records why this branch is the one that cannot
    name one.

    ``statePointerCorrupt`` and ``indexStale`` are deliberately absent here
    rather than ``false``. Nothing on this branch has resolved a project, so no
    state pointer was read and no state hash was computed, and emitting either
    field would answer a question this branch never asked -- the same reason
    ``registered`` refuses to be ``False`` above. ``indexStale: false`` was
    published from Milestone 1 (introduced in ``5513d84``, 2026-08-02) until
    ``2789ef9``, in every core release up to and including 0.1.0.dev11, and it
    said "your index is up to date" about a directory Theurian had not looked
    at. The two spellings are not interchangeable here, because ``null`` is this
    payload's "asked, and the answer is unknowable" (``registered`` on a
    registry nobody can read) and absence is "never asked".

    ``registryReason`` and ``registryRemedy`` follow that same rule: absent
    unless this branch's own registry read failed, because there is otherwise no
    registry failure to describe. They are **additive** -- ``reason`` stays the
    resolution failure's, which is still true and is still what ``migrate
    validate`` will report. What was wrong was that it was the only thing said:
    ``resolve_context`` loads and validates the migrations before it asks the
    registry which project this root is, so a broken migration raises first and
    this payload paired a ``registered: null`` with migration prose, naming the
    file the null actually came from nowhere (issue #381).

    ``registryRemedy`` is published through
    :func:`_registry_cure_in_repair_order` rather than verbatim, because being
    additive is not enough on its own: two cures in one payload need an order,
    and this one's is not the order a reader takes them in. That function records
    what following the destructive one first actually costs. Where ``remedy``
    carries the same cure -- the registry-only arm, where the resolution failure
    *is* the registry's -- it is published through it too, so the two keys stay
    the one sentence they are pinned to be.

    That equality is what carries them together, so when it does not hold the
    payload can carry two different cures for one file: the registry read inside
    ``resolve_context`` and the read below are a window apart, and a registry
    that changes in between reaches ``remedy`` on the arm the first read met,
    without the ordering sentence, while ``registryRemedy`` carries the arm the
    second met, with it. Recorded rather than repaired -- each key is honest
    about its own read, which is the same answer ``registryReason`` gives for the
    same race, and copying one over the other would attach a cure to a failure it
    was not written for.

    Published **inside a Git working tree only**, for the same reason
    ``registered`` is decided there: outside one that answer is the literal
    ``False`` below, which no registry could contradict, so a
    delete-the-registry cure printed there would be attached to an answer that
    does not depend on it. ``theurian project list`` is the surface that reports
    the file.
    """
    payload: dict[str, Any] = {
        "registered": False,
        "reason": str(exc),
        "remedy": _context_remedy(exc, default=_UNRESOLVED_STATUS_REMEDY),
    }

    # `resolve_context` never got as far as asking the registry whether this root
    # is registered -- for any reason, a broken migration included -- so the
    # question is put to the registry directly, keyed by root because there is no
    # id to key it by. Asking "is anything registered at all?" instead was issue
    # #226: a readable registry holding this very root answered `False`, so a
    # `chmod 000 .theurian/migrations` deregistered the project as far as this
    # payload was concerned, while `theurian project list` went on listing it.
    #
    # `find_git_root` is checked apart from the registry so a plain "not inside a
    # Git repository" -- which has nothing to do with the registry -- keeps its
    # honest `False` rather than being dragged into an ambiguity that could not
    # possibly be about it. That directory is not a project whatever the registry
    # says, and `theurian project list` is the surface that reports the file.
    read = _read_registry()
    root = find_git_root(Path.cwd())
    if root is not None:
        payload["registered"] = read.holds_root(root)
        # Under their own names, in the same arm and for the same reason as the
        # answer they explain: `registered` above degrades to `None` on this
        # read's failure, and this payload used to name that file nowhere
        # (#381). Keyed on the failure rather than on the null -- the other
        # cause is a file that parsed and holds one entry `unreadable` names.
        registry_fields = read.failure_fields(
            reason_key="registryReason", remedy_key="registryRemedy"
        )
        if registry_fields:
            ordered = _registry_cure_in_repair_order(registry_fields["registryRemedy"])
            # The duplication is this payload's contract: where resolution failed
            # on this same file, both keys publish *one* cure, and the equality is
            # pinned. One of them silently gaining the ordering sentence would put
            # two subtly different sentences about the same file in one payload --
            # so the keys move together or not at all.
            #
            # A subscript rather than `.get` since #384: `remedy` is set
            # unconditionally above, and the gate's whole job is to tell the arm
            # where the two keys carry one cure from the arm where they carry
            # two. `_context_remedy`'s answer for a bare migration failure is
            # not this file's cure, so the compound arm takes the `else` and the
            # migration keeps the sentence it was given -- which is the
            # not-clobber direction
            # `test_the_compound_payload_keeps_the_migrations_cure_apart_from_the_registrys`
            # drives.
            if payload["remedy"] == registry_fields["registryRemedy"]:
                payload["remedy"] = ordered
            registry_fields = {**registry_fields, "registryRemedy": ordered}
        payload.update(registry_fields)
    # Stays a list even when the file did not parse, because a caller that
    # iterates it must not have to branch first. Inside a working tree, that the
    # set of ids is *unknown* rather than empty is then carried by `registered:
    # None`, and the refusal itself by the pair above -- and both only inside
    # one: the branch short-circuits outside a tree, so a corrupt registry there
    # publishes an empty `unreadable` beside a literal `registered: false` and
    # nothing in this payload says the file could not be read. That combination
    # is honest about the directory (no entry could be about it) and silent about
    # the file, and `theurian project list` is the surface that reports the file.
    payload["unreadable"] = list(read.unreadable)
    return payload


@project_app.command("status")
def project_status(as_json: JsonOption = False) -> None:
    """Report registration, state hash, and index freshness for this repository."""
    try:
        context = resolve_context()
    # A refusal, not a degradation, and these two arms tell them apart at the
    # *resolve* -- the same distinction the two handlers below draw at the pointer
    # and at the state database. `_unresolved_status` degrades to exit 0 because
    # "this directory is not a project" is an ordinary answer for a command that
    # runs anywhere; a `.theurian` a clone delivered as a link out of the tree is
    # not that. Measured at `8372cc8c`, this command answered exit 0 with
    # `registered: true` over exactly that plant, while the identical link one
    # level deeper at `.theurian/state` answered 4 (#550).
    #
    # Two escape types, one grade. `ProjectPathEscapeError` is `ProjectPaths.of`
    # refusing an escaping `.theurian`; `PathEscapeError` is the migration loader
    # refusing an escaping `.theurian/migrations`, honest `.theurian` and all
    # (#233). The second reached this command through the generic branch below at
    # exit 0 until this arm -- `project register` and `init` answered it 1 the same
    # way, and `_require_project` answered it 4 -- so both are graded here exactly
    # as `_require_project` grades them, kept identical by
    # `test_every_cli_resolver_grades_the_same_escape_types`. Reporting a
    # registered project on the strength of a layout that is not in the working
    # tree is a claim, and no partial answer about a tree in that condition is
    # worth publishing.
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        return
    except PathEscapeError as exc:
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        return
    except TheurianError as exc:
        _emit(_unresolved_status(exc), as_json=as_json)
        return

    # Read once, through the reader that cannot raise. Reaching here means the
    # registry parsed a moment ago -- `resolve_context` asked it which project
    # this root is -- but "a moment ago" is not "now": the file lives in the
    # user's home directory, another `theurian` process shares it, and a hand
    # edit lands between the two reads. A raise at that point would cost this
    # command its whole payload for a file it only consults for one field.
    read = _read_registry()

    # The pointer gets the same treatment for the same reason, and it needs it
    # more: this command reads it on every run, not only in a race, and an
    # unreadable one used to end the whole command in a traceback with an empty
    # stdout. `_read_active` is not usable here -- it exits, and this command
    # answers at exit 0 even for a directory that is not a project at all.
    #
    # A pointer that resolves *outside* the working tree is the arrival this
    # must not degrade about, and telling it apart is what the exception's type
    # is for (#525). "Unreadable" here means derived state to delete, and
    # `statePointerCorrupt` is the field that says so; a `.theurian/state/` a
    # clone doctored past ADR-0004's ignore is the condition `database_for`'s
    # handler below already refuses to answer partially about, met a few lines
    # earlier through a different helper. Publishing a full payload with
    # `statePointerCorrupt: true` for it -- exit 0, the shape measured at
    # `491bded6` -- sends the reader to delete a file whose real problem is the
    # link above it, and reports a project as healthy enough to describe.
    pointer_failure: TheurianError | None = None
    active: ActiveState | None = None
    try:
        active = read_active_state(context.paths)
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        return
    except TheurianError as exc:
        pointer_failure = exc

    # The one place outside `_require_project` that asks where the state
    # database is, and so the one place its containment refusal has to be graded
    # separately (#483). This command does not go through `_require_project` at
    # all -- it answers at exit 0 for a directory that is not a project -- so the
    # fix there could not reach it, and it published the same Rich traceback with
    # an empty stdout.
    #
    # A refusal, not a degradation, and that is the difference from
    # `pointer_failure` above. An unreadable pointer costs this payload one
    # field, so the command answers with the rest and says which field is
    # missing. A state-database path that resolves outside the project root is
    # `.theurian/state/` doctored past ADR-0004's ignore, and no partial answer
    # about a project in that condition is worth publishing: it takes
    # `_require_project`'s grading for the same exception, `EXIT_STATE_ERROR`
    # with the error's own remedy.
    try:
        database = context.paths.database_for(context.state_hash)
    except TheurianError as exc:
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        return

    # The index's own verdict, from the one function `theurian index status`
    # publishes it from (issue #100). It used to be computed here, from the
    # *canonical* pointer -- `active is None or active.state_hash !=
    # context.state_hash` -- which asks whether `migrate apply` is up to date and
    # never opened the index pointer at all. That old question is not lost: it is
    # `activeStateHash` against `stateHash`, both still published below.
    #
    # Hoisted out of the payload so its own containment refusal can be graded:
    # `index_staleness` resolves `active_index_pointer`, the third `.theurian/
    # state/` leaf this command reaches, and inside a dict literal there was
    # nowhere to catch it -- so it escaped as a Rich traceback with an empty
    # machine channel, the CP-2 shape the two handlers above exist to avoid
    # (#525).
    try:
        index_stale = index_staleness(
            context.paths,
            project_id=context.project_id.value,
            current_state_hash=str(context.state_hash),
        ).stale
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        return

    # Hoisted for the reason `index_stale` above it was, and met the same way:
    # CPython 3.13's `Path.exists()` re-raised `EACCES` rather than answering
    # "not there", as the existence probe does on every version, so a
    # `.theurian/state` at mode 000 raised `PermissionError` from inside the
    # payload literal below -- exit 1, zero bytes on stdout, measured at
    # `75fe9b4f` (#389's third face). This is the one probe of the three that
    # `read_active_state`'s own fix does not cover: it stats the database, not
    # the pointer.
    state_built, probe_failure = _state_database_is_built(database, rerun="project status")

    _emit(
        {
            "projectId": context.project_id.value,
            "root": str(context.paths.root),
            # Keyed by the root published on the line above, never by the id
            # beside it: `context.project_id` is `resolve_context`'s *proposal*,
            # and for an unregistered repository that proposal is the directory
            # name. Two teams checking out `api` made this field report
            # `team-one`'s registration as `team-two`'s -- `true` for a root no
            # entry names, while `project list`, `project register` and `setup`
            # all answered by root and said unregistered (issue #226).
            #
            # `None` is this command's "cannot know", and both branches now get
            # it from `holds_root` rather than each deciding for itself -- which
            # is how the resolved one came to answer `False` where the unresolved
            # one answered `None` for the same file.
            "registered": read.holds_root(context.paths.root),
            "initialized": context.paths.knowledge_dir.is_dir(),
            "stateHash": str(context.state_hash),
            "activeStateHash": None if active is None else str(active.state_hash),
            # `None` is "cannot know", the spelling `registered` above already
            # uses for the file it could not read. `False` would be a claim --
            # "this project has no built state" -- about a question the probe
            # was refused an answer to, and its cure (`migrate apply`) is one
            # that cannot run either.
            "stateBuilt": state_built,
            "indexStale": index_stale,
            # `activeStateHash: null` alone cannot say which of two things
            # happened, and the two have opposite cures: `migrate apply` for a
            # project that has never been applied, and *delete this file, then*
            # apply for one whose pointer is corrupt. That is exactly the pair
            # `ActiveIndexPointer` was split to distinguish for the index
            # pointer, and `index status` publishes it as `indexPointerCorrupt`;
            # this is the same statement about the file beside it, under a name
            # that matches. Always present, `false` included.
            "statePointerCorrupt": pointer_failure is not None,
            "migrationCount": len(context.loaded.migration_set),
            "headCommit": current_commit(context.paths.root),
            "schemaVersion": SCHEMA_VERSION,
            "engineVersion": MIGRATION_ENGINE_VERSION,
            # Always present, empty list included (`project list`'s model):
            # entries elsewhere in the registry that could not be read. Not
            # merely a race: `ids_for_root` refuses a *rootless* entry and lets
            # an unusable key over some other directory's `rootPath` through, so
            # a resolved payload meets that second kind deterministically --
            # `holds_root`'s own docstring records the commit body that claimed
            # otherwise. Which is why the pair below is a producer and not a
            # comment about a window.
            "unreadable": list(read.unreadable),
            # `reason`/`remedy` is this command's one vocabulary for "why part of
            # this answer is missing", and four producers speak it:
            # `_unresolved_status` on this command's other branch, and here
            # `_pointer_failure_fields`, `failure_fields` and
            # `unreadable_entry_fields` -- three of the four `**` merges below,
            # the fourth publishing under its own `stateBuilt*` keys for the
            # reason its own note gives. (PR #626 round one: this sentence
            # enumerated two of the four, which is how the collision recorded at
            # the last merge below stayed unremarked.)
            #
            # Two files can be unreadable at once, so the pair is filled by the
            # pointer first and the registry second,
            # and the registry wins: `registered` degrades to `None` when the
            # registry fails, and `failure_fields` exists precisely because a
            # "cannot know" with no reason beside it is unactionable. Nothing is
            # lost when it wins -- `statePointerCorrupt` above carries the
            # pointer failure whatever happens, and its cure is a fixed string
            # both this command and `theurian index status` print.
            # The probe publishes under **its own keys**, never by borrowing the
            # pointer's (round one, code review M-3 / adversarial M-2). Folding
            # it into `reason`/`remedy` meant its text was published only when
            # the pointer read had *not* failed -- and under the mode plant the
            # pointer always fails first, so the probe's own strings reached no
            # payload the suite produced, and two mutations rewriting them
            # survived. They are reachable: a project root long enough that the
            # database path passes `PATH_MAX`, with the state directory readable
            # and no pointer written yet.
            **_state_built_failure_fields(probe_failure),
            **_pointer_failure_fields(pointer_failure),
            # `reason`/`remedy` here, `registryReason`/`registryRemedy` on the
            # unresolved branch: on this one the registry is the only file whose
            # failure can reach the shared pair, and there it is not.
            **read.failure_fields(reason_key="reason", remedy_key="remedy"),
            # The registry's *other* way of withholding `registered`, and it
            # takes the pair for the same reason the line above does: the null
            # it explains is this payload's, and a "cannot know" with no reason
            # beside it is unactionable (#384). Mutually exclusive with that
            # line rather than ordered after it -- `unreadable_entry_fields`
            # renders only where the read carried no failure at all.
            #
            # **The producer it does order against is `_pointer_failure_fields`
            # above, and this one wins** by merging last (PR #626 round one). A
            # corrupt `active.json` and a hand-edited registry entry are
            # independent states of two different files, so both fire at once,
            # and in that payload the pointer's own `reason`/`remedy` is
            # overwritten and published nowhere -- `statePointerCorrupt: true`
            # is all that survives of it. That is the #622 collision gaining a
            # member rather than a new defect: before this producer existed the
            # payload carried no text for the entry at all, so the same two
            # failures left the *entry* unexplained -- the mirror of what is
            # lost now. The namespacing cure is #622's; what this change owes is
            # that the double state stops being unpinned, so the suite plants
            # both failures together and asserts which of the two texts the pair
            # carries.
            **read.unreadable_entry_fields(),
        },
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# migrate
# ---------------------------------------------------------------------------


@migrate_app.command("status")
def migrate_status(as_json: JsonOption = False) -> None:
    """Report applied and pending migrations.

    Unlike `migrate validate` and `migrate apply`, this command never refuses on
    a *statically decidable* rule (issue #63's MEDIUM-3): its contract is
    observation, so a set `validate`/`apply` would refuse is still reported in
    full, with `refusedIds` naming the migrations they refuse. Both such rules
    feed it -- a revision naming a tenant or ACL group nothing can enforce (issue
    #63), and two revisions backing one body file (issue #210) -- so neither
    property goes invisible on the one consumer that keeps going.

    The FR-K5 tamper guards are the exception, and deliberately so: an applied
    migration that was edited or deleted (issue #116) is detected by
    `_verify_history` inside :func:`_require_project`, *before* this body runs, so
    `status` exits non-zero there too. Tamper-evidence is not an observation to
    report past -- a history the store cannot vouch for is not a set whose
    `applied`/`pending` counts mean anything.
    """
    context, database = _require_project(as_json)
    refused_ids = _refused_migration_ids(context.loaded.migration_set)

    state_built, probe_failure = _state_database_is_built(database, rerun="migrate status")
    if probe_failure is not None:
        _fail(
            str(probe_failure),
            remedy=probe_failure.remedy,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    if not state_built:
        _emit(
            {
                "stateHash": str(context.state_hash),
                "stateBuilt": False,
                "total": len(context.loaded.migration_set),
                "applied": 0,
                "pending": len(context.loaded.migration_set),
                "pendingIds": [str(m.migration_id) for m in context.loaded.migration_set],
                "refusedIds": refused_ids,
            },
            as_json=as_json,
        )
        return

    # The `try` wraps `write_transaction` itself, not merely the body of the
    # `with`. Opening a connection interprets the file -- `_prepare` runs the
    # PRAGMA loop and `int()`s `schema_metadata.schema_version` -- so a guard
    # around the body alone, which is what stood here, could not see the failure
    # that arrives first.
    try:
        with write_transaction(database, context.paths.write_lock) as connection:
            writer = SqliteWriter(connection)
            engine = MigrationEngine(context.clock, context.loaded.content_by_hash)
            plan = engine.plan(writer, context.project_id, context.loaded.migration_set)
    except MigrationChecksumMismatchError as exc:
        _fail(
            str(exc),
            remedy=(
                "Restore the original migration file, or write a new migration. "
                "Never edit an applied migration, and never 'fix' the recorded checksum."
            ),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    except TheurianError as exc:
        _fail(str(exc), remedy=_state_remedy(exc), as_json=as_json, code=EXIT_STATE_ERROR)
        return
    except (OSError, sqlite3.Error) as exc:
        # The backstop `migrate apply`'s section A has carried since #478 and
        # this command did not (#484). `_prepare` converts what it can, but it
        # only runs once `sqlite3.connect` has *returned* -- a fault opening the
        # file at all is a bare `sqlite3.OperationalError` or `OSError`, neither
        # of which is a `TheurianError`, so it escaped `--json` as a Rich
        # traceback carrying absolute source paths with nothing on the machine
        # channel. Measured with a directory planted at the state-database path,
        # which is the artefact an ADR-0004 doctored `.theurian/state/` delivers.
        #
        # Nothing is cleaned up here, unlike section A: this command creates no
        # database and never owns the file it failed to open.
        _fail(
            str(exc),
            remedy=_STATE_DATABASE_FAULT_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return

    _emit(
        {
            "stateHash": str(context.state_hash),
            "stateBuilt": True,
            "total": plan.total,
            "applied": len(plan.already_applied),
            "pending": len(plan.pending),
            "pendingIds": [str(m.migration_id) for m in plan.pending],
            "refusedIds": refused_ids,
        },
        as_json=as_json,
    )


@migrate_app.command("validate")
def migrate_validate(as_json: JsonOption = False) -> None:
    """Parse, schema-check, and order every migration without applying anything.

    Loading has already happened by the time this runs, so reaching here means
    the set parses, validates, resolves its content files inside the project
    root, and has a valid application order.

    It replays the whole set into a throwaway database for `permissiveMoves`,
    a report and never a refusal: outside `reorders`, one row per `upsertRevision` that
    loosened an item's `status` or `sensitivity`, on an item its migration left
    looser at its end than at its start. `undoes` names the migration that last
    changed whether the item may surface (`status`) or its class (`sensitivity`)
    before that migration; `kind` is `undoes` when that change tightened the
    field, whatever operation made it, and `lowers` otherwise. `kind` is
    `reorders`, for any write, when the largest id to have written the field
    before the migration is larger than its own and the migration took the field
    from at or above that id's level (whether the item may surface, or its class) to below
    it; `undoes` names that id, and the row replaces the migration's upsert row for the field.
    Neither `valid` nor the exit code depends on that replay; when it fails,
    the report says why instead (`permissiveMovesUnavailable` under `--json`).

    Also calls :func:`refuse_unenforceable_scope` directly, on the same
    `MigrationSet` `migrate apply` would see -- `MigrationEngine.apply` calls
    the identical function internally. A document that names a tenant or ACL
    group nothing can yet enforce (issue #63) is refused by both commands or
    neither, *for this one statically decidable rule*. That is not a general
    guarantee that validate cannot pass a document apply will reject: it still
    cannot see every invariant domain construction enforces -- INV-8's
    source-anchor requirement is one. The sample project now satisfies that
    invariant; custom migrations without anchors can still validate and then be
    rejected by `migrate apply` (issue #36).

    Published ``unpinnedRevisions`` until ADR-0027, warning about a revision
    that declared no ``contentSha256``. The pin is schema-required now, so the
    list was empty for every input that got this far -- and a permanently empty
    published field claims its condition is still reachable. The absence is a
    schema error at load instead, which is a refusal rather than a warning.
    """
    context, _ = _require_project(as_json)

    _refuse_a_set_a_static_guard_rejects(context, as_json=as_json)

    _emit(
        {
            "valid": True,
            "migrationCount": len(context.loaded.migration_set),
            "contentFileCount": len(context.loaded.content_checksums),
            "stateHash": str(context.state_hash),
            "applicationOrder": [str(m.migration_id) for m in context.loaded.migration_set],
            **_permissive_move_fields(context, as_json=as_json),
        },
        as_json=as_json,
    )


def _permissive_move_fields(context: CommandContext, *, as_json: bool) -> dict[str, object]:
    """The whole set's permissive-move report, from a throwaway replay (GHSA-v2qg-23fc-7fqp)."""
    # Measured on the advisory branch, 2026-10-02, against the same branch before the
    # report existed: wall clock of `python -m theurian.cli.main migrate validate
    # --json` over 1,000 single-item migrations, load average 5-10, median of 3
    # interleaved runs: 7.71 s -> 8.39 s.
    report = permissive_moves_in(
        context.loaded, paths=context.paths, project_id=context.project_id, clock=context.clock
    )
    if report.moves is not None:
        return {"permissiveMoves": permissive_move_rows(report.moves, as_json=as_json)}
    if as_json:
        return {"permissiveMoves": None, "permissiveMovesUnavailable": report.unavailable}
    return {"permissiveMoves": f"report unavailable: {report.unavailable}"}


#: The remedy for a residual fault reaching one of the two backstops inside
#: `migrate apply`'s single critical section (issue #468 round two): section
#: A's `(OSError, sqlite3.Error)` around `create_database`, and section B's
#: `OSError` around `record_state`/`write_active_state`. Both sections are
#: inside one continuous `WriteLock` hold spanning creation through publish,
#: so the process-level race #468 measured is closed at the source and
#: neither backstop is reachable through that race any more; each is what
#: turns an UNRELATED fault -- a filesystem problem, or the advisory lock's
#: own documented NFS caveat (ADR-0018 Negative consequence) -- into the same
#: `_fail` envelope every other command failure gets, rather than a raw
#: traceback. Never leads with lock-contention advice: a lock *timeout* is
#: `WriteLockTimeoutError`, caught by the outer `except TheurianError`
#: wrapping the whole critical section (below), and cannot reach either of
#: these two backstops.
_LOCKED_WRITE_FAULT_REMEDY = (
    "Check that `.theurian/state/` is writable and on a supported filesystem (not NFS; "
    "ADR-0018), then retry `theurian migrate apply`."
)


#: Cure for an ``ELOOP`` met at a path in section B that is **not** the pointer's
#: temporary -- today, ``<data_dir>/provenance.json.tmp``.
#:
#: Two things the pointer's cure says are false here, and saying either would send
#: the reader somewhere wrong (round two, H-D, measured):
#:
#: * **No refusal happened.** ``BuildProvenance._write`` is a bare
#:   ``Path.write_text``; nothing on that path declines a link. A *non-loop* link
#:   there is followed at exit 0 and the victim outside the data directory is
#:   overwritten -- measured 2026-09-05. What ends the command here is the link
#:   being a loop, which the kernel refuses on its own account.
#: * **No repository is involved.** ``<data_dir>`` is per-user and created 0700 by
#:   Theurian itself, so "a repository that carries one has committed it past that
#:   ignore" describes a delivery route that cannot reach this path.
#:
#: What is true and useful: the file is derived, deleting it costs nothing, and
#: something with write access to a 0700 directory put a link there.
_UNGUARDED_LINK_REMEDY: Final = (
    "Delete {path} and run `theurian migrate apply` again -- it is a working file "
    "Theurian recreates, so nothing is lost. It sits in your per-user data directory, "
    "which Theurian creates at 0700, so check what has write access there: Theurian "
    "did not put a symbolic link at that name."
)


def _unguarded_link_fault(path: Path) -> str:
    """What to publish for a link at a section-B path Theurian does not guard.

    Deliberately **not** :func:`_symbolic_link_write_refusal`, whose sentence ends
    "so Theurian refused rather than touching that file". That is true of the
    pointer's temporary, which is opened ``O_NOFOLLOW``; it is false here, and
    publishing it would tell an operator a guard exists where none does -- the
    product asserting something about its own security behaviour that is not so
    (round two, H-D).

    Says what actually happened instead: the write could not complete, and the
    path is a symbolic link. The leaf and not the absolute path, following the two
    payloads that withhold them on purpose; the remedy beside it carries the full
    path.
    """
    return (
        f"{path.name} is a symbolic link, and the write to it could not complete. "
        f"Theurian does not write through that path deliberately -- it has no "
        f"symbolic-link guard -- so treat whatever the link names as having been "
        f"exposed to this write."
    )


def _fail_the_state_publish(exc: OSError, paths: ProjectPaths, *, as_json: bool) -> None:
    """Grade section B's ``OSError``, keyed on whether a symbolic link caused it.

    Split out of :func:`migrate_apply` rather than inlined: the branch is the
    thirteenth in a function whose early returns are already one per
    distinguishable failure shape, and a helper keeps that list readable where a
    ``noqa`` would only silence the count.

    ``_LOCKED_WRITE_FAULT_REMEDY`` tells the reader to check that
    ``.theurian/state/`` is writable, which is a **non-cause** for the link face
    (#523): the directory is writable, and what refused is ``O_NOFOLLOW``
    declining the link at ``active.json.tmp``. Sending a reader to inspect a
    permission bit that was never wrong is exactly what
    :func:`~theurian.domain.errors._read_failure_remedy`'s own ``ELOOP`` branch
    exists to avoid, one layer down.

    **The two arms publish differently, and it is recorded rather than
    reconciled** (round one, code review H-3 and its security twin). The link arm
    names the leaf; the fall-through publishes ``str(exc)``, which appends the
    operator's absolute path. Three things decide that this stays:

    * The fall-through is a **verbatim extraction**, not new code. ``git show
      origin/main:.../cli/commands.py | grep -n 'remedy=_LOCKED_WRITE_FAULT_REMEDY' -B 3``
      returns two hits, both ``_fail(str(exc), ...)`` -- section A's around
      ``create_database`` and section B's here. Converting one splits the two
      sections apart; converting both reaches into section A, which this change
      does not touch.
    * The two arms differ **in kind**, not only in wording. The link arm's message
      is composed here and describes an artefact in words, so it has a leaf to
      name. The fall-through hands over the operating system's own account of a
      fault this code cannot classify, and the file already keeps both
      conventions on purpose --
      :func:`~theurian.infrastructure.sqlite.connection._refusal_text` publishes
      ``strerror`` deliberately, ``_record_the_scan`` publishes the type name
      deliberately.
    * There is **no module-wide rule to be consistent with**. Absolute paths reach
      this module's payloads from every ``_fail(str(exc), ...)`` site, and there
      are **37** of them (measured 2026-09-05 by walking this file's AST for a
      ``_fail`` call whose first argument is ``str(exc)`` -- two reviewers
      re-derived that number independently in round two). A line-based ``git grep``
      for the same text answers **14 lines**, of which four are prose and ten are
      call sites written on one line; it under-counts because most ``_fail`` calls
      are spread over several. The count is stated with its key for exactly that
      reason -- an earlier draft said the grep "answers 10", which is the filtered
      figure and not what the command prints. The two payloads that withhold
      absolute paths do so as a local decision each records at its own definition.
      Making a 38th site withhold would add a third convention rather than
      complete a second.

    **The culprit is taken from the exception, not assumed** (round one,
    adversarial L-2). Two writes run inside the ``try`` this converts:
    ``provenance.record_state``, which writes ``<data_dir>/provenance.json.tmp``
    with ``Path.write_text``, and ``write_active_state``. Naming
    ``active.json.tmp`` unconditionally made the envelope describe a file that
    does not exist -- measured with a symbolic-link loop at the provenance
    temporary: exit 4, and a remedy telling the operator to remove
    ``.theurian/state/active.json.tmp``, which was never created. ``OSError``
    carries the path the call actually failed on, and that is what gets named;
    the ``artifact`` phrase narrows only when the two agree.

    Does not return -- :func:`_fail` raises -- but is typed like this module's
    other callers of it, so the call site keeps its explicit ``return``.
    """
    if is_a_symbolic_link_refusal(exc):
        temporary = paths.active_pointer_temporary
        # `exc.filename` is `str | None`; a refusal that carries no filename can
        # only be described by the write this function is *for*, which is the
        # pointer. Falling back to it is the honest floor rather than a guess:
        # the alternative is a refusal that names nothing at all.
        culprit = Path(exc.filename) if exc.filename else temporary
        if culprit == temporary:
            _fail(
                _symbolic_link_write_refusal(
                    culprit, artifact="The active-state pointer's temporary file"
                ),
                remedy=symbolic_link_remedy(culprit),
                as_json=as_json,
                code=EXIT_STATE_ERROR,
            )
            return
        _fail(
            _unguarded_link_fault(culprit),
            remedy=_UNGUARDED_LINK_REMEDY.format(path=culprit),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    _fail(str(exc), remedy=_LOCKED_WRITE_FAULT_REMEDY, as_json=as_json, code=EXIT_STATE_ERROR)


@migrate_app.command("apply")
def migrate_apply(  # noqa: PLR0911, PLR0912, PLR0915 -- one early return (and now one branch) per distinguishable failure shape, the uncommitted-migration refusal (ADR-0034, T-15) among them; the single critical section (#468) is kept as one function on purpose, so "does everything really sit under the one lock" stays answerable by reading top to bottom rather than by trusting a call graph
    as_json: JsonOption = False,
    allow_uncommitted: Annotated[
        bool,
        typer.Option(
            "--allow-uncommitted",
            help=(
                "Apply migrations that are not committed at HEAD. For development and "
                "recovery only; the merge is this project's approval (ADR-0034)."
            ),
        ),
    ] = False,
) -> None:
    """Apply pending migrations to the canonical store.

    Idempotent: applying an unchanged set again reports zero applied and leaves
    knowledge unchanged (FR-K8), while each apply re-collects traceability edges
    from first-parent history at HEAD -- unless a concurrent apply has recorded a
    walk at a commit this one did not read, which it keeps and reports.

    Prints `permissiveMoves`, a report and never a refusal: outside `reorders`, one row per
    `upsertRevision` this run applied that loosened an item's `status` or
    `sensitivity`, on an item its migration left looser at its end than at its
    start. `undoes` names the migration that last changed whether the item may
    surface (`status`) or its class (`sensitivity`) before that migration; `kind`
    is `undoes` when that change tightened the field, whatever operation made it,
    and `lowers` otherwise. `kind` is `reorders`, for any write this run applied,
    when the largest id to have written the field before the migration is larger
    than its own and the migration took the field from at or above that id's
    level (whether the item may surface, or its class) to below it; `undoes` names that id,
    and the row replaces the migration's upsert row for the field. The exit code does not depend
    on it.

    **One critical section spans every write this command makes (issue #468,
    round two).** The first shape shipped here held `create_database` and
    `write_active_state` under two separate acquire/release cycles of the
    same `WriteLock`, sequential rather than nested -- and measurement found
    a real gap in the window *between* them: `provenance.record_state` ran
    outside any lock, after the pointer publish, so a slower process racing a
    faster one could observe `has_state == False` for a database the faster
    process had *already built and published*. The untrusted-state discard
    branch, reading that as a doctored `.theurian/state/`, then deleted and
    rebuilt a live, just-published database out from under the process that
    built it -- 13/78 raced pairs measured both processes `databaseCreated:
    true`. That design's own docstring called the re-check "FR-K8's
    idempotent-noop path pulled one step earlier"; it was false. A loser
    under it did not observe the winner's work, it destroyed it.

    The fix (Codex, consulted on the smallest correct shape) holds ONE
    `WriteLock` across the whole sequence below: the discard/create decision,
    `create_database`, the migration transaction, `provenance.record_state`,
    and `write_active_state`, in that order. `record_state` moves *before*
    the pointer publish, so by the time `active.json` names a state hash,
    that hash's provenance is already on record -- there is no window where
    the pointer names a build the serve-side provenance gate has not yet
    been told about. The doctored-state discard check stays inside this one
    section, and that is what makes it correct rather than merely
    convenient: under one continuous hold, no *other* writer's intermediate
    state is ever visible here, so `has_state == False` on a database that
    exists can only mean what the check exists to catch -- state this
    installation never built, committed and shipped past ADR-0004's ignore --
    never a live build still in flight.

    Mechanically, `apply_migration_set` (and `write_transaction` beneath it)
    gained an `already_locked` parameter, so this command's own acquisition
    can cover the transaction too without a second, nested acquisition of the
    same lock file: `flock` locks an *open file description*, not a process
    or a path, so a second `Path.open()` + `flock` on a file this same
    process already holds self-blocks for the full timeout, exactly as a
    second OS process would. `already_locked` defaults to `False` everywhere
    else -- `migrate status`'s own `write_transaction` call, and `propose
    accept`'s rehearsal against a throwaway lock file no other process can
    contend for -- so every other caller keeps the self-contained acquisition
    it always had.
    """
    context, database = _require_project(as_json)

    # Checked before `create_database` below, so a refused apply leaves no
    # database file behind (issue #63, #210, T-21): `migrate validate` already
    # costs nothing on refusal, and `apply` should not cost more just because it
    # would otherwise have created state. `MigrationEngine.apply` runs the same
    # guards through the same function, but only once a write transaction is open
    # and `create_database` has already run.
    _refuse_a_set_a_static_guard_rejects(context, as_json=as_json)

    # The merge is this project's approval (ADR-0013 point 4), and nothing here
    # enforced it: `apply` applied whatever sat in `.theurian/migrations/`,
    # committed or not -- T-15's residual, and a Phase B precondition once a
    # protocol write path multiplies who can put a file there (ADR-0034). Refuse a
    # migration that is not committed at HEAD, in this same pre-`create_database`
    # band so a refused apply leaves no database behind (decision 4).
    # `--allow-uncommitted` restores the old behaviour for development and
    # recovery; it is a flag and not a config key so the choice is visible in the
    # command that ran (decision 2).
    if not allow_uncommitted:
        _refuse_an_uncommitted_migration(context, as_json=as_json)

    # This installation's record of the state it built, out of the repository
    # tree (ADR-0004, SEC-7). Used twice below: to refuse to *apply into* a
    # database this install did not build, and to record the one it does.
    provenance = BuildProvenance.default()

    # Built before the lock, not inside it: every field here is read-only git
    # metadata (`repository_url`, `default_branch`, `current_commit` -- each a
    # subprocess call), and the round-one measurement traced part of the
    # original defect's window to exactly these calls sitting between two
    # separate lock holds. There is only one hold now, but nothing here
    # writes anything the lock protects, so this stays outside it -- the same
    # reason `write_transaction`'s own NFR-8 note gives for content hashing:
    # no external I/O inside a hold that does not need it.
    project = Project(
        project_id=context.project_id,
        root_path=str(context.paths.root),
        repository_url=repository_url(context.paths.root),
        default_branch=default_branch(context.paths.root),
        knowledge_directory=DEFAULT_KNOWLEDGE_DIRECTORY,
        registered_at=context.clock.now(),
        last_seen_commit=current_commit(context.paths.root),
    )

    # Outside the lock for the same reason, and the one read of HEAD the edges rest on: they
    # are recorded at the walk's own commit, not at `last_seen_commit` (ADR-0040 decision 2).
    # #1101's ordering token is read before it: a stored walk record that differs from the
    # token under the lock was written by a concurrent apply -- one whose commit followed this
    # read, or preceded it with its provenance not yet recorded.
    recorded_before = walk_recorded_in(
        database, built_here=provenance.has_state(context.paths.root, str(context.state_hash))
    )
    try:
        walk = walk_first_parent(context.paths.root)
    except GitWalkRefusedError as exc:
        # Its text and remedy only: a shallow-read refusal's cause names the file's absolute
        # path (#1092 R1 security LOW-1).
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        return

    created = False
    try:
        with WriteLock(context.paths.write_lock).held():
            # -- Section A: discard/create decision + create_database -------
            # Re-checked here, not only inside `create_database`'s own
            # `if database_path.exists()` guard: a naive design can have two
            # processes both pass this shape of check before either holds
            # the lock, so it has to be asked again once the lock *is* held,
            # or the loser calls `create_database` on a file that already
            # exists and gets `FileExistsError` instead of observing it.
            # Under this one continuous hold spanning through the
            # transaction, record and publish below, no other writer's
            # intermediate state is ever visible here -- see this command's
            # own docstring for why that is what makes the discard branch
            # correct now (#468 round two).
            try:
                if exists(database) and not provenance.has_state(
                    context.paths.root, str(context.state_hash)
                ):
                    _discard_untrusted_state(database)

                if not exists(database):
                    create_database(database, str(context.state_hash), MIGRATION_ENGINE_VERSION)
                    created = True
            except (OSError, sqlite3.Error) as exc:
                # A half-built database is worse than none
                # (`index_commands.py::_run_build`'s precedent): nothing below
                # this point has run yet, so whatever `create_database`
                # partially wrote is unlinked before reporting, not after.
                # Best-effort: a cleanup failure -- `database` names a
                # directory, not a file, which `unlink` refuses too -- must
                # not replace the original error with a less informative one.
                with contextlib.suppress(OSError):
                    _unlink_database_and_sidecars(database)
                _fail(
                    str(exc),
                    remedy=_LOCKED_WRITE_FAULT_REMEDY,
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return

            # -- The transaction ----------------------------------------------
            try:
                # The one definition of what applying a migration set is (ADR-0027
                # decision 2). `propose accept`'s pre-check replays through this
                # same function against a throwaway database, so an acceptance and
                # this command cannot disagree about whether a set is usable.
                # `already_locked=True`: this command already holds `write_lock`
                # above, so `write_transaction` must not try to acquire it again.
                report = apply_migration_set(
                    database=database,
                    write_lock=context.paths.write_lock,
                    project=project,
                    loaded=context.loaded,
                    clock=context.clock,
                    database_created=created,
                    already_locked=True,
                    walk=walk,
                    recorded_before=recorded_before,
                )
            except MigrationChecksumMismatchError as exc:
                _fail(
                    str(exc),
                    remedy=(
                        "Restore the original migration file, or write a new migration. "
                        "Never edit an applied migration."
                    ),
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return
            except RevisionConflictError as exc:
                _fail(
                    str(exc),
                    remedy=(
                        "Two changes targeted the same item. Read both revisions, decide "
                        "which is correct, and write a new migration with the right "
                        "expectedRevision. Theurian does not merge knowledge automatically."
                    ),
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return
            except UnenforceableScopeError as exc:
                # Defense in depth, not the primary path: the pre-check above
                # already refuses before `create_database` runs, for every input
                # this command can receive. `MigrationEngine.apply` enforces the
                # same rule on its own, so this stays correct even for a caller
                # that invokes it directly without going through this command.
                # Caught ahead of the generic `MigrationError` clause below,
                # since it is one.
                _fail(
                    str(exc),
                    remedy=_unenforceable_scope_remedy(exc, context.paths, context.project_id),
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return
            except (MigrationCycleError, MigrationError) as exc:
                # The error's own remedy first (#205): `RelationCycleError`'s cure is a
                # new migration, and "fix the migration set" reads as editing a frozen one.
                _fail(
                    str(exc),
                    remedy=exc.remedy or "Fix the migration set, then retry.",
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return
            except TheurianError as exc:
                _fail(str(exc), remedy=_state_remedy(exc), as_json=as_json, code=EXIT_STATE_ERROR)
                return
            except (OSError, sqlite3.Error) as exc:
                # The backstop sections A and B carry and the section between
                # them did not (#484). Which section meets a filesystem fault at
                # the database is decided by the provenance record: with none,
                # `_discard_untrusted_state`/`create_database` meet it in section
                # A; with one -- every project after its first apply -- both are
                # skipped and `sqlite3.connect` inside `apply_migration_set` meets
                # it here, where a `sqlite3.OperationalError` is none of the five
                # clauses above and escaped `--json` as a Rich traceback.
                #
                # **No cleanup, deliberately, and that is the difference from
                # section A.** Section A unlinks because `create_database` may
                # have left a file it wrote part of. Here the database is very
                # often one that already existed and that this installation built
                # and provenanced -- `created` is False for it -- and deleting a
                # live state because an unrelated fault interrupted a write would
                # turn a failed command into data loss, with `active.json` still
                # naming the hash it removed. The `created is True` residue needs
                # no branch of its own either: `_open_transaction` has already
                # rolled the transaction back and closed the connection, so what
                # survives is exactly what `create_database` wrote -- a valid,
                # empty database, unprovenanced (section B never ran) and
                # unpublished, which the serve-side gate stands aside and the
                # next apply's own discard branch removes.
                _fail(
                    str(exc),
                    remedy=_STATE_DATABASE_FAULT_REMEDY,
                    as_json=as_json,
                    code=EXIT_STATE_ERROR,
                )
                return

            # -- Section B: record BEFORE publish -----------------------------
            # `record_state` before `write_active_state`, both still under the
            # same hold: by the time `active.json` names this state hash, its
            # provenance is already on record, so there is no window where the
            # pointer names a build the serve-side provenance gate has not yet
            # been told about -- the ordering the round-one design got
            # backwards (#468 round two).
            try:
                provenance.record_state(context.paths.root, str(context.state_hash))
                active = write_active_state(
                    context.paths,
                    context.state_hash,
                    len(context.loaded.migration_set),
                    context.clock,
                )
            except OSError as exc:
                # `sqlite3.Error` is unreachable here: neither `record_state`
                # nor `write_active_state` opens a database connection.
                _fail_the_state_publish(exc, context.paths, as_json=as_json)
                return
    except TheurianError as exc:
        # Reached by the `with` statement itself, above every section, and by
        # three arrivals rather than the one this comment used to name:
        #
        # 1. `ProjectError`, from resolving `context.paths.write_lock` -- that
        #    expression is evaluated here, inside the `try`, and goes through
        #    `ProjectPaths._contained`, which refuses a lock path that leaves
        #    the tree (#237, T-5).
        # 2. `WriteLockUnusableError`, when the lock cannot be taken at all --
        #    a symbolic link the open declines rather than writing through
        #    (#481), a directory there, a mode that denies this process, a
        #    `.theurian/runtime/` that refuses the create, or a `.theurian/` that
        #    refuses to create `runtime/` in the first place (#520).
        # 3. `WriteLockTimeoutError`, when another holder keeps `write_lock` past
        #    `WRITE_LOCK_TIMEOUT_SECONDS`.
        #
        # Nothing *inside* the `with` block adds a fourth: `already_locked=True`
        # means the transaction never attempts its own acquisition, so this is
        # still the one place a lock failure for the whole critical section is
        # caught. Each of the three describes itself, and the branch leans on
        # that: `_state_remedy` falls through to `exc.remedy` for the first two,
        # and answers the third from its own `isinstance` arm with text that is
        # byte-identical to that type's `.remedy` (#404 R1-5). So a fourth
        # arrival that sets its own remedy needs no new branch there.
        _fail(str(exc), remedy=_state_remedy(exc), as_json=as_json, code=EXIT_STATE_ERROR)
        return

    # After the lock has released, never inside it: `purge_into` is a
    # whole-file backup, delete and verify, and holding that across a write
    # transaction blocks every other writer (NFR-8,
    # ADR-0018 point 5). The purge reads the *published index*, not canonical
    # state, so the committed withdrawal is all it needs -- and it is the same
    # application-layer use case a future daemon write path calls (ADR-0024
    # decision 5). A withdrawal-free apply skips it inside the use case.
    #
    # ``as_json`` travels with it because the pointer read inside can refuse: the
    # lock section's ``except TheurianError`` has already closed by here, so that
    # refusal is graded where it is raised rather than by a handler this function
    # would have to grow (#525).
    purge = _purge_withdrawal(context, report.withdrawn_candidates, provenance, as_json=as_json)

    # A withdrawal purge publishes a *new* index build (a copy with the withdrawn
    # revisions removed), so its build id must be recorded as this install's or
    # the serve path would stand the fresh, correct index aside as unbuilt. Only a
    # purge that ran over a source this installation built reaches here published
    # (`_purge_withdrawal` declines an unprovenanced source), so this never
    # provenances a copy laundered out of a committed, doctored index. A fault on
    # the gate's own pointer read fails the purge instead of skipping the gate
    # (#1242). The gate's read is the only one that decides which build is purged
    # and which build provenance records.
    if purge.published and purge.index_build_id is not None:
        provenance.record_index(context.paths.root, purge.index_build_id)

    _emit(
        {
            "stateHash": str(active.state_hash),
            "databaseCreated": created,
            "applied": [str(m) for m in report.applied],
            "skipped": [str(m) for m in report.skipped],
            "operationsApplied": report.operations_applied,
            "changed": report.changed,
            "indexPurge": _purge_fields(purge),
            "permissiveMoves": permissive_move_rows(report.permissive_moves, as_json=as_json),
            "traceability": _traceability_fields(
                report.traceability, report.kept_walk, as_json=as_json
            ),
        },
        as_json=as_json,
    )


def _purge_withdrawal(
    context: CommandContext,
    withdrawal_candidates: Sequence[WithdrawalCandidate],
    provenance: BuildProvenance,
    *,
    as_json: bool,
) -> WithdrawalPurge:
    """Purge the published index for a withdrawal, but only if this install built it.

    The purge copies the currently published index forward with the withdrawn
    rows removed, and the caller records the copy as this installation's build.
    That is sound only when the source it copies was itself built here. On a fresh
    clone the published build can be a committed, doctored ``theurian-index-*``
    shipped past its ADR-0004 ignore, and it is *unprovenanced*: copying it
    forward and recording the copy would launder its surviving injected rows into
    a build the serve path then trusts, when the serve-side ``has_index`` gate
    (``mcp.search._UNBUILT_INDEX``) would otherwise have stood the doctored file
    aside to the canonical scan. So the purge runs only over a provenanced source;
    an unprovenanced published source is left in place for that serve-side gate to
    degrade to the canonical state this apply just rebuilt and provenanced
    (ADR-0004, SEC-7). The provenance read is graded (#1244): a readable record
    that lacks the build is that benign ``untrusted-source-index`` skip, but a
    file that cannot be read fails the purge as ``purge-failed:
    unreadable-provenance`` and taints the pointer, since a fault proves nothing
    about whether the build was made here.

    Gated here at the composition root, beside the ``has_state`` gate in
    ``migrate_apply``: every provenance check in this codebase lives at a
    composition root or a serve entry point, never inside a use case, so the
    application-layer purge stays free of the installation's build record. A
    withdrawal-free apply reads the pointer here too, but is not checked: it has
    nothing to launder. The read is graded (#1242): with withdrawal candidates an
    unreadable pointer fails the purge here as ``purge-failed: unreadable-pointer``
    without calling the use case, since there is no pointer to taint and a fault
    proves nothing about the build. A payload without an ``indexBuildId`` is
    graded unreadable too and fails here the same way. Only an absent pointer
    falls through to the use case, which answers ``no-published-index`` (#1235).
    The gate's read is the only one that decides which build is purged and which
    build provenance records.

    **The read is graded here because nothing above it can be** (#525).
    ``read_active_index_pointer`` absorbs the ways the pointer's contents can be
    wrong -- unparseable bytes, a top level that is not an object, no
    ``indexBuildId`` -- and answers ``unreadable``, but it resolves
    ``active_index_pointer`` first, and a path that leaves the working tree
    refuses. By this point ``migrate apply``'s
    lock section has closed its ``except TheurianError`` and
    ``publish_purge_for_withdrawal``'s own ``except Exception`` has not opened --
    the read happens before that call -- so the refusal escaped both and ended
    the command in a Rich traceback with an empty machine channel, *after* the
    migration had committed. It stays a refusal rather than a
    ``published: false`` reason: the apply is durable and the index follow-up is
    what failed, but the pointer this payload would describe resolves outside the
    working tree, so the reason field would be reporting on a file the command
    was refused. ``migrate apply`` is one of the five positions
    ``test_contained_path_envelope.py`` requires to refuse over this plant.
    """
    try:
        pointer = read_active_index_pointer(context.paths)
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        raise
    if withdrawal_candidates and pointer.unreadable:
        return WithdrawalPurge(
            published=False,
            failed=True,
            reason=UNREADABLE_POINTER,
            remedy=PURGE_FAILED_UNTAINTED_REMEDY,
        )
    source_build_id = str((pointer.payload or {}).get("indexBuildId", ""))
    if withdrawal_candidates and source_build_id:
        recorded = provenance.index_build_recorded(context.paths.root, source_build_id)
        if recorded is None:
            tainted = mark_active_index_purge_failed(
                context.paths, expected_build_id=source_build_id
            )
            return WithdrawalPurge(
                published=False,
                failed=True,
                reason=UNREADABLE_PROVENANCE,
                remedy=PURGE_FAILED_REMEDY if tainted else PURGE_FAILED_UNTAINTED_REMEDY,
            )
        if not recorded:
            return WithdrawalPurge(published=False, reason=UNTRUSTED_SOURCE_INDEX)
    return publish_purge_for_withdrawal(
        context.paths,
        withdrawal_candidates=withdrawal_candidates,
        ids=context.ids,
        index_factory=SqliteIndexStore,
        pointer=pointer,
        # Re-derive each affected scope's forest over the surviving rows, so a
        # purged build's trees equal a never-held corpus's (ADR-0008 decision 9).
        # Composed here, the composition root, because the callback closes over
        # the extractive summariser and the hashing embedder -- adapters the
        # application-layer purge may not name (ADR-0003). Over a chunk-only index
        # it is a no-op, so a build without `--raptor` keeps today's delete-only
        # purge. The embedder is passed whatever the build's flavor; the purge
        # embeds re-derived nodes only when the build being purged already carried
        # chunk embeddings, so a `--no-embeddings` forest stays vector-free.
        recompute=make_forest_recompute(
            store_factory=SqliteIndexStore,
            forest_builder=ForestBuilder(summarizer=ExtractiveSummarizer()),
            embedder=HashingEmbedding(),
        ),
    )


def _purge_fields(purge: WithdrawalPurge) -> dict[str, object]:
    """What the withdrawal-triggered index purge did, for the apply's payload.

    Reported rather than swallowed so a purge that *failed* is visible: the
    withdrawal is committed, but the still-published build may hold the withdrawn
    rows until a rebuild, and a caller acting on the answer has to be able to see
    that (ADR-0024 decision 5). ``published: false`` with a benign ``reason`` is
    the ordinary case -- no withdrawal, or no index to purge.
    """
    return {
        "published": purge.published,
        "indexBuildId": purge.index_build_id,
        "removed": purge.removed,
        "reason": purge.reason,
        "failed": purge.failed,
        "remedy": purge.remedy,
    }


# Adv L4: 523 stdout lines for 500 flagged commits; 20 keeps 10,000 on one screen.
_TRACEABILITY_TEXT_COMMIT_CAP = 20
_KEPT_WALK = (
    "not recorded: walk {}, recorded by a concurrent apply and not among the commits this "
    "walk read, is kept. Run `theurian migrate apply` again to record HEAD's walk."
)


def _traceability_fields(
    collection: EdgeCollection | None, kept_walk: str | None, *, as_json: bool
) -> dict[str, object] | str | None:
    """The edge walk this apply recorded, for its payload: shas, counts and flags, no values.

    Only commits with a count or a flag are listed: every walked commit would put up to
    10,000 rows into every apply's output, and ADR-0040 3(a) and 3(c) ask only for those;
    the text form lists the first 20 of them and counts the rest. An apply that kept a
    concurrent apply's walk recorded none: ``null``, and one line naming the kept commit.
    """
    if kept_walk is not None:
        return None if as_json else _KEPT_WALK.format(kept_walk)
    if collection is None:
        return None
    commits = [_traceability_commit(commit, as_json=as_json) for commit in collection.commits]
    if not as_json and len(commits) > _TRACEABILITY_TEXT_COMMIT_CAP:
        more = len(commits) - _TRACEABILITY_TEXT_COMMIT_CAP
        commits = [*commits[:_TRACEABILITY_TEXT_COMMIT_CAP], f"\u2026 and {more} more; see --json"]
    return {
        "walkCommit": collection.walk_commit,
        "edges": collection.edges,
        "shallowDigest": collection.shallow_digest,
        "depthBounded": collection.depth_bounded,
        "budgetBounded": collection.budget_bounded,
        "treeBounded": collection.tree_bounded,
        "cappedDigest": collection.capped_digest,
        "commits": commits,
    }


def _traceability_commit(commit: FlaggedCommit, *, as_json: bool) -> dict[str, object] | str:
    """One flagged commit: the ``--json`` object, or ``sha`` plus its non-zero counts and flags."""
    fields: dict[str, object] = {
        "refused": commit.refused,
        "capped": commit.capped,
        "undecodable": commit.undecodable,
        "undated": commit.undated,
        "absentItems": commit.absent_items,
    }
    if as_json:
        return {"sha": commit.sha, **fields}
    parts = [
        name if value is True else f"{name}={value}" for name, value in fields.items() if value
    ]
    return " ".join([commit.sha, *parts])


daemon_app = typer.Typer(help="Manage the local Theurian daemon.", no_args_is_help=True)

# The daemon commands import uvicorn and the MCP SDK lazily. Measured: importing
# them at module scope takes `theurian --version` from 170 ms to 600 ms, which
# alone exceeds the SessionStart p95 budget of 300 ms (NFR-2) -- and the hook
# runs on every session while never touching these commands.
#
# The laziness has a second consequence nobody chose: on an install without the
# `daemon` extra the import fails at *call* time, so the failure arrives as a
# traceback from inside a command rather than at startup. `_require_daemon_extra`
# below is what turns that back into an answer.


def _require_daemon_extra(exc: ModuleNotFoundError, *, as_json: bool) -> None:
    """Report a missing ``daemon`` extra, or re-raise something else (#78).

    ``uv tool install theurian`` -- the command every install surface names --
    leaves ``uvicorn`` out, so the very next step of the documented flow ended in
    ``ModuleNotFoundError: No module named 'uvicorn'``: a package the reader
    never asked for, with no command to fix it. The packaging split itself is
    sound and stays (ADR-0014).

    **Re-raising is the load-bearing half.** A bare ``except ModuleNotFoundError``
    would answer a broken Theurian -- a renamed module, a truncated wheel -- with
    "install the daemon extra", sending the user to reinstall the very package
    that contains the broken file. So the exception's own ``name`` decides, and
    anything Theurian's own is left to propagate.
    """
    if not provided_by_daemon_extra(exc.name):
        raise exc
    _fail(
        f"`theurian daemon` needs Theurian's `{DAEMON_EXTRA}` extra, which is not "
        f"installed: {exc}.",
        remedy=DAEMON_EXTRA_REMEDY,
        as_json=as_json,
        code=1,
    )


def _search_cure(path: Path) -> str:
    return (
        f"Check that you can search {path}: `ls -ld {shlex.quote(str(path))}` "
        f"shows its mode and owner."
    )


def _link_cure(path: Path) -> str:
    return (
        f"{path} is a link, and the target, or a directory on the way to it, may be the one "
        f"refused: `ls -ld {shlex.quote(str(path))}` shows the link and its target."
    )


def _refused_component(path: Path) -> str:
    """Name the component of ``path`` the OS refused, judged by the path's own spelling.

    The walk examines every ancestor in order and names the first that is
    unsearchable or whose classification the OS refuses; a leaf whose
    classification the OS refuses gets its directory's cure. Nothing here resolves a
    link: the target of a link is text its author chose, and echoing it would
    hand that text to whoever reads the refusal. A link is therefore described
    by the path the user gave. Never raises: it runs on an error path.
    """
    for ancestor in reversed(path.parents):
        if ancestor == Path():
            continue
        try:
            unsearchable = is_dir(ancestor) and not os.access(ancestor, os.X_OK)
        except OSError:
            try:
                is_link = stat.S_ISLNK(os.lstat(ancestor).st_mode)
            except OSError:
                is_link = False
            return _link_cure(ancestor) if is_link else _search_cure(ancestor)
        # `os.access` calls a missing component unsearchable; `is_dir` skips it.
        if unsearchable:
            return _search_cure(ancestor)
    try:
        is_link = stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        is_link = False
    if is_link:
        return _link_cure(path)
    try:
        unreadable = exists(path) and not os.access(path, os.R_OK)
    except OSError:
        unreadable = False
    if unreadable:
        quoted = shlex.quote(str(path))
        return f"Check that you can read {path}: `ls -ld {quoted}` shows its mode and owner."
    return _search_cure(path.parent)


def _fail_an_os_refusal(  # noqa: PLR0913 - the two refusal modes are keyword-only flags of one cure
    exc: OSError,
    *,
    failure: str,
    rerun: str,
    as_json: bool,
    no_path_cure: str | None = None,
    redact: bool = False,
) -> None:
    """Refuse an ``OSError`` with the path it names and its errno's cure (#1157).

    The path travels in the remedy and not the message, as in ``auth rotate``'s
    write refusal. For EACCES/EPERM the cure names the component
    ``_refused_component`` finds; any other errno gets ``ls -ld`` and no cure. An
    error naming no path gets ``no_path_cure`` if the caller knows a cause, else
    ``theurian doctor``: a caller whose probe doctor would refuse the same way must supply one.
    ``redact`` keeps every path out of the output, for ``doctor --report``.
    """
    message = f"{failure} ({type(exc).__name__})."
    if redact:
        what = "which path" if isinstance(exc.filename, str) else "the cause"
        remedy = (
            f"Run `theurian doctor` without `--report` to see {what}; that output is not "
            f"redacted. Then run `{rerun}` again."
        )
    elif not isinstance(exc.filename, str):
        remedy = no_path_cure or (
            f"The operating system answered: {exc.strerror or exc}, and no cure for that is "
            f"known here. Run `theurian doctor`; once the cause is resolved, run `{rerun}` again."
        )
    else:
        path = Path(exc.filename)
        if exc.errno in {errno.EACCES, errno.EPERM}:
            cure = _refused_component(path)
        else:
            cure = (
                f"The filesystem answered: {exc.strerror or exc}, and no cure for that is "
                f"known here. `ls -ld {shlex.quote(str(path.parent))}` shows its mode and owner."
            )
        remedy = f"Theurian stopped at {path}. {cure} Then run `{rerun}` again."
    _fail(message, remedy=remedy, as_json=as_json, code=1)


def _service_status(
    service: DaemonManager,
    *,
    rerun: str,
    as_json: bool,
    failure: str = "Theurian could not check whether its service is registered",
) -> ServiceStatus:
    import asyncio  # noqa: PLC0415 - see the note above

    try:
        return asyncio.run(service.status())
    except OSError as exc:
        _fail_an_os_refusal(exc, failure=failure, rerun=rerun, as_json=as_json)
        raise  # unreached: `_fail` raises `typer.Exit`


@daemon_app.command("start")
def daemon_start(
    foreground: Annotated[
        bool, typer.Option("--foreground", help="Run in this process rather than detaching.")
    ] = False,
    port: Annotated[int, typer.Option("--port", help="Port to bind on 127.0.0.1.")] = 7419,
    as_json: JsonOption = False,
) -> None:
    """Start the single local daemon.

    Reusing an already-running daemon is a success, not an error: one process
    per user per machine is the guarantee, and a second starter confirming the
    first is healthy has done its job (ADR-0002).
    """
    try:
        from theurian.daemon.runner import serve  # noqa: PLC0415 - see the note above
    except ModuleNotFoundError as exc:
        _require_daemon_extra(exc, as_json=as_json)
        return

    if not foreground:
        _start_detached(port=port, as_json=as_json)
        return

    try:
        check = serve(port=port)
    except TheurianError as exc:
        # A start that Theurian itself refused: a deployment serving profile that
        # cannot be honoured (#119), a store `SecurityError`, a blank token
        # (#1169). Each carries its own `remedy` naming what to fix;
        # `theurian doctor` would send the reader looking somewhere else.
        _fail(str(exc), remedy=exc.remedy or "Run `theurian doctor`.", as_json=as_json, code=1)
        return
    except RuntimeError as exc:
        _fail(str(exc), remedy="Run `theurian doctor`.", as_json=as_json, code=1)
        return
    except OSError as exc:
        # The token read under `auth/` at 0o000 is the measured case (#1157).
        _fail_an_os_refusal(
            exc,
            failure="The daemon could not start",
            rerun="theurian daemon start --foreground",
            as_json=as_json,
        )
        return

    _emit({"decision": check.decision.value, "detail": check.detail}, as_json=as_json)


def _start_detached(*, port: int, as_json: bool) -> None:
    """Ask the OS service manager to start the daemon.

    Theurian never daemonises itself. launchd and systemd already do supervision,
    restart-on-failure, and log redirection correctly, and a hand-rolled
    double-fork would be a second, worse implementation of all three.

    Starting an *unregistered* service is refused rather than improvised. That
    refusal is what keeps the SessionStart hook honest: a hook may resume a
    service the user already approved, but it must never be the thing that
    installs one (FR-L3).
    """
    import asyncio  # noqa: PLC0415 - see the note above

    from theurian.cli.setup_commands import _executable  # noqa: PLC0415
    from theurian.daemon.instance import probe_health  # noqa: PLC0415
    from theurian.domain.ports.daemon_manager import ServiceState  # noqa: PLC0415
    from theurian.infrastructure.services import detect_manager  # noqa: PLC0415

    if probe_health(port=port) is not None:
        _emit({"decision": "reuse", "detail": "A daemon is already running."}, as_json=as_json)
        return

    service = detect_manager(executable=_executable())
    if service is None:
        _fail(
            "This platform has no user-scoped service manager.",
            remedy="Run `theurian daemon start --foreground`.",
            as_json=as_json,
            code=1,
        )
        return

    status = _service_status(service, rerun="theurian daemon start", as_json=as_json)
    if status.state is ServiceState.NOT_INSTALLED:
        _fail(
            "No Theurian service is registered, so there is nothing to start.",
            remedy="Run `theurian setup` once. Starting is not an install.",
            as_json=as_json,
            code=1,
        )
        return

    asyncio.run(service.start())
    _emit(
        {
            "decision": "start",
            "detail": f"Asked {service.platform_id} to start {status.service_identifier}.",
        },
        as_json=as_json,
    )


@daemon_app.command("stop")
def daemon_stop(
    as_json: JsonOption = False,
) -> None:
    """Stop the daemon by asking the service manager that owns it.

    Deliberately not a PID-based kill. This design uses an advisory lock rather
    than a PID file precisely because PIDs are recycled, so a stale PID can name
    a live unrelated process -- and signalling one of those is exactly the kind
    of damage a convenience command should not be able to do (ADR-0002).

    A daemon started with `--foreground` is stopped with Ctrl-C, by whoever
    started it.
    """
    import asyncio  # noqa: PLC0415 - see the note above

    from theurian.cli.setup_commands import _executable  # noqa: PLC0415
    from theurian.domain.ports.daemon_manager import (  # noqa: PLC0415
        ServiceCommandError,
        ServiceState,
    )
    from theurian.infrastructure.services import detect_manager  # noqa: PLC0415

    service = detect_manager(executable=_executable())
    if service is None:
        _fail(
            "This platform has no user-scoped service manager.",
            remedy="Stop a foreground daemon with Ctrl-C in the terminal running it.",
            as_json=as_json,
            code=1,
        )
        return

    status = _service_status(service, rerun="theurian daemon stop", as_json=as_json)
    if status.state is ServiceState.NOT_INSTALLED:
        _fail(
            "No Theurian service is registered, so there is nothing to stop.",
            remedy="A daemon started with `--foreground` is stopped with Ctrl-C.",
            as_json=as_json,
            code=1,
        )
        return

    try:
        asyncio.run(service.stop())
    except ServiceCommandError as exc:
        _fail(
            f"{service.platform_id} did not stop {status.service_identifier}: {exc}",
            remedy=(
                "Fix what the service manager answered, then run `theurian daemon stop` "
                "again. `theurian daemon status` shows whether the daemon is still running."
            ),
            as_json=as_json,
            code=1,
        )
        return
    _emit(
        {"stopped": True, "service": status.service_identifier},
        as_json=as_json,
    )


@daemon_app.command("status")
def daemon_status(
    port: Annotated[int, typer.Option("--port")] = 7419,
    as_json: JsonOption = False,
) -> None:
    """Report whether a daemon is running, and which one.

    Side-effect-free and cheap: this is what the SessionStart hook calls, so it
    must stay well inside the latency budget (NFR-2).
    """
    from theurian.cli.setup_commands import _executable  # noqa: PLC0415
    from theurian.daemon.instance import LOCK_FILENAME, probe_health  # noqa: PLC0415
    from theurian.domain.ports.daemon_manager import ServiceState  # noqa: PLC0415
    from theurian.infrastructure.secrets.file_store import (  # noqa: PLC0415
        default_data_dir,
    )
    from theurian.infrastructure.services import detect_manager  # noqa: PLC0415

    data_dir = default_data_dir()
    health = probe_health(port=port)

    # A live daemon is the strongest evidence there is; nothing a service
    # manager reports would change the answer, so this asks first and cheaply.
    #
    # When nothing answers, the two remaining states demand opposite responses
    # from the SessionStart hook: a registered-but-stopped service may be
    # started (a user-approved service resuming), while an absent one must send
    # the user to `/theurian:setup` rather than have a hook install anything
    # (FR-L3). Only the service manager can tell them apart, so `unknown` is
    # reserved for the platform that has none.
    state = ServiceState.RUNNING
    service_id: str | None = None
    if health is None:
        service = detect_manager(executable=_executable())
        if service is None:
            state = ServiceState.UNKNOWN
        else:
            status = _service_status(service, rerun="theurian daemon status", as_json=as_json)
            state = status.state
            service_id = status.service_identifier

    _emit(
        {
            "state": state.value,
            "listening": health is not None,
            "version": (health or {}).get("version"),
            "dataDir": str(data_dir),
            "lockFile": str(data_dir / LOCK_FILENAME),
            "endpoint": f"http://127.0.0.1:{port}/mcp",
            "service": service_id,
        },
        as_json=as_json,
    )


class _Resolver:
    """Adapts the parser registry to the application's ``ParserResolver``.

    Keeps media-type detection and parser lookup behind one object, so the
    application layer names neither the registry nor the detector (ADR-0003).
    """

    def __init__(self) -> None:
        self._registry = ParserRegistry()

    def detect(self, path: PurePosixPath, data: bytes) -> MediaType | None:
        return detect_media_type(path, data)

    def for_media_type(self, media_type: MediaType) -> SourceParser | None:
        return self._registry.for_media_type(media_type)


#: Cure for an ordinary write fault at ``.theurian/cache/ingestion.json`` -- the
#: arm that is *not* a symbolic link, which names its own cure
#: (:func:`~theurian.security.no_follow.symbolic_link_remedy`).
#:
#: Names three places rather than one, because three different artefacts reach
#: this arm and each is cured somewhere else. Measured against the real CLI
#: 2026-09-05, one row per artefact:
#:
#: * a **directory at the manifest's own name** -- ``IsADirectoryError``, while
#:   ``.theurian/cache/`` is perfectly writable;
#: * **something that is not a directory at ``.theurian/cache``** -- a regular
#:   file, or a committed link naming a path that is not a directory: one that is
#:   missing, and one that names a regular *file*, which the remedy names too
#:   because an operator looking only for a broken link would not find it. All
#:   three raise ``FileExistsError`` (errno 17, measured) from
#:   the ``mkdir`` the round-one H-2 fix moved inside the handler's ``try``:
#:   ``exist_ok=True`` suppresses ``EEXIST`` only after ``is_dir()`` agrees, and
#:   it follows the link to answer. A link to a directory *inside* the tree is
#:   therefore not in this set -- ``mkdir`` succeeds and the manifest lands at the
#:   link's target, which is contained and correct;
#: * a **``.theurian/cache/`` this process cannot write** -- ``PermissionError``.
#:
#: Telling a reader to check only the leaf would send them to a file that is not
#: there for two of the three. Nothing here instructs deleting anything authored:
#: the whole subtree is derived (ADR-0004) and one `theurian ingest` rebuilds it.
_UNWRITABLE_MANIFEST_REMEDY: Final = (
    "Make sure `.theurian/cache` is a directory this user can write, and that "
    "`.theurian/cache/ingestion.json` is a writable file or absent -- a regular file, or a "
    "symbolic link naming anything that is not a directory, where the directory belongs "
    "refuses the write, and so does a directory at the manifest's own name. Remove "
    "whatever is in the way, then run `theurian ingest` again. The manifest only records "
    "which sources have already been parsed, so nothing authored is at risk."
)


def ingest_command(as_json: JsonOption = False) -> None:
    """Parse and normalize this project's knowledge and specification sources.

    Ingestion records a content-hash manifest and stores no body: parsed
    documents live in memory for the run, and the only file written is
    ``.theurian/cache/ingestion.json``. It never writes approved
    knowledge; promotion runs through a migration and a human (ADR-0013).

    A parse failure fails one document, not the run: a malformed file among two
    hundred must not make the other 199 unavailable. The exit code reflects
    whether every document parsed, so a script can tell a clean run from a
    partial one.

    **The manifest's path is resolved before anything is parsed** (#394). It used
    to be joined here from ``knowledge_dir`` directly, which is the one route
    around the containment chokepoint, so a clone carrying a force-added
    ``.theurian/cache -> ../../shared`` wrote the manifest outside the working
    tree and reported success. Refusing at the top rather than at the write is
    what makes the exit code mean "nothing was written": by the write, the whole
    corpus has been parsed and the payload the caller wanted is already formed.
    """
    context, _ = _require_project(as_json)

    try:
        manifest_path = context.paths.ingestion_manifest
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        return

    previous: dict[str, str] = {}
    if manifest_path.exists():
        try:
            # The bounded reader, not `Path.read_text` (#586 round two, H-4).
            # `.theurian/cache/` is derived state inside the project tree --
            # `cache` is in `DERIVED_SUBDIRECTORIES` -- so this is the same
            # exists-then-read shape the two state pointers had, and a named pipe
            # here held `theurian ingest --json` for 12 s with both channels
            # empty. The refusal is an `OSError`, so it lands on the arm below
            # and costs a full reparse, which is what this comment already says
            # a corrupt manifest costs.
            previous = load_json(read_text_from_a_regular_file(manifest_path))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            # The manifest is a derived cache. A corrupt one costs a full
            # reparse, which is the correct price -- refusing to run would make
            # a disposable file able to block the command.
            #
            # Which is what it did for two of the three ways it can be corrupt.
            # `JSONDecodeError` alone let a manifest of arbitrary bytes end
            # `theurian ingest` in a Rich traceback with an empty stdout -- the
            # disposable file blocking the command this comment says it must not
            # be able to block. Same file, same price, same reparse.
            #
            # Bounded to *reading* it on purpose, and the write it defers to is
            # now graded rather than deferred: a manifest this process cannot
            # write still ends the run, at the write below, but as a `{error,
            # remedy}` envelope instead of a traceback -- the family this comment
            # used to hand to Milestone 6 is the one #523 and #394 close together.
            #
            # Reading through an in-tree link is deliberately still allowed. The
            # manifest's contents decide only whether a source is reparsed, so a
            # redirected read costs a reparse and discloses nothing; it is the
            # *write* that destroys what the link names.
            previous = {}

    service = IngestionService(_Resolver())
    report = service.ingest(
        IngestionRequest(
            project_root=context.paths.root,
            knowledge_dir=context.paths.knowledge_dir,
            known_hashes=previous,
            commit_sha=current_commit(context.paths.root),
            repository=repository_url(context.paths.root),
        )
    )

    try:
        # **Inside the `try`, and that is the whole of what a round-one finding
        # moved** (code review H-2). The `mkdir` sat above it, so a regular file
        # at `.theurian/cache` -- or a committed link to a path that does not
        # exist, which a clone delivers just as easily -- raised `FileExistsError`
        # or `NotADirectoryError` one line before the handler that owed it a
        # document. Measured against the real CLI: exit 1, **zero bytes on
        # stdout**, and a Rich traceback naming this line. Exactly the CP-2 shape
        # the comment above claims this command no longer has, which is why the
        # comment was as wrong as the code.
        #
        # `exist_ok=True` does not cover it: that suppresses the error only when
        # what is already there is a *directory*.
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_without_following_a_link(
            manifest_path,
            json.dumps(manifest_from(report, previous), indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        # Two shapes, one `except`. A symbolic link at the manifest is the #394
        # face and names its own cure; anything else -- a read-only
        # `.theurian/cache/`, something that is not a directory at
        # `.theurian/cache`, a directory at the manifest's name, a full disk --
        # is an ordinary write fault, and both used to end `--json` in a Rich
        # traceback with an empty machine channel (CP-2). The parse work is
        # already done and its report is lost either way, which is why the
        # *containment* half of this refusal is taken at the top of the command
        # instead.
        if is_a_symbolic_link_refusal(exc):
            _fail(
                _symbolic_link_write_refusal(manifest_path, artifact="The ingestion manifest"),
                remedy=symbolic_link_remedy(manifest_path),
                as_json=as_json,
                code=EXIT_STATE_ERROR,
            )
            return
        # The type name, never the message. Not because "no payload in this module
        # puts an absolute path in" -- that was false when it was written, and
        # `_fail_a_path_escape` and every `_fail(str(exc), ...)` site here carry
        # one. It follows the two payloads that *do* keep them out on purpose:
        # `_purge_fields`' failure reason and `_record_the_scan`'s warning.
        _fail(
            f"The sources were parsed, but the ingestion manifest could not be written "
            f"({type(exc).__name__}), so the next run reparses every source rather than "
            f"skipping the unchanged ones.",
            remedy=_UNWRITABLE_MANIFEST_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return

    _emit(
        {
            "ingested": len(report.documents),
            "unchanged": len(report.unchanged),
            "skipped": len(report.skipped),
            "skippedSources": [{"path": s.path, "reason": s.reason} for s in report.skipped],
            "failed": len(report.failures),
            "succeeded": report.succeeded,
            "documents": [
                {
                    "path": d.path,
                    "title": d.title,
                    "contentType": str(d.content_type),
                    "parser": d.parser_id,
                    "structured": d.structured is not None,
                }
                for d in report.documents
            ],
            "failures": [
                {"path": f.path, "reason": f.reason, "mediaType": f.media_type}
                for f in report.failures
            ],
            "warnings": [
                {"code": w.code, "message": w.message, "location": w.location}
                for w in report.warnings
            ],
        },
        as_json=as_json,
    )

    if not report.succeeded:
        # Documents that did parse are still ingested and the manifest is still
        # written; the non-zero code says "not everything got in", which is a
        # different thing from "the command broke".
        raise typer.Exit(EXIT_STATE_ERROR)


def _verify_history(  # noqa: PLR0911 -- one early return per distinguishable outcome:
    # cases where there is genuinely nothing to check against, and refusals that each name a
    # different cause with its own cure. Folding any two would publish one message for two
    # conditions, which is the defect this function keeps being fixed for -- and it keeps
    # being fixed, so no total is written here: read the arms, which is what a total would
    # send the reader to do anyway.
    context: CommandContext,
    as_json: bool,
) -> None:
    """Fail if an already-applied migration has been edited or deleted (FR-K5, ADR-0005).

    Checked against the *previously active* state, not the one being built.
    Editing *or deleting* a migration changes the state hash (ADR-0016), so the
    next command would otherwise open a fresh empty database, find nothing
    applied, and report everything as fine -- silently losing the guarantee
    precisely when it fires. The edit check (a present file disagreeing with its
    recorded checksum) and the delete check (a recorded migration with no file
    left, issue #116) are the two directions of that one guarantee.

    An unreadable pointer -- or a previous database this build cannot read -- is
    refused rather than treated as "no previous state". The early returns below
    are for the cases where there is genuinely nothing to check against; a file
    that exists and cannot be read is not one of them, and swallowing it would
    drop the FR-K5 check for every command routed through
    :func:`_require_project` without saying so.
    """
    active = _read_active(context.paths, as_json)
    if active is None or active.state_hash == context.state_hash:
        return

    # Through the helper, never the bare join (round two, security H-1). This
    # site and `index build`'s were the two the MCP-side containment did not
    # reach, and this one runs inside `_require_project`, so it is on the path of
    # every command that resolves a project.
    try:
        previous = context.paths.state_database_named(active.database_filename)
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        return
    except TheurianError as exc:
        _fail(
            f"Theurian cannot confirm that no applied migration has been edited (FR-K5): {exc}",
            remedy=_context_remedy(exc, default=ACTIVE_POINTER_REMEDY),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    try:
        there = exists(previous)
    except OSError as exc:
        # `databaseFilename` is a value out of `active.json`, and `ActiveState
        # .from_json` only `str()`s it -- so the helper above builds whatever the
        # pointer says and this is the first line that asks the OS about it. A
        # 260-character one made `exists()` raise `ENAMETOOLONG` through
        # `migrate status`, `migrate apply` and `index build` -- every command
        # `_require_project` routes -- as a Rich traceback at exit 1 with zero
        # bytes on stdout (measured at `75fe9b4f` on CPython 3.13; the same
        # class as the `indexBuildId` faces and the third of the three joins on
        # this value). The helper converts only what `resolve()` itself rejects
        # -- an embedded NUL, a name the platform refuses outright -- and
        # non-strict `resolve()` swallows the failure of the `lstat`s it makes,
        # so a name past `NAME_MAX` or under a refused mode still arrives here.
        #
        # Refused rather than returned, for this function's own recorded reason:
        # the early returns are for "there is genuinely nothing to check
        # against", and a name the OS will not answer for is not that. Treating
        # it as absent would report a clean history at exit 0 for a project
        # whose FR-K5 evidence was never read -- what 3.14's `Path.exists()`
        # did, answering `False` for every `OSError` (#1042), and why the probe
        # is `theurian.security.existence.exists`.
        _fail(
            f"Theurian cannot confirm that no applied migration has been edited "
            f"(FR-K5): the previously active state pointer names a database the "
            f"operating system will not answer for ({type(exc).__name__}).",
            remedy=ACTIVE_POINTER_REMEDY,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    if not there:
        return

    try:
        try:
            with SqliteCanonicalStore(previous) as store:
                # Kept in application order (``ORDER BY sequence``) for the removal
                # check below, which names the earliest gone; the edit check reads
                # it as a dict for O(1) lookup while iterating the migration set.
                applied = store.applied_migrations(context.project_id)
        except EngineVersionMismatchError:
            # Read, not skipped (#853): the schema alone fixes the history's form, so
            # another engine's is still evidence. Skipping it let an edit through a bump.
            applied = applied_migrations_of_any_engine(previous, context.project_id)
    except SchemaVersionMismatchError:
        # A previous state written by another schema version tells us nothing
        # about this one. Not an error: it is simply not evidence (ADR-0017).
        return
    except WriteTransactionBusyError as exc:
        # Caught ahead of the unreadable arm, and the two must never share it
        # (#484 round three). Both mean "FR-K5 could not be confirmed", and
        # there the resemblance stops: a database this build cannot *read* may
        # really be unusable, so the cure below discards the history and says so.
        # A database another process merely *holds* is intact -- measured, the
        # retry succeeds with the file byte-identical -- and handing it that same
        # cure tells an operator to destroy tamper evidence to clear a fault that
        # clears itself. This arm therefore names no deletion at all.
        #
        # `.remedy` rather than a literal: the type is the one that knows this is
        # transient, and it already words the wait-and-retry cure for every other
        # surface that publishes it.
        _fail(
            f"Theurian cannot confirm that no applied migration has been edited "
            f"(FR-K5) right now: the previously active state database is held by "
            f"another process. {exc}",
            remedy=exc.remedy,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    except (StateDatabaseNotAFileError, StateDirectoryUnwritableError) as exc:
        # A third arm rather than a share of either neighbour (#530, #526), and
        # it is the same distinction the other two draw: FR-K5 could not be
        # confirmed, and *why* decides the cure. Neither of these read a byte of
        # the database -- one is a directory that refused the write a connection
        # needs, the other a path holding something that is not a file at all --
        # so the unreadable arm's "delete `.theurian/state/`" would destroy
        # tamper evidence over a permission bit or a stray artefact, and a
        # rebuild into the same place would fail identically. Without an arm at
        # all they escape: this call sits outside `_require_project`'s own `try`,
        # so an unhandled `TheurianError` here reaches a `--json` caller as a
        # Rich traceback with an empty machine channel -- the CP-2 shape #483
        # closed, and the shape any new opener exception reopens by existing.
        #
        # `.remedy` and `{exc}` rather than a literal, the shape the busy arm
        # above already takes: the type that knows the cure is the type that
        # words it, and this sentence stays true of both members by saying only
        # what they share.
        _fail(
            f"Theurian cannot confirm that no applied migration has been edited "
            f"(FR-K5): the previously active state database could not be opened, and "
            f"what stopped it is not the file's contents. {exc}",
            remedy=exc.remedy,
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return
    except StateDatabaseUnreadableError as exc:
        # Caught apart from the mismatch above rather than sharing one `except
        # TheurianError`, because the two say opposite things. A state at
        # another schema version is *not evidence*. A state this build cannot
        # read is evidence it could not reach -- and returning here reported a
        # clean history, with a zero exit, for every command routed through
        # `_require_project`: exactly the silence this docstring forbids.
        _fail(
            f"Theurian cannot confirm that no applied migration has been edited "
            f"(FR-K5): the previously active state database is unreadable. {exc}",
            remedy=(
                "Delete `.theurian/state/` and run `theurian migrate apply` to rebuild it "
                "from the Git-tracked migrations. The rebuilt history records the files as "
                "they are now, so an edit made before that point stops being detectable."
            ),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        return

    try:
        verify_no_applied_migration_changed(dict(applied), context.loaded.migration_set)
        # Reverse direction (issue #116): an edit is a file that disagrees with
        # its recorded checksum, and the check above binds only files that still
        # exist -- so a *deleted* applied migration, the strongest tampering,
        # slipped past it entirely. Checked here against the same previously
        # active history, so `validate`, `apply` and `status` refuse it alike.
        verify_no_applied_migration_removed(applied, context.loaded.migration_set)
    except MigrationChecksumMismatchError as exc:
        _fail(
            str(exc),
            remedy=(
                "Restore the original migration file, or record the change as a new "
                "migration. Never edit an applied migration, and never adjust the "
                "recorded checksum to match."
            ),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
    except MigrationHistoryMissingError as exc:
        _fail(
            str(exc),
            remedy=(
                "Restore the deleted migration file (recover it from Git). An applied "
                "migration must never be removed: its recorded history is what makes the "
                "built knowledge trustworthy, and its canonical rows remain until you do."
            ),
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )


def _require_project(as_json: bool) -> tuple[CommandContext, Path]:
    """Resolve a project context, or exit with an actionable message."""
    try:
        context = resolve_context()
    except MigrationChecksumMismatchError as exc:  # pragma: no cover - defensive
        _fail(
            str(exc),
            remedy="Restore the original migration file.",
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        raise
    except MigrationCycleError as exc:
        _fail(
            str(exc),
            remedy="Break the dependency cycle shown above, then retry.",
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        raise
    # `exc.remedy or "..."` rather than a separate `except` for every
    # self-describing subtype: `MigrationContentUnreadableError`,
    # `MigrationFileUnreadableError`, and `MigrationsDirectoryUnreadableError`
    # all set their own `.remedy`, and the previous shape -- a growing
    # `isinstance`/`except` tuple that had to be extended at every new one --
    # is exactly the enumeration `TheurianError.remedy` exists to replace
    # (issue #205). Every branch in *this* `try` is graded `EXIT_STATE_ERROR`
    # -- that is `_require_project`'s own grading, not a claim about every
    # consumer of these types: `init` and `project register` reach the same
    # exceptions through `_resolve_or_refuse`, which grades a *non-escape*
    # migration error (a checksum mismatch, a cycle) exit 1 via
    # `_context_remedy`'s generic `except TheurianError` branch, and `project
    # status` reaches exit 0 through `_unresolved_status`. The two *escape* types
    # are the exception to that divergence since #550 -- `_resolve_or_refuse` and
    # `project status` grade `PathEscapeError` and `ProjectPathEscapeError`
    # `EXIT_STATE_ERROR` exactly as this function does, kept identical by
    # `test_every_cli_resolver_grades_the_same_escape_types`. An unreadable
    # migration is a knowledge-state problem the user must fix in
    # `_require_project`'s call sites -- thirteen since `okf export` joined them,
    # counted 2026-09-25 by the command below and not by reading; re-count with
    # `grep -rcn '_require_project(as_json)$' packages/theurian-core/src/theurian/cli/*.py`
    # summed, or the same grep without `-c` piped through `wc -l`
    # rather than trusting this number -- the same family as a checksum
    # mismatch or a dependency cycle above -- what varies between commands is
    # the exit code their own contract already assigns to a *non-escape* failure
    # to resolve a project, not a re-grading of the exception itself.
    except MigrationError as exc:
        _fail(
            str(exc),
            remedy=exc.remedy or "Fix the migration file, then retry.",
            as_json=as_json,
            code=EXIT_STATE_ERROR,
        )
        raise
    # `PathEscapeError` is a `SecurityError`, not a `MigrationError`, so it fell
    # past the branch above into the generic `TheurianError` one below and
    # exited 1 with that branch's "run this inside an initialised Theurian
    # project" default -- printed to a user who was already inside one, because
    # a `.theurian/migrations` symlinked outside the project is what raised it
    # (issue #233). It reaches `resolve_context` from the same load path as
    # every branch above -- `load_migrations`'s directory probe, or `_load_one`
    # reading a `*.yaml` entry -- and is the same kind of thing: a
    # knowledge-state problem the user must fix, not a broken command. So it
    # takes the same grading, and its own `.remedy` rather than a default,
    # since this class always sets one.
    except PathEscapeError as exc:
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        raise
    # Ahead of the generic branch, and it has to be: `ProjectPathEscapeError` is a
    # `ProjectError` and so a `TheurianError`, so before this arm existed the join
    # check in `ProjectPaths.of` -- an escaping `.theurian` *itself* -- exited 1
    # here with "Run this inside an initialised Theurian project.", printed to
    # somebody standing in one. The same doctored clone one level deeper, at
    # `.theurian/state`, already answered 4 through `_fail_a_path_escape` (#550).
    except ProjectPathEscapeError as exc:
        _fail_a_path_escape(exc, as_json=as_json)
        raise
    except TheurianError as exc:
        _fail(
            str(exc),
            remedy=_context_remedy(exc, default="Run this inside an initialised Theurian project."),
            as_json=as_json,
            code=1,
        )
        raise

    _verify_history(context, as_json)
    # Outside the `try` above, because `resolve_context` is not what raises here
    # -- and outside every handler in it, which is the defect (#483).
    # `database_for` routes through `ProjectPaths._contained` -> `_contain`,
    # which raises `ProjectError` when the state-database path resolves outside
    # the project root: a symlink under the git-ignored `.theurian/state/` that a
    # repository contributor force-added past ADR-0004's ignore. Being the last
    # statement of this function, that refusal escaped every caller of it at
    # once and reached a `--json` caller as a Rich traceback carrying absolute
    # source paths, with nothing on the machine channel. Measured over
    # `CLI_SWEEP`: six of the seven swept commands that resolve the path,
    # `project status` being the seventh through its own direct call.
    #
    # Graded exactly as the `PathEscapeError` branch above grades the same kind
    # of thing -- `EXIT_STATE_ERROR` and the error's own remedy -- because it is
    # the same kind of thing: a knowledge-state problem the user must fix, not a
    # broken command. `exc.remedy` bare rather than with a default, for that
    # branch's reason: `_contain` is the only raiser reachable from here and it
    # sets `KNOWLEDGE_DIR_ESCAPE_REMEDY` on both of its raise sites.
    try:
        database = context.paths.database_for(context.state_hash)
    except TheurianError as exc:
        _fail(str(exc), remedy=exc.remedy, as_json=as_json, code=EXIT_STATE_ERROR)
        raise
    return context, database


__all__ = [
    "EXIT_STATE_ERROR",
    "daemon_app",
    "ingest_command",
    "init_command",
    "migrate_app",
    "project_app",
]
