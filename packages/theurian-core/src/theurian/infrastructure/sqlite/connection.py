"""Connection management and the write lock (ADR-0018, NFR-7).

Reads open independent WAL connections through :func:`open_read_connection` and
:func:`read_migration_history`.
A write runs inside :func:`write_transaction`, which holds an OS advisory lock
on its ``lock_path`` for the duration of the transaction, so two processes that
both enter it serialise rather than corrupt.

Entering it is what carries the guarantee. ``CanonicalStore`` publishes its
write methods -- ``append_revision``, ``put_item``, ``add_relation`` and the
rest -- directly, so exclusivity is held by convention at each call site rather
than behind a single interface. ADR-0018 records this in its Milestone 5
amendment, which retracted the single-interface claim this docstring used to
repeat.

Milestone 3 adds a daemon-owned asyncio queue for in-daemon writes and keeps this
lock for CLI invocations running alongside it (ADR-0018 point 3). Both are
required between Milestone 3 and 1.0, because a CLI invocation is a separate
process that a queue inside the daemon cannot reach.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

if sys.platform == "win32":  # pragma: no cover - Windows is not a 1.0 target
    # Checked before the import, or `import fcntl` raises first with a message
    # that says nothing about why Theurian needs it.
    raise ImportError(
        "Theurian's write lock is POSIX-only (fcntl). Windows needs an msvcrt or "
        "LockFileEx implementation; see packaging/windows/README.md."
    )

import fcntl  # must follow the platform guard above

from theurian.domain.errors import TheurianError
from theurian.domain.migration import MIGRATION_ENGINE_VERSION
from theurian.infrastructure.sqlite.schema import (
    CONNECTION_PRAGMAS,
    DDL,
    SCHEMA_VERSION,
    irregular_shape,
    irregular_shape_at,
    is_supported,
    read_only_uri,
)
from theurian.security.existence import exists
from theurian.security.no_follow import irregular_artefact_remedy, symbolic_link_remedy

#: How long to wait for the write lock before giving up. Long enough for a
#: normal migration run to finish, short enough that a wedged process is
#: reported rather than waited on indefinitely.
WRITE_LOCK_TIMEOUT_SECONDS: Final = 30.0

#: The flags every acquisition opens the write-lock file with. Each is a decision
#: with a measurement behind it, and :meth:`WriteLock._open`'s docstring records
#: all four:
#:
#: * ``O_WRONLY`` rather than ``O_RDWR`` -- ``flock`` locks the open file
#:   description whatever its access mode and nothing reads these bytes, while
#:   ``O_RDWR`` refuses a lock file left at mode ``0200``, which ``Path.open("w")``
#:   opened without complaint (measured: ``EACCES`` against a success).
#: * ``O_CREAT`` because ``.theurian/runtime/`` is derived and routinely absent.
#: * ``O_NOFOLLOW`` so a symbolic link at the path is refused by the kernel's own
#:   resolution of this call rather than by a check with a window in it (#481).
#: * ``O_NONBLOCK`` so a named pipe at the path returns ``ENXIO`` instead of
#:   blocking in ``open()`` until a reader appears (#526).
#:
#: No ``O_TRUNC``: the lock file's bytes carry no meaning, and truncation is what
#: turned a mis-aimed open into data loss (#481).
#:
#: **Published rather than inlined** so a test probing whether a planted artefact
#: really refuses the acquisition issues the same call the lock does. The probe in
#: ``test_migrate_apply_lock_confinement.py`` re-spelled these flags beside the
#: production ones, and a probe that drifts from the open it stands for answers a
#: question nobody asked -- with a FIFO at the lock path it would have hung on the
#: spelling it kept.
LOCK_OPEN_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK


class SchemaVersionMismatchError(TheurianError):
    """The database was written by a build with a different schema.

    The file is never migrated in place: state databases are rebuilt
    (ADR-0017). The cure is picked by direction: a newer state is taken to mean
    the reader is stale, an older one that the state is. That holds after an
    upgrade and inverts after a downgrade (#1338), and stays because the reader,
    a daemon or the CLI, is not known where the message is built.
    """

    version = "schema version"

    def __init__(self, path: Path, found: int, expected: int) -> None:
        self.path = path
        self.found = found
        self.expected = expected
        cure = (
            "Restart the daemon or upgrade this Theurian Core."
            if found > expected
            else "State databases are derived; rebuild with "
            "`theurian migrate apply` rather than migrating this file."
        )
        super().__init__(
            f"{path.name} was written at {self.version} {found}, but this build uses "
            f"{expected}. {cure}"
        )


class EngineVersionMismatchError(SchemaVersionMismatchError):
    """The database was written by a different migration engine (ADR-0007, #853).

    A subclass, so :func:`_prepare` passes it through unwrapped rather than as
    :class:`StateDatabaseUnreadableError`
    (``test_a_database_another_engine_wrote_is_refused_at_open_by_both_openers``),
    and ``cli/commands.py::_state_remedy`` names the rebuild cure for it.
    """

    version = "engine version"


class WriteLockTimeoutError(TheurianError):
    """Another process held the write lock for too long.

    **Sets its own remedy** (#404 R1-5). It never did, so it inherited
    ``TheurianError``'s empty default, and every caller that reads
    ``exc.remedy or <default>`` -- ``findings build`` among them -- fell to a
    generic cure ("Run `theurian doctor`") that does not clear a held lock. The
    remedy names the actual cure and is byte-identical to the text
    ``cli/commands.py::_state_remedy`` already returns for this type through its
    own ``isinstance`` branch, so ``migrate apply`` (which resolves the remedy
    *before* reading ``exc.remedy``) is unaffected while every other acquirer now
    inherits the right one.
    """

    def __init__(self, path: Path, seconds: float) -> None:
        self.remedy = "Wait for the other `theurian` process to finish, then retry."
        super().__init__(
            f"Could not acquire the write lock on {path.name} within {seconds:.0f}s. "
            f"Another Theurian process is writing. If none is running, remove {path}."
        )


#: SQLite's two primary result codes for "someone else is holding it": a lock
#: this connection could not take (``SQLITE_BUSY``) and one it could not take
#: without deadlocking (``SQLITE_LOCKED``).
#:
#: **``SQLITE_BUSY`` is the only measured arrival at the two statements
#: :func:`_execute_own` guards. The second member and the mask below are defense
#: in depth, not something measurement reached** (pre-round-two sweep; measured
#: 2026-09-03 on SQLite 3.47.1):
#:
#: * ``BEGIN IMMEDIATE`` under a held write lock reports the **primary** code 5,
#:   and so does the only ``COMMIT`` contention reproducible at all -- see
#:   :func:`_open_transaction`, which records that the ``COMMIT`` arm needs a
#:   rollback journal to fire.
#: * ``SQLITE_LOCKED`` is table-level contention within one connection or a
#:   shared cache. It was not demonstrated reachable across the separate
#:   connections this module opens, and no test drives it.
#: * No extended spelling was demonstrated either. ``SQLITE_BUSY_SNAPSHOT``
#:   (517) needs a *deferred* transaction upgrading a read to a write, which
#:   cannot happen at either guarded statement: this function opens with ``BEGIN
#:   IMMEDIATE``, so the write lock is already held by the time any caller
#:   statement runs, and the upgrade path lives inside the ``yield`` that is
#:   deliberately left unconverted.
#:
#: So the mask (``sqlite_errorcode & 0xFF``) guards a case nothing has reached
#: rather than one measurement found. It is kept because it costs one bitwise
#: ``and`` and it over-covers in the safe direction: an extended spelling of a
#: condition this set *does* name would otherwise fall through to the
#: damaged-file class and be answered with a cure that deletes state.
_CONTENTION_RESULT_CODES: Final = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def _is_contention(exc: sqlite3.Error) -> bool:
    """Whether SQLite is reporting another writer rather than an unusable file.

    ``sqlite_errorcode`` exists only on errors SQLite itself raised; a
    module-raised ``sqlite3.Error`` -- a `ProgrammingError` for the wrong number
    of bind parameters, say -- carries no such attribute at all (measured on
    CPython 3.13). So its absence is read as "not contention" rather than
    assumed away, and the ``isinstance`` narrowing is what keeps that decision
    from resting on a value whose type nothing checked.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xFF in _CONTENTION_RESULT_CODES


def _is_a_read_only_directory(exc: sqlite3.Error, database_path: Path) -> bool:
    """Whether SQLite is reporting that it may not write beside the database (#530).

    **Keyed on the extended result code, never on the masked primary one, and
    that is a measurement rather than a preference** (2026-09-06, SQLite 3.47.1,
    one row per configuration of ``.theurian/state/``):

    * ``.theurian/state/`` at ``0555`` with the database present and its ``-wal``
      and ``-shm`` gone -- what a clean close leaves behind -- fails inside
      :func:`_prepare` with ``SQLITE_READONLY_DIRECTORY`` (1544), on **both**
      openers. That is #530's face.
    * A database left in a **rollback journal**, opened ``mode=ro`` with the
      directory perfectly writable, fails inside :func:`_prepare` with the bare
      ``SQLITE_READONLY`` (8): ``PRAGMA journal_mode = WAL`` has to *write* to
      change the mode. Masking 1544 down to 8 would catch this too and send the
      reader to ``chmod`` a directory that already allows what it asks for.

    So the extended code answers on its own, and the bare one is admitted only
    once the directory is asked whether it really denies the write. That second
    clause is portability rather than measurement -- nothing here has produced
    the bare spelling for a permissions fault -- and it is written as a question
    to the filesystem precisely so it cannot answer "permissions" where there is
    no permissions problem.

    ``os.access`` is a *diagnosis* here, not a gate: it chooses which sentence to
    publish about a failure that has already happened, so the usual
    time-of-check/time-of-use objection to it does not apply. Nothing is opened
    on the strength of its answer.

    Everything else stays where it was. ``SQLITE_CANTOPEN`` is deliberately
    absent: it arrives from ``sqlite3.connect`` rather than from here -- measured
    for a database file at mode ``0000`` and for a state directory at ``0000`` --
    and those are graded by the CLI's own backstop, whose cure already leads with
    the permission. *A directory at the database path* was a third example here
    and is not one any more: :func:`_database_path_shape` refuses it before the
    connect, so the driver never reports it (round two).
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if not isinstance(code, int):
        return False
    if code == sqlite3.SQLITE_READONLY_DIRECTORY:
        return True
    return code == sqlite3.SQLITE_READONLY and not os.access(database_path.parent, os.W_OK)


class StateDirectoryUnwritableError(TheurianError):
    """The directory holding the state database refused the write SQLite needs.

    **The database is not what failed, and the whole point of this type is that
    the published cure says so** (#530). Before it existed, ``_prepare``'s broad
    ``except`` answered this with :class:`StateDatabaseUnreadableError`, whose
    message opens "it is damaged, or holds a value this build cannot interpret"
    and whose cure opens "delete ``.theurian/state/``". Reproduced against the
    real CLI on 2026-09-06 with ``.theurian/state/`` at mode ``0555`` and the
    database present: ``migrate status --json`` and ``migrate apply --json`` both
    published exactly that, at exit 4, over a file nothing had read a byte of.
    An operator who follows it discards derived state and rebuilds it -- into the
    same unwritable directory, where the rebuild fails too.

    The sibling of :class:`WriteTransactionBusyError` one class over: both are
    faults ``_prepare`` meets that are *not* the file failing to be interpreted,
    and both exist so the destructive cure is never the default. What separates
    them is what clears the fault -- waiting, or a ``chmod``.

    **The wording has to hold on both openers**, because :func:`_prepare` serves
    :func:`open_read_connection` as well as :func:`_open_transaction`, and the
    fault was measured arriving on both. So it says what the *connection* needed
    rather than what a writer wanted: a WAL database keeps its ``-wal`` and
    ``-shm`` beside itself, and a reader has to be able to create them too.

    Which of the statements ``_prepare`` runs was refused is deliberately not
    named. ``_prepare`` catches around all of them and cannot say, and a message
    that guessed would be the shape of defect this class was written to remove.
    """

    def __init__(self, database_path: Path) -> None:
        directory = database_path.parent
        self.remedy = (
            f"Make {directory} writable by this user -- `chmod u+w {directory}` -- then "
            f"retry; `ls -ld {directory}` shows the mode it has now. Everything under it "
            f"is derived state (ADR-0004) that Theurian rebuilds, so nothing authored is "
            f"lost -- but deleting it is not the cure here, and a rebuild into the same "
            f"directory fails the same way."
        )
        super().__init__(
            f"Preparing a connection to {database_path.name} needs a write in the "
            f"directory holding it -- a WAL database keeps its `-wal` and `-shm` files "
            f"beside itself -- and the operating system refused that write. Nothing was "
            f"read out of the database, so nothing here says it is damaged."
        )


#: How :func:`_prepare` names what it was doing, for the one message both the
#: read and the write opener can publish. A phrase rather than a SQL statement
#: because ``_prepare`` catches around the pragmas *and* the version ``SELECT``s
#: and cannot say which of them met the holder -- and because "preparing a
#: connection" is true of ``open_read_connection`` as well, which is the caller
#: the write-shaped wording used to misdescribe.
_PREPARING_A_CONNECTION: Final = "preparing a connection to it"


class WriteTransactionBusyError(TheurianError):
    """Another process holds the database, so this command could not use it.

    **The state database is intact. That is the whole point of this type.**
    Before it existed, the two ``(OSError, sqlite3.Error)`` backstops #484 added
    to ``migrate status`` and ``migrate apply`` caught a write conflict in the
    same net as a directory sitting at the database path, and answered both with
    the cure for the second: delete ``.theurian/state/`` and rebuild. Measured
    with a second connection holding ``BEGIN IMMEDIATE`` -- an operator's
    ``sqlite3`` shell, another tool, a process that exited with a transaction
    open -- both commands published ``database is locked`` beside an instruction
    to delete a state database that was in perfect condition, and both exited 0
    on the retry once the holder let go. An operator who follows that remedy
    destroys derived state for nothing; a scripted agent does it without reading.

    **The sibling of :class:`WriteLockTimeoutError`, one layer down.** That type
    reports contention for Theurian's *own* advisory lock and says to wait; this
    one reports contention for the database itself, which the advisory lock
    cannot mediate because a writer outside Theurian never takes it. Same family,
    same shape of cure, and neither one damages anything.

    Raised for the statements :func:`_open_transaction` issues on its own behalf
    and, since #484 round two, for contention met while :func:`_prepare` makes a
    connection usable. Each boundary is recorded where it is drawn.

    **The wording has to hold in a read context as well as a write one**, because
    :func:`_prepare` serves :func:`open_read_connection` too. Two earlier
    sentences did not. "Another *writer* holds it, so it is locked for writing"
    describes what a reader met only by accident, and "a writer outside Theurian
    never takes Theurian's lock" is plainly false on the read path: nothing there
    takes the advisory lock, so the holder blocking a reader can perfectly well be
    another Theurian command. What is true on both paths, and is what the message
    says, is that the holder is one *this command's* advisory write lock does not
    mediate -- which is the whole reason the conflict is visible at all.
    """

    def __init__(self, path: Path, during: str) -> None:
        self.remedy = (
            "Wait for the other writer to finish, then run the command again. "
            "`theurian migrate status` reports what is still pending once it has. "
            "Nothing is damaged and nothing needs rebuilding: a write conflict leaves "
            "the database exactly as it found it."
        )
        super().__init__(
            f"{path.name} is locked by another process, so {during} could not proceed. "
            f"The holder is one this command's advisory write lock does not mediate -- "
            f"another tool, an open `sqlite3` shell, a Theurian command reading the same "
            f"file, or a process that exited with a transaction open."
        )


def _refusal_text(cause: OSError) -> str:
    """The operating system's own account of a refused call, without the path.

    ``strerror`` rather than ``str(cause)`` for the reason
    :class:`WriteLockUnusableError` records: the ``str`` spelling appends the
    filename, and the remedy beside it already prints the absolute path. The
    fallbacks exist because both fields are ``Optional`` on ``OSError`` -- an
    ``OSError`` raised without an errno is constructible, and a caller reading
    ``error: None`` learns nothing.
    """
    if cause.strerror:
        return cause.strerror
    if cause.errno is not None:
        return os.strerror(cause.errno)
    return "the operating system refused the call"


class WriteLockUnusableError(TheurianError):
    """The write-lock path holds something the lock open cannot accept.

    A lock file is a synchronisation artefact and nothing else: its bytes are
    never read, and no caller asks for it to be emptied. Acquiring the lock
    nevertheless opened it with ``"w"``, and that mode follows a symbolic link and
    ``O_TRUNC``s whatever the link names -- so a link at the lock path turned
    every writer's first act into a destructive write somewhere else, at exit 0
    with a success report (#481). Measured with a real CLI run: the tracked file
    ``test_migrate_apply_lock_confinement.py`` plants at the link's target went
    from its 49 bytes to 0. The number is that file's ``LOCK_LINK_VICTIM_BODY``
    and moves with it; what does not move is that the count was nonzero before
    and zero after.

    ``.theurian/runtime/`` is derived and git-ignored (ADR-0004), which is the
    same delivery :class:`~theurian.application.project_service.BuildProvenance`
    records for a doctored state database: a repository contributor can force-add
    past the ignore, so a clone carries the link and the first write through it
    truncates a file in the user's own tree.

    **Containment does not cover this and could not.**
    ``ProjectPaths.write_lock`` routes through ``_contain``, which refuses a path
    resolving *outside* the project root -- a link pointing at a file *inside* the
    root resolves inside it and passes untouched, which is exactly the shape that
    does the damage to a working tree.

    **The message is a function of what actually failed** (#520, #526). Four
    shapes, and the branch that picks one is the whole point of the class carrying
    its own text:

    1. the ``ELOOP`` a symbolic link at the final component produces, which is
       the sentence this class was written for;
    2. an artefact that is not a regular file at all -- a named pipe, a socket, a
       device -- named by shape, because the errno does not name it: ``ENXIO``
       spells as "Device not configured" on macOS, which sends a reader looking
       for hardware while a FIFO sits at the path (#526);
    3. any other errno from the ``open``, which says the file could not be opened
       and carries the operating system's own account of why;
    4. a refused ``mkdir`` of the lock's parent, which says so instead -- no open
       was attempted, and nothing is at the lock path to remove.

    The symbolic-link sentence was published for all of them until #520, and it
    was false of the three artefacts measured there -- a directory at the lock
    path, a lock file at mode ``0000``, a ``.theurian/runtime/`` that refuses the
    ``O_CREAT``. Shape 4 is the same defect one call earlier: reusing shape 3 for
    it would publish "could not be opened" about a call that never ran, and a
    remedy leading "remove whatever is at <lock path>" about a path where nothing
    is. It is a *fragment* of the OS message that travels in shapes 2, 3 and 4,
    never ``str(cause)``: that spelling repeats the absolute path the remedy
    already prints, once per channel.

    **A directory is not shape 2**, and that is what keeps shape 3's ``EISDIR``
    wording intact: :func:`~theurian.infrastructure.sqlite.schema.irregular_shape`
    returns ``None`` for one, so #520's directory artefact still publishes
    "could not be opened: Is a directory". The state-database opener adds it back
    for itself (:func:`_database_path_shape`), because the driver's answer there
    is "disk I/O error" rather than an errno that names the fault.

    **The remedies name the absolute path; the messages name only the basename**,
    across all four shapes -- including the symbolic-link arm, whose cure comes
    from :func:`~theurian.security.no_follow.symbolic_link_remedy` and follows the
    same split ("Remove the symbolic link at ``{path}``"). The messages say
    ``{path.name}``. That division is deliberate and pinned: a test on the sweep
    asserts the operator's absolute path never reaches the ``error`` field, since
    the ``remedy`` beside it already prints it once.

    **This constructor is 108 lines and five arms**, measured over the syntax
    tree at this commit rather than counted by eye -- the note that replaced said
    "four shapes", which was the count before the descriptor arm landed in the
    same round that wrote the note. Recorded rather than defended: it is long for
    an ``__init__``, the length is entirely branch prose and f-strings, and
    splitting it would put the five sentences a reader compares into five places.

    **The threshold the earlier note set has been reached, so it is settled here
    rather than restated.** A sixth arm splits this into one function per shape
    returning ``(message, remedy)``; a sixth arm added *without* that split is the
    thing to refuse in review. Five is where it stops being a judgement call and
    starts being a rule.

    **Sets its own remedy** (the #205 rule): the cure is to act on a file, and no
    caller can infer that from the exception's type. It is a ``TheurianError``
    rather than the raw ``OSError`` the refusal arrives as, because the places
    that enter the lock narrow to ``TheurianError``. Enumerate them with
    ``git grep -n 'WriteLock(' -- packages/theurian-core/src`` rather than
    trusting this sentence, and read the *constructions* out of what it returns:
    three ``with WriteLock(...).held()`` sites -- ``cli/commands.py``
    (``migrate apply``'s critical section), ``cli/findings_commands.py``
    (``findings build``) and this module's :func:`write_transaction`. The rest of
    the output is prose, this docstring included, so no total is stated here: the
    total is a number this sentence changes by being written, which is how the
    one it used to give came to be wrong. A
    bare ``OSError`` at any of them escapes ``--json`` as a Rich traceback with
    an empty machine channel, which is the reporting failure #483 and #484 close
    on the state-database path.
    """

    def __init__(
        self,
        path: Path,
        cause: OSError | None = None,
        *,
        creating_the_parent: bool = False,
        descriptor_shape: str | None = None,
    ) -> None:
        if descriptor_shape is not None:
            # Shape 2, asked of the descriptor. No `cause`, because there is no
            # refusal to quote: the `open` *succeeded* and what is wrong is what
            # it opened. See `_open`, which measures this arm's whole reason --
            # a named pipe with a reader attached takes `O_WRONLY | O_NONBLOCK`
            # without complaint.
            self.remedy = irregular_artefact_remedy(path, descriptor_shape)
            super().__init__(
                f"The write lock at {path.name} is {descriptor_shape}, not a lock file. "
                f"Theurian takes that lock before it writes, so it refuses to write rather "
                f"than proceed without it."
            )
            return
        if cause is None:  # pragma: no cover - guarded by the branch above
            raise ValueError("WriteLockUnusableError needs a cause or a descriptor shape")
        if creating_the_parent:
            # Shape 3. Named for the call rather than for the errno, because the
            # errno does not distinguish it: `EACCES` arrives from the `mkdir`
            # and from the `O_CREAT` alike, and only the caller knows which ran.
            self.remedy = (
                f"Make {path.parent.parent} writable, and make sure nothing but a directory "
                f"sits at {path.parent}, so Theurian can take the lock at {path}. Then "
                f"retry. Everything under that directory is derived state (ADR-0004) that "
                f"Theurian rebuilds, so nothing authored is lost."
            )
            super().__init__(
                f"The directory holding the write lock could not be prepared: "
                f"{_refusal_text(cause)}. Theurian takes the lock at {path.name} before it "
                f"writes, so it refuses to write rather than proceed without it."
            )
            return
        if cause.errno == errno.ELOOP:
            # `O_NOFOLLOW` reports `ELOOP` for a symbolic link at the final
            # component, and `_open`'s docstring records why nothing else can
            # deliver one here.
            #
            # The link this arm actually meets is an *in-tree* one, and that is
            # the case #481 was about: `ProjectPaths.write_lock` routes through
            # the containment chokepoint, which refuses a link resolving outside
            # the project root before the open is ever issued. So a link out of
            # the tree is answered by `ProjectPathEscapeError` and never reaches
            # here; what does reach here is the link whose target is inside the
            # root, which containment correctly waves through and which is
            # exactly the shape that truncated a file in the user's own tree.
            #
            # The sentence is shared rather than spelled here, because #523 and
            # #394 gave this class four more members and a cure that deletes
            # something must have one spelling across them.
            self.remedy = symbolic_link_remedy(path)
            super().__init__(
                f"The write lock at {path.name} is a symbolic link, not a lock file. Opening "
                f"it would write through the link to whatever it names, so Theurian refuses "
                f"to take the lock rather than touching that file."
            )
            return
        shape = irregular_shape_at(path)
        if shape is not None:
            # Shape 2. Keyed on what is at the path rather than on the errno,
            # because the errno is the least informative part of this refusal: a
            # FIFO with no reader returns `ENXIO`, whose `strerror` is "Device
            # not configured" on macOS, and shape 3's wording would hand the
            # operator that phrase about a named pipe they created themselves.
            # The OS account still travels -- it is the second clause, not the
            # first.
            #
            # This arm reads the *path*, and the descriptor arm above reads what
            # was actually opened. Both exist because they meet different
            # artefacts: this one runs when the open failed, so there is no
            # descriptor to ask.
            self.remedy = irregular_artefact_remedy(path, shape)
            super().__init__(
                f"The write lock at {path.name} is {shape}, not a lock file: "
                f"{_refusal_text(cause)}. Theurian takes that lock before it writes, so it "
                f"refuses to write rather than proceed without it."
            )
            return
        # Which clause leads is decided by what is actually there. The three
        # artefacts #520 measured split two ways: a directory at the lock path and
        # a lock file at mode 0000 are things to remove, while a
        # `.theurian/runtime/` at mode 0500 refuses the `O_CREAT` with *nothing*
        # at the path -- and leading "Remove whatever is at <lock path>" there
        # sends the reader to delete a file that does not exist, past the
        # permission that is the real cure.
        if os.path.lexists(path):
            self.remedy = (
                f"Remove whatever is at {path}, and make sure the directory holding it is "
                f"writable, then retry. It is derived state (ADR-0004) that Theurian "
                f"recreates, so nothing authored is lost."
            )
        else:
            self.remedy = (
                f"Make the directory holding {path} writable so Theurian can create the "
                f"lock file there, then retry. It is derived state (ADR-0004) that "
                f"Theurian recreates, so nothing authored is lost."
            )
        super().__init__(
            f"The write lock at {path.name} could not be opened as a lock file: "
            f"{_refusal_text(cause)}. Theurian takes that lock before it writes, so "
            f"it refuses to write rather than proceed without it."
        )


#: The errnos ``flock`` uses to say "another open file description holds this
#: lock". Everything else it can return is a refusal of the *call*, not a report
#: about a holder, and :meth:`WriteLock._acquire` polled both alike until #423.
#:
#: The first two are ``daemon/instance.py::InstanceLock.acquire``'s pair, and the
#: two sites are spelled the same deliberately: same call, same flags, same kind
#: of file.
#:
#: **That sentence was written before it was true, and round one measured it
#: false.** ``InstanceLock.acquire`` was still opening with ``Path.open("w")`` --
#: ``O_TRUNC``, no ``O_NOFOLLOW``, no ``O_NONBLOCK`` -- so "same flags" was
#: wrong, and with it "same kind of file": a symbolic link at ``daemon.lock`` was
#: followed and truncated (49 bytes to 15) while ``acquire`` returned ``True``,
#: and a named pipe there blocked the open outright. It is true now because that
#: method imports :data:`LOCK_OPEN_FLAGS` from here rather than spelling its own,
#: and a shared constant is the only form of "same flags" that cannot drift back.
#: What was already true, and remains the point of this set, is that the *errno*
#: discrimination was the loose one here (#423).
#:
#: ``EWOULDBLOCK`` is written out rather than left to alias ``EAGAIN`` -- they are
#: one value here (measured 2026-09-06 on macOS 26.6: both 35) and POSIX permits
#: a platform where they are not, which would otherwise turn ordinary contention
#: into an immediate refusal.
CONTENTION_ERRNOS: Final = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})


#: The errno ``flock`` uses to say "no lock record was available", and the one
#: arm of :class:`WriteLockRefusedError` whose fault may clear on its own.
#:
#: It is *not* in the contention set, because contention is a lock another
#: description holds and this is the kernel declining to allocate a record at
#: all -- but it is also not permanent, which is what separates it from every
#: other member of that class. Where it is documented at all it is documented
#: both ways: as an exhausted lock table (transient) and as the answer a
#: filesystem that cannot lock gives (permanent). So its arm says both and leads
#: with the cheaper action.
#:
#: **This platform's ``man flock`` does not list it**, which is the whole reason
#: the arm names two possibilities rather than asserting one. Read on macOS 26.6,
#: 2026-09-06: the documented set is ``EWOULDBLOCK``, ``EBADF``, ``EINVAL`` ("the
#: argument fd refers to an object other than a file") and ``ENOTSUP`` ("the
#: referenced descriptor is not of the correct type"). Nothing there names a
#: filesystem, and three of the four -- ``EBADF``, ``EINVAL``, ``ENOTSUP`` -- name
#: the *descriptor*.
_NO_LOCK_RECORD_ERRNO: Final = errno.ENOLCK


class WriteLockRefusedError(TheurianError):
    """``flock`` refused the lock call itself rather than reporting a holder.

    :class:`WriteLockTimeoutError`'s opposite number, and the distinction is the
    whole content of #423. That type says another Theurian process is writing and
    offers waiting or removing the lock file; both are true of contention and
    neither is true here. :meth:`WriteLock._acquire`'s bare ``except OSError``
    polled every refusal to the 30-second deadline before publishing a diagnosis
    that named a process that does not exist and a cure that cannot help.

    **What the message may claim is bounded by what the platform documents, and
    round one found this class claiming past it.** The first cut published one
    sentence for every non-contention errno: *move the project off a network
    filesystem such as NFS*. That is an inference from the errno to a cause, and
    it was measured wrong on the case that actually arrives -- a named pipe with
    a reader attached at the lock path answered ``ENOTSUP``, and the operator was
    told to move a project off APFS. ``man flock`` on this platform documents
    ``ENOTSUP`` as "the referenced descriptor is not of the correct type" and
    ``EINVAL`` as "an object other than a file": both are statements about the
    *descriptor*, and so is ``EBADF`` -- three of the four documented errnos, with
    only ``EWOULDBLOCK`` saying anything about a holder.

    :meth:`WriteLock._open` now refuses a non-regular descriptor before
    ``flock`` ever runs, so what reaches here holds a regular file. That is what
    makes a filesystem worth *naming* -- and it is still named as one of two
    things to look at rather than asserted, because no errno on this platform
    says "this filesystem cannot lock".

    Two arms, and the errno picks:

    * ``ENOLCK`` (:data:`_NO_LOCK_RECORD_ERRNO`) -- no lock record was
      available. Documented both as an exhausted lock table, which a retry
      clears, and as what a filesystem that cannot lock returns, which no retry
      clears. The cure leads with the retry because it is free and reversible,
      and names the filesystem check second.
    * everything else -- the operating system's own account, with the two things
      an operator can inspect (``ls -l`` the lock file, ``df -h`` its
      filesystem) and no assertion about which is at fault.

    ``EINTR`` is absent from both arms and cannot arrive: since PEP 475 CPython
    retries a syscall interrupted by a signal whose handler returns normally, so
    ``fcntl.flock`` never surfaces it to this module.

    No test drives a real unsupported filesystem -- there is none on the machines
    this project is developed and tested on -- so the driving tests inject each
    errno through ``fcntl.flock`` instead, the same fault-injection shape the
    suite already uses where portability puts the real fault out of reach, and
    they assert the arm's own text rather than a fragment both arms share.
    """

    def __init__(self, path: Path, cause: OSError) -> None:
        if cause.errno == _NO_LOCK_RECORD_ERRNO:
            self.remedy = (
                f"Retry `theurian` once: this is what the system reports when no lock "
                f"record was available, and an exhausted lock table clears on its own. If "
                f"it keeps happening, the filesystem holding {path} is the thing to look "
                f"at -- `df -h {path.parent}` names it, and ADR-0018 places a `.theurian/` "
                f"on a network filesystem such as NFS outside the supported configuration. "
                f"Nothing is damaged: the refusal came before any write was attempted."
            )
            super().__init__(
                f"The write lock on {path.name} could not be taken: {_refusal_text(cause)}. "
                f"The operating system would not allocate a lock record, which is not "
                f"another Theurian process holding the file."
            )
            return
        self.remedy = (
            f"Look at two things and retry. What is at {path} -- `ls -l {path}` -- since "
            f"the lock needs a regular file there; and which filesystem holds it -- "
            f"`df -h {path.parent}` -- since ADR-0018 places a `.theurian/` on a network "
            f"filesystem such as NFS outside the supported configuration. Nothing is "
            f"damaged and nothing needs rebuilding: the refusal came before any write was "
            f"attempted."
        )
        super().__init__(
            f"The write lock on {path.name} could not be taken: {_refusal_text(cause)}. "
            f"That is the operating system refusing the lock call, not another Theurian "
            f"process holding it, so waiting will not clear it."
        )


class StateDatabaseUnreadableError(TheurianError):
    """A stored value in this state database is not the value it claims to be.

    **Carries the failing exception's type and never its message.** Every
    converter the store reaches for puts the value it would not accept into the
    error it raises: `datetime.fromisoformat` quotes the string, each of the six
    enums quotes the member it could not find, and every domain value object --
    `MediaType`, `ContentHash`, `ItemId` -- renders its argument with ``!r``.
    Under corruption that value is whatever bytes were on the page, and the
    canonical store holds *every* revision, `draft` and `rejected` included
    (ADR-0006). So the message a caller receives had to stop being a function of
    the cell.

    Measured through ``build_server(registry).call_tool`` against a database
    built by the real CLI: overwriting any of `created_at`, `valid_from`,
    `content_type` or `status` published that cell verbatim to an MCP client,
    through both ``knowledge.get`` and ``knowledge.search`` -- eight of eight,
    with the driver's own text arriving as ``ToolError: Error executing tool
    knowledge.get: Invalid isoformat string: '<the cell>'``.

    **All of that is true of this exception and false of the class it belongs
    to.** Keeping the cell out of one message is not withholding it. The cause
    travels on ``__cause__`` by design, and Typer renders the whole chain, so
    until `f8d6e5d` the CLI printed one line below this message exactly what the
    constructor had just withheld -- six (command, column) positions: ``migrate
    status`` and ``migrate apply`` over `migration_history.migration_id`,
    `migration_history.checksum` and `schema_metadata.schema_version`. The
    boundary is the CLI's ``--json`` surface, where the message is the only thing
    rendered, and not this constructor. `c7d59b4` closed the same shape one site
    further out, at a second store session opened outside ``_run_build``'s
    conversion and reachable only by a build that indexed zero chunks.

    **The closure condition, stated so it can be checked: no ``TheurianError``
    escapes a ``--json`` command.** A property over all of them, not over the two
    that leaked -- enumerating the leaks is what left the second site standing
    behind the first. Checked over damaged-cell inputs in
    ``tests/integration/test_canonical_store_corruption.py``:
    `test_every_shipped_command_is_swept_or_excluded_with_a_reason` keeps the
    swept population a partition of the shipped app rather than a list someone
    maintains, `test_every_cli_failure_over_a_damaged_database_carries_a_remedy`
    goes RED on the missing `remedy` field an escape leaves behind -- a Rich
    traceback and no JSON document at all -- and
    `test_exactly_these_commands_notice_a_single_damaged_cell` stops both from
    passing vacuously.

    **The type name is the whole detail, including for `sqlite3`'s own errors.**
    :class:`~theurian.infrastructure.sqlite.index_store.IndexUnreadableError`
    passes `str(exc)` through for those on the grounds that a driver complaint is
    structural. It nearly always is. Measured on SQLite 3.51.2, damaging one
    `sqlite_master.sql` cell gives ``DatabaseError: malformed database schema
    (payroll_secret_band_l7) - incomplete input`` -- a name read straight out of
    the file -- so "nearly" is a case analysis over SQLite's error catalogue that
    the next release can invalidate. Enumerating what a broken file can say is
    the exact method that reopened this class twice; one rule that needs no
    enumeration replaces it.

    The cause travels by ``raise ... from``, so whoever holds the traceback still
    has the real exception with its real message. That is what pays for how wide
    :func:`_prepare` catches: a genuine programming error inside the guarded block
    now reports as a damaged database, and ``__cause__`` is the only thing left
    that names it correctly.

    Lives here rather than beside the store that raises it most, because opening
    a connection interprets this file too and :func:`write_transaction` opens one
    without going through the store at all -- see :func:`_prepare`.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(
            f"This project's state database cannot be read ({detail}): it is damaged, or "
            f"holds a value this build cannot interpret. A state database is derived and "
            f"git-ignored (ADR-0004), so delete `.theurian/state/` and run "
            f"`theurian migrate apply` to rebuild it from the Git-tracked migrations. "
            f"Nothing authored is lost."
        )


class StateDatabaseNotAFileError(TheurianError):
    """The state-database path holds something an open of it cannot bound (#526).

    **Refused by ``stat`` before the open, and the ordering is the whole class.**
    ``sqlite3.connect(f"file:{path}?mode=ro", uri=True)`` issues
    ``os.open(path, O_RDONLY)``, which on a named pipe blocks until a writer
    appears. Measured 2026-09-06 against the real CLI in a sandboxed ``HOME``
    and ``THEURIAN_DATA_DIR``: with a FIFO at the state-database path,
    ``theurian index build --json`` was still inside ``__open`` when a 12-second
    kill fired, with nothing on either channel.

    **Nothing downstream can bound it, which is why the check has to run first.**
    A timeout is not available -- ``sqlite3.connect`` takes one for *locks*, not
    for the open -- and the suite's ``SIGALRM`` hang guard does not reach it
    either: SQLite's ``robust_open`` retries an ``open`` interrupted by a signal,
    so the timer fired at 3 s and the process was still in ``__open`` at 150 s
    (measured the same day). ``stat`` answers from the directory entry and never
    opens anything, so it is the one check that cannot itself be what hangs --
    the same argument ``security/paths.py::read_source_file`` records for the
    same shape one layer out (#215).

    **A blocking open is not the only member, and the class is named for the
    property rather than for the block** -- the distinction
    :class:`~theurian.domain.errors.IrregularSourceFileError` already records
    about its own wording. Measured 2026-09-06, one row per artefact at the
    state-database path:

    * a **named pipe** -- ``mode=ro`` blocks in ``open()`` with no bound;
    * a **unix socket** -- ``SQLITE_CANTOPEN``, bounded;
    * ``/dev/zero`` -- ``SQLITE_READONLY``, bounded;
    * a **directory** -- ``SQLITE_IOERR_READ``, "disk I/O error", bounded, and
      the one that made the read path publish the delete-your-state cure for a
      state directory that was in perfect condition (round one, adv M-4).

    Only the first blocks, so "not bounded" is false of three of the four and is
    not what the message says. What every member shares is that the path is not a
    regular file this build wrote.

    **A directory is a member here and not at the lock path**, which is why
    :func:`~theurian.infrastructure.sqlite.schema.irregular_shape` does not name
    one and :func:`_connect` adds it. At the lock path ``open()`` answers
    ``EISDIR`` and #520's branch publishes that exactly; here the driver answers
    "disk I/O error", which describes nothing an operator can act on.

    **Residual, recorded rather than closed -- and the first draft of this
    paragraph got its reach wrong** (round two, GATE-2). The path can be replaced
    between this ``stat`` and the ``connect``, the same window
    ``read_source_file`` records, and the earlier text dismissed it as "the same
    availability outcome by means this guard was never between them and". It is
    not the same outcome, and both halves were measured on this branch:

    * **Winnable.** Four workers opening the path while a fifth swapped a
      database and a named pipe at 4.7 swaps/second: one of the four was inside
      the open and still there when the run ended.
    * **It does not heal.** That worker was still parked 30 seconds after the
      artefact was removed *and* a healthy database put back. Deleting the
      database -- the "same outcome" the old sentence offered -- answers
      ``FileNotFoundError`` immediately and opens normally the moment the file
      returns. One is bounded and self-healing; the other holds its thread until
      the process exits.

    That thread is an admission permit in the daemon. **No disclosure**: nothing
    is read, and the caller is refused rather than served. The window cannot be
    closed here -- ``sqlite3.connect`` takes a path and no descriptor, so there is
    no ``fstat`` to move the question onto the way :meth:`WriteLock._open` does --
    so it is recorded with its precondition rather than claimed closed: a
    **racing writer** co-resident with the daemon, holding local write access to
    ``.theurian/state/`` at the instant of the open.

    **The reach has two regimes, and naming only the first is what round two
    caught** (#586). It was availability of the gate until restart. Now
    ``mcp/admission.py::AdmissionGate`` reclaims the accounting token of a hold
    past ``MAX_PERMIT_HOLD_SECONDS``, so while fewer than
    ``MAX_CONCURRENT_SEARCHES`` reclaims are outstanding the cost is a **bounded
    stall** -- measured 2026-09-06 with all four permits parked in a real
    reader-less-FIFO ``open()``, the first permit came back after 29.001 s and
    all four recovered, where the ``threading.BoundedSemaphore`` that stood there
    before was still refusing after 60.005 s. Once that many are outstanding the
    ceiling stops reclaiming and the gate **wedges for this residual's
    duration**, as the semaphore did; that is the deliberate trade, and
    ``mcp/admission.py`` records what reclaiming without a ceiling cost instead.
    The parked thread itself is unchanged -- nothing cancels it, and the second
    bullet above still describes it.

    Git carries no such mode (100644, 100755, 120000, 160000, 040000), so the
    artefact arrives from the machine and never from a clone.

    The path travels in the remedy and only its name in the message, the split
    :class:`WriteLockUnusableError` already makes: the remedy is the field a
    reader acts on, and the absolute path belongs in it once rather than in both.
    """

    def __init__(self, database_path: Path, shape: str) -> None:
        self.remedy = (
            f"Remove {database_path} and run `theurian migrate apply` to rebuild the state "
            f"from the Git-tracked migrations; `ls -l {database_path}` shows what is at the "
            f"path now. Everything under `.theurian/state/` is derived (ADR-0004), so "
            f"nothing authored is lost."
        )
        super().__init__(
            f"The state database path holds {shape}, not a file Theurian wrote, so "
            f"{database_path.name} was refused unopened. Theurian only ever creates a "
            f"regular file there, and nothing an open of {shape} could return would be "
            f"this database."
        )


def _database_path_shape(database_path: Path) -> str | None:
    """What is at the state-database path when it is not a regular file.

    :func:`~theurian.infrastructure.sqlite.schema.irregular_shape_at`'s answer,
    widened by one member: a **directory**. That function excludes directories
    because at the write-lock path ``open()`` answers ``EISDIR`` and #520's
    branch publishes it exactly -- but at *this* path the driver answers
    ``SQLITE_IOERR_READ``, "disk I/O error", which the read path then reported as
    a damaged database with a cure that deletes derived state (round one, adv
    M-4; measured 2026-09-06 through ``SqliteCanonicalStore``).

    ``is_dir()`` follows a symbolic link, and that is the wanted reading: what
    the open would land on is what the refusal should describe. A link *out* of
    the project is refused earlier, by ``ProjectPaths``' containment.
    """
    shape = irregular_shape_at(database_path)
    if shape is not None:
        return shape
    return "a directory" if database_path.is_dir() else None


def _connect(database_path: Path, *, read_only: bool) -> sqlite3.Connection:
    """The one place this module opens a state database.

    **One function rather than a connect at each call site, so the refusal above
    cannot be bypassed by adding another.**
    ``tests/unit/test_connection_faults.py::
    test_this_module_opens_a_state_database_in_exactly_one_place`` reads the
    syntax tree and fails on a second ``sqlite3.connect`` anywhere in this file,
    which is the only form of that claim that stays true -- an enumeration of the
    callers is a list someone maintains, and the guard it protects is one a
    direct-connect site walks straight past.

    ``read_only`` picks the access mode and nothing else. ``mode=ro`` so a read
    path cannot create or modify a database by accident -- a misconfigured caller
    then fails loudly instead of silently writing.

    **The URI comes from :func:`~theurian.infrastructure.sqlite.schema
    .read_only_uri` and not from an f-string**, which is what the read path did
    until round one. SQLite reads everything after ``#`` or ``?`` as URI syntax,
    so a project directory the operator named ``proj#1`` truncated the URI at the
    ``#``: measured 2026-09-06, the open landed on the sibling path ``.../proj``,
    *created* a 4096-byte SQLite file there -- outside the project, past every
    containment check, on a path ``mode=ro`` is supposed to make uncreatable --
    and then published the delete-your-state cure over a database that was
    perfectly healthy. Three spellings are legal in a POSIX filename and each
    breaks it differently; the escaping is the fix, and it is the same call the
    index readers and the findings store already made.
    """
    shape = _database_path_shape(database_path)
    if shape is not None:
        raise StateDatabaseNotAFileError(database_path, shape)
    if read_only:
        return sqlite3.connect(read_only_uri(database_path), uri=True, isolation_level=None)
    return sqlite3.connect(database_path, isolation_level=None)


def _configure(connection: sqlite3.Connection) -> None:
    for pragma in CONNECTION_PRAGMAS:
        connection.execute(pragma)
    connection.row_factory = sqlite3.Row


def _prepare(connection: sqlite3.Connection, database_path: Path, *, engine: bool = True) -> None:
    """Make a fresh connection usable, answering for what the file may hold.

    Both of these lines interpret bytes that came out of the database.
    ``_configure`` runs the PRAGMA loop, where `sqlite3` decodes SQLite's own
    error text and a corrupt schema makes that text invalid UTF-8;
    ``_assert_schema_version`` runs a `SELECT` against a table that may be
    missing and then `int()`s the cell it finds.

    Called from every opener of an existing database because the failure is a
    property of the file, not of the direction of travel. Measured with
    `schema_metadata.schema_version` overwritten by a sentinel: ``theurian index
    build`` -- which reads through the store, whose own guard covered it -- named
    a remedy, while ``migrate status`` and ``migrate apply`` raised ``ValueError:
    invalid literal for int() with base 10: '<the cell>'`` from here, uncaught,
    with the cell in the text and an empty JSON stdout.

    The scope stops short of ``BEGIN IMMEDIATE`` on purpose. Past that point a
    failure is the caller's statement against the caller's data -- a constraint
    violation, a conflicting write -- and reporting one of those as a damaged
    database would name the wrong cause and hand out a remedy that deletes the
    state.

    **The boundary this function draws is interpretation versus contention, not
    before-versus-after ``BEGIN IMMEDIATE``** (#484 round two). Reading it as the
    latter is what left contention converted here into a damaged-database
    verdict: both statements below run on the connection *before* the transaction
    opens, and both can meet another process holding the file. Two members were
    reproduced against the real CLI, each publishing the delete-your-state cure
    for a database in perfect condition:

    * a holder in ``PRAGMA locking_mode = EXCLUSIVE``, which the ``_configure``
      loop meets as ``database is locked``;
    * a database left in a rollback journal, where ``PRAGMA journal_mode = WAL``
      has to *change* the mode and takes the conflict itself.

    The predicate was already right -- :func:`_is_contention` returns ``True``
    for both -- and only its placement was wrong, so the classification moved
    ahead of the broad catch rather than being widened.

    **The permissions face joined it in the same position** (#530). A state
    directory this process may not write is not damage either: ``sqlite3.connect``
    succeeds, and then the pragma loop cannot create the ``-wal`` and ``-shm``
    files a WAL database keeps beside itself. Measured on both openers with
    ``.theurian/state/`` at ``0555`` and the database present, and it published
    "it is damaged … delete ``.theurian/state/``" over a file nothing had read.
    :func:`_is_a_read_only_directory` records why the key is the extended result
    code rather than the masked primary one.

    What still reaches :class:`StateDatabaseUnreadableError` is what this
    function is actually for: bytes that cannot be interpreted. The *file*
    permissions face never arrives here at all. A database at mode ``0000``
    fails at ``sqlite3.connect``, outside this conversion, and the CLI's own
    backstop grades it (measured 2026-09-06, ``SQLITE_CANTOPEN``). A state
    directory that refuses even the lookup never reaches this conversion either,
    and fails on each opener's own route (measured 2026-12-18 with the database's
    directory at mode ``000``).
    The read opener fails at :func:`open_read_connection`'s existence probe,
    which raises ``OSError``. The write opener fails in :func:`_connect`: on 3.13
    :func:`_database_path_shape`'s ``is_dir()`` raises ``PermissionError``, and
    on 3.14, where that probe answers ``False``, ``sqlite3.connect`` raises
    ``sqlite3.OperationalError``.
    """
    try:
        _configure(connection)
        _assert_schema_version(connection, database_path, engine=engine)
    except SchemaVersionMismatchError:
        # The header was interpreted *successfully* and said a number this build
        # does not support. It already names the same remedy family and carries
        # no cell, so re-wrapping it would replace a precise answer with a vague
        # one.
        raise
    except Exception as exc:
        # Ahead of the conversion, never inside it: neither a file another
        # process is holding nor a directory this process may not write is a
        # file this build cannot interpret, and each has a cure opposite to the
        # damaged-file one. Kept as one arm rather than an `except sqlite3.Error`
        # per class, so there is still exactly one place that decides a database
        # is unreadable.
        if isinstance(exc, sqlite3.Error):
            if _is_contention(exc):
                raise WriteTransactionBusyError(database_path, _PREPARING_A_CONNECTION) from exc
            if _is_a_read_only_directory(exc, database_path):
                raise StateDirectoryUnwritableError(database_path) from exc
        raise StateDatabaseUnreadableError(type(exc).__name__) from exc


def open_read_connection(database_path: Path) -> sqlite3.Connection:
    """Open a read connection, verifying the schema and engine versions first.

    **The chokepoint every read of canonical state passes through**, which is why
    #526's refusal is placed in the opener rather than in the commands that met
    it -- :func:`read_migration_history` aside, which reads the migration history
    alone through the same :func:`_prepare` minus the engine check. Read the
    *calls* rather than the mentions --
    ``git grep -n 'open_read_connection(' -- packages/theurian-core/src``.

    **No total is written here**, for the reason :class:`WriteLockUnusableError`
    records about its own: this paragraph quotes the key, so it is itself a hit,
    and a count beside it is wrong by having been written. It was "two lines" for
    one round and is three by the time you read this. What the key shows is the
    definition and ``store.py::SqliteCanonicalStore._conn`` -- one caller, which
    is why a guard here covers every consumer of the canonical store (the CLI's
    reads, the MCP tools, the retriever) rather than the ones a sweep happened to
    run.

    Raises:
        SchemaVersionMismatchError: If the database was written by another build.
        StateDatabaseNotAFileError: If the path holds a named pipe, a socket, a
            device or a directory -- anything that is not the regular file this
            build writes there (#526). The directory member is this opener's own:
            the shared shape vocabulary excludes it because the lock paths get
            ``EISDIR``, and ``mode=ro`` gets "disk I/O error" instead.
        StateDatabaseUnreadableError: If the file cannot be interpreted at all.
        StateDirectoryUnwritableError: If the directory holding it refuses the
            write preparing a connection needs (#530).
        WriteTransactionBusyError: If another process holds the file while the
            connection is prepared.
        FileNotFoundError: If the database does not exist (``ENOENT`` or
            ``ENOTDIR`` from the existence probe, nothing else).
        OSError: If :func:`theurian.security.existence.exists` cannot answer -- a
            state directory that denies the lookup (``EACCES``), an over-long
            name, a symbolic-link loop. Never reported as "missing".
        sqlite3.Error: If ``sqlite3.connect`` itself refuses -- a database file
            at mode ``0000``. Raised **before** the ``try`` below and so
            deliberately unconverted here (round one, adv LOW-1): the ``except``
            covers ``_prepare``, and widening it to the connect would put a
            second opinion beside the one ``store.py::_reading`` already forms
            for the one caller that reaches this function. What must not arrive
            this way is an artefact at the path -- that is refused by shape,
            above the connect.
    """
    if not exists(database_path):
        raise FileNotFoundError(f"No state database at {database_path}")

    connection = _connect(database_path, read_only=True)
    try:
        _prepare(connection, database_path)
    except Exception:
        connection.close()
        raise
    return connection


def read_migration_history(database_path: Path, project_id: str) -> list[sqlite3.Row]:
    """``migration_history`` alone, from a database another engine may have written (#853).

    The schema check still runs, and it alone fixes this table's form, so FR-K5
    keeps its evidence across an engine change. The connection, which skipped
    the engine check, never leaves this function: it returns the rows.
    """
    with closing(_connect(database_path, read_only=True)) as connection:
        _prepare(connection, database_path, engine=False)
        return connection.execute(
            "SELECT migration_id, checksum FROM migration_history WHERE project_id = ? "
            "ORDER BY sequence",
            (project_id,),
        ).fetchall()


def create_database(database_path: Path, state_hash: str, engine_version: int) -> None:
    """Create and initialise a new state database.

    Raises:
        FileExistsError: If one already exists. Overwriting would silently
            discard a state another process may be reading. An artefact that is
            not a regular file exists too, and is answered here rather than by
            :func:`_connect`'s shape refusal one line down -- the ``exists``
            check runs first, and "something is already at this path" is true and
            actionable for a named pipe as much as for a database.
    """
    if database_path.exists():
        raise FileExistsError(f"State database already exists: {database_path}")

    database_path.parent.mkdir(parents=True, exist_ok=True)

    connection = _connect(database_path, read_only=False)
    try:
        _configure(connection)
        connection.executescript(DDL)
        connection.execute(
            "INSERT INTO schema_metadata "
            "(id, schema_version, engine_version, state_hash, created_at) "
            "VALUES (1, ?, ?, ?, ?)",
            (SCHEMA_VERSION, engine_version, state_hash, datetime.now(UTC).isoformat()),
        )
    finally:
        connection.close()


def _assert_schema_version(
    connection: sqlite3.Connection, path: Path, *, engine: bool = True
) -> None:
    row = connection.execute("SELECT schema_version FROM schema_metadata WHERE id = 1").fetchone()
    if row is None:
        raise SchemaVersionMismatchError(path, found=0, expected=SCHEMA_VERSION)
    found = int(row["schema_version"])
    if not is_supported(found):
        raise SchemaVersionMismatchError(path, found=found, expected=SCHEMA_VERSION)
    if not engine:
        return
    # Read only past the schema check: another schema need not hold this column.
    row = connection.execute("SELECT engine_version FROM schema_metadata WHERE id = 1").fetchone()
    written = int(row["engine_version"])
    if written != MIGRATION_ENGINE_VERSION:
        raise EngineVersionMismatchError(path, found=written, expected=MIGRATION_ENGINE_VERSION)


class WriteLock:
    """An OS advisory lock serialising writers across processes.

    A lock file rather than a PID file, for the reason in ADR-0002: PIDs are
    recycled, so a stale PID file can name a live unrelated process. An advisory
    lock is released by the kernel when the holder exits, however it exits.

    The file carries no content in either direction -- nothing writes bytes into
    it and nothing reads them out -- which is why :meth:`_open` neither truncates
    it nor follows a link at its path (#481).
    """

    def __init__(self, lock_path: Path, timeout: float = WRITE_LOCK_TIMEOUT_SECONDS) -> None:
        self._path = lock_path
        self._timeout = timeout

    @contextmanager
    def held(self) -> Iterator[None]:
        self._prepare_the_directory()
        fileno = self._open()
        try:
            self._acquire(fileno)
            try:
                yield
            finally:
                fcntl.flock(fileno, fcntl.LOCK_UN)
        finally:
            os.close(fileno)

    def _prepare_the_directory(self) -> None:
        """Create the lock file's parent, converting a refusal like the open does.

        Split out of :meth:`held` so the acquisition has no step left that raises
        a bare ``OSError``. ``.theurian/runtime/`` is derived and git-ignored
        (ADR-0004), so it is routinely absent -- a fresh clone has never had one --
        and creating it is a real write into ``.theurian/`` rather than the
        ``EEXIST`` the same call makes on every run after the first. A
        ``.theurian/`` that refuses that write, or a regular file sitting where the
        directory belongs, therefore reached ``migrate apply --json`` as a Rich
        traceback with an empty machine channel: the same reporting failure #520
        removed from the ``open`` one line below, met one call earlier and found by
        a different key.

        The conversion says which call failed rather than reusing the open's
        wording. ``EACCES`` arrives from this ``mkdir`` and from the open's
        ``O_CREAT`` alike, so the errno cannot tell them apart and only this call
        site knows -- which is why ``creating_the_parent`` is passed here and
        nowhere else.

        ``findings build`` already graded this refusal through its own
        ``_lock_write_section``; that handler stays, because it also spans the body
        and the release, and it now receives a ``TheurianError`` that passes
        through it to the command's own handler with a cure naming the directory.
        """
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WriteLockUnusableError(self._path, exc, creating_the_parent=True) from exc

    def _open(self) -> int:
        """Open the lock file without following a link and without emptying it.

        The flag set is :data:`LOCK_OPEN_FLAGS`, which names each choice beside
        the measurement behind it; this docstring records the arguments.

        ``os.open`` rather than ``Path.open("w")``, for two independent reasons
        that the mode string got wrong at once (#481):

        * **No ``O_TRUNC``.** The lock file's bytes carry no meaning to anything
          here, so clearing them was never a step this class needed -- and
          truncation is what turns a mis-aimed open into data loss rather than
          into a harmless one.
        * **``O_NOFOLLOW``, and the refusal is the ``open`` itself.** A
          ``Path.is_symlink()`` check ahead of the open would be a decision about
          a path taken before the open acts on it, and the window between the two
          is a window an attacker with write access to ``.theurian/runtime/``
          picks. ``O_NOFOLLOW`` moves the decision into the kernel's own
          resolution of this call, where there is no window to pick.

        POSIX mandates ``ELOOP`` when ``O_NOFOLLOW`` is set and the final
        component is a symbolic link, and that is what this platform returns
        (measured on macOS 26.6: errno 62).

        **Why an ``ELOOP`` reaching the translation below is the final component,
        stated the way the measurements actually came out.** An earlier version
        of this paragraph said the ``mkdir`` in :meth:`held` "walks that prefix
        first and fails there", which is false as an unqualified claim
        (round one, three independent measurements):

        * An **ordinary prefix link** is not refused by either call.
          ``Path.mkdir(parents=True, exist_ok=True)`` succeeds through a
          directory symlink -- ``exist_ok`` consults ``is_dir()``, which follows
          it -- and ``O_NOFOLLOW`` constrains the *final component only*, so the
          open follows the prefix too and no ``ELOOP`` arises at all. Measured
          both ways.
        * A **chain long enough to exhaust ``SYMLOOP_MAX``** does produce
          ``ELOOP`` at this open, from the prefix -- measured, so the guard is
          not what the old sentence claimed. It never gets here: ``mkdir`` runs
          first over that same prefix and fails, with ``EEXIST`` when the lock's
          own parent is the chain head (measured on a 64-link chain and on a
          two-link cycle, both ``EEXIST``, not ``ELOOP``) and with ``ELOOP``
          deeper in.
        * So the inference holds by *ordering* rather than by errno: ``mkdir``
          resolves exactly this open's prefix and returns first, leaving only the
          final component able to raise ``ELOOP`` here -- and ``O_NOFOLLOW``
          makes that one refuse without following.

        **The bound on that argument, recorded rather than closed.**
        ``O_NOFOLLOW``'s atomicity covers the final component, not the prefix,
        and ``mkdir`` and ``open`` are two calls: an attacker who rewrites a
        prefix component between them defeats the ordering above, and two writers
        racing that rewrite take locks on two different files rather than
        contending for one. The refusal also misdescribes itself in that race: an
        ``ELOOP`` produced by the rewritten *prefix* is translated below as a
        symbolic link at the final component, so the error names the lock file
        while the culprit is a directory above it. Closing both needs ``openat``
        against a directory descriptor opened with ``O_NOFOLLOW`` at every level,
        which this class does not do.

        **A contained prefix link relocates the lock, and that is allowed.** With
        ``.theurian/runtime`` a symlink to another directory *inside* the tree,
        containment passes -- it is not an escape -- and the lock file is created
        at the link's target: measured, ``migrate apply`` exits 0 with a
        zero-byte ``write.lock`` there. Nothing is destroyed, and mutual
        exclusion survives because every process follows the same link to the
        same file. It is a relocation, not the truncation #481 is about.

        **The ``except`` below is unfiltered, so every errno this open returns
        becomes** :class:`WriteLockUnusableError` (#520). An earlier cut
        translated the ``ELOOP`` alone and re-raised the rest untouched, on the
        reasoning that no other errno is *this class* -- true of the message,
        false of the reporting contract. Three artefacts a clone or a bad umask
        delivers were measured on ``491bded6`` ending a ``--json`` command in a
        Rich traceback with **zero bytes on stdout and zero on stderr**: a
        directory at the lock path (``EISDIR``), a lock file at mode ``0000``
        (``EACCES``) and a ``.theurian/runtime/`` at mode ``0500`` refusing the
        ``O_CREAT`` (``EACCES`` again). Re-measured 2026-09-04 against the real
        CLI: each now exits 4 with a parseable ``{error, remedy}`` on stderr. What
        is *said* is decided by :class:`WriteLockUnusableError`, from the errno and
        from what is at the path.

        **A FIFO at the lock path used to reach no ``except`` at all, and
        :data:`LOCK_OPEN_FLAGS`'s ``O_NONBLOCK`` is what brings it here** (#526).
        ``O_WRONLY`` on a named pipe blocks in ``open()`` until a reader appears,
        and an ``except`` reads a return that never happens: measured 2026-09-04
        on macOS 26.6.2, CPython 3.13.3, still inside ``open()`` when a 2-second
        ``SIGALRM`` fired, and re-measured 2026-09-06 still blocked when a
        6-second kill fired. With ``O_NONBLOCK`` the same open returns ``ENXIO``
        at once, and the conversion below turns it into a document like every
        other artefact.

        The flag was not free to add, and what it cost was re-measured rather than
        argued (2026-09-06, same platform, the whole flag set): a fresh create
        still lands at mode ``0600`` and locks; a lock file left at mode ``0200``
        still opens, which is the constraint that chose ``O_WRONLY`` over
        ``O_RDWR`` above; mode ``0000`` still refuses ``EACCES``; a directory
        still refuses ``EISDIR``; a symbolic link still refuses ``ELOOP`` with its
        target's 49 bytes intact. ``O_NONBLOCK`` has no effect on the ``open`` of
        a regular file, and this class never reads or writes the descriptor it
        gets -- it only ``flock``s and closes it.

        **``O_NONBLOCK`` bounds the open; it does not decide what was opened, and
        the ``fstat`` below is what does** (round one, H-1). A named pipe with a
        *reader attached* takes ``O_WRONLY | O_NONBLOCK`` without complaint --
        measured 2026-09-06: the open returned a descriptor, ``flock`` then
        refused it with ``ENOTSUP``, and the refusal was published as
        :class:`WriteLockRefusedError` telling the operator to move the project
        off a filesystem that was APFS. Two things had to be true for that: the
        errno arm inferred a filesystem from a *descriptor* fault (see that
        class), and nothing had asked what the descriptor was.

        The question is put to the **descriptor** rather than to the path on
        purpose. ``irregular_shape_at(self._path)`` would answer about a name,
        and the name can be re-pointed between the answer and the open --
        the same window ``O_NOFOLLOW`` exists to remove for symbolic links.
        ``os.fstat`` asks the kernel about the object this call actually opened,
        so there is no window to pick and no second resolution of the path.

        **What is measured, and what is argued.** That the two questions differ
        on a real input is measured -- ``test_daemon.py::
        test_the_descriptor_and_the_path_disagree_after_the_open`` re-points the
        name behind an open descriptor and gets "a named pipe (FIFO)" from the
        ``fstat`` and ``None`` from the path. That *this* line must be the
        descriptor's is then argued from it: no input the suite plants separates
        them here, because every artefact it plants sits still, and separating
        them through this method means winning the swap against its own open --
        the race :class:`StateDatabaseNotAFileError` records as winnable but not
        reliable. So the choice is held by a structural pin,
        ``test_connection_faults.py::
        test_a_lock_opener_asks_the_descriptor_and_not_the_path``, which says
        that it is one.
        ``man flock`` on this platform documents ``EINVAL`` as "the argument fd
        refers to an object other than a file" and ``ENOTSUP`` as "the referenced
        descriptor is not of the correct type", which is the same fault reported
        one call later and with no way to say what the object was.

        A directory cannot reach the ``fstat``: ``O_WRONLY`` refuses one with
        ``EISDIR`` at the open, which is #520's artefact and its own sentence.

        The other calls :meth:`held` makes are the ``mkdir``, ``flock`` and
        ``os.close`` -- read them off that method, it is eleven lines. The
        ``mkdir`` is converted by :meth:`_prepare_the_directory` and ``flock`` by
        :meth:`_acquire`. What is left raising a bare ``OSError`` out of an
        acquisition is the two ``finally`` clauses in :meth:`held`, after the
        descriptor exists and the work is done -- **and the ``os.fstat`` below**,
        which the earlier version of this sentence did not name because it did not
        exist yet. A ``fstat`` on a descriptor this method has just opened has no
        measured failure mode, so it is recorded here rather than converted; the
        ``except BaseException`` beside it is about the *descriptor*, not about
        the message.
        """
        try:
            # 0o600 applies **only when this call creates the file**; a lock file
            # that already exists keeps the mode it was created with, including
            # the umask-derived 0o644 an earlier build left behind. Nothing here
            # chmods a file it did not create.
            fileno = os.open(self._path, LOCK_OPEN_FLAGS, 0o600)
        except OSError as exc:
            raise WriteLockUnusableError(self._path, exc) from exc
        # Everything between the open and the return closes the descriptor on the
        # way out. `BaseException`, not `Exception`: a `KeyboardInterrupt` landing
        # between these lines leaks it exactly as an error would, and a leaked
        # descriptor on a lock file is a lock this process still holds with
        # nothing left to release it -- `held` only reaches its `finally` for a
        # descriptor this method returned.
        try:
            shape = irregular_shape(os.fstat(fileno).st_mode)
            if shape is not None:
                raise WriteLockUnusableError(self._path, descriptor_shape=shape)
        except BaseException:
            os.close(fileno)
            raise
        return fileno

    def _acquire(self, fileno: int) -> None:
        """Take the lock, telling a holder apart from a refusal of the call (#423).

        The errno decides which, because ``flock`` reports both through
        ``OSError`` and only one of them is worth waiting for. Contention clears
        when the holder exits, so it polls; anything else is the filesystem or
        the descriptor refusing outright, and a poll spends the whole timeout to
        arrive at a diagnosis that was wrong when it started -- see
        :class:`WriteLockRefusedError`.

        The same discrimination ``daemon/instance.py::InstanceLock.acquire``
        already made against the identical call. The two disagreed until #423,
        and this was the loose one.
        """
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno not in CONTENTION_ERRNOS:
                    raise WriteLockRefusedError(self._path, exc) from exc
                if time.monotonic() >= deadline:
                    raise WriteLockTimeoutError(self._path, self._timeout) from None
                # Poll rather than block, so the timeout is honoured. 50 ms is
                # imperceptible next to a migration run and costs nothing.
                time.sleep(0.05)


def _open_transaction(database_path: Path) -> Iterator[sqlite3.Connection]:
    """The transaction body itself, with no opinion about the lock.

    Split out of :func:`write_transaction` (#468) so a caller that already
    holds ``lock_path`` -- ``migrate apply``'s single critical section, which
    now spans creation, this transaction, the provenance record and the
    pointer publish as one hold -- can run the identical connect/BEGIN
    IMMEDIATE/commit-or-rollback sequence without a second, nested
    acquisition of the same lock file. A process re-``open()``-ing and
    ``flock``-ing a lock file it is already holding self-blocks for the full
    timeout: ``flock`` locks an *open file description*, not a process or a
    path, so two separate ``os.open()`` calls from the same process are two
    separate descriptions that contend with each other exactly as two
    processes would.

    **Contention on the two statements this function issues itself is
    converted; the caller's own statements are not.** (Contention met *earlier*,
    while :func:`_prepare` makes the connection usable, is converted there --
    #484 round two; this paragraph is about the statements below it.) ``BEGIN IMMEDIATE`` and
    ``COMMIT`` are this function's, made on its own behalf, so a ``SQLITE_BUSY``
    arriving from either can say one thing only: another writer holds the
    database. That is a transient condition over an undamaged file, and left as
    a raw ``sqlite3.OperationalError`` it reached the CLI's ``(OSError,
    sqlite3.Error)`` backstops in the same net as a directory at the database
    path -- and was answered with the same delete-your-state cure (#484 round
    two).

    **Only one of the two arms is reached by anything that has been measured,
    and the other is kept deliberately** (pre-round-two sweep; measured
    2026-09-03 on SQLite 3.47.1). ``BEGIN IMMEDIATE`` is the driven case: primary
    ``SQLITE_BUSY``, reproduced across two OS processes and covered by
    ``test_a_transient_write_conflict_is_never_answered_by_deleting_the_state``.
    The ``COMMIT`` arm is believed **unreachable under this product's own
    ``journal_mode = WAL``** -- an attempt to force COMMIT-time contention with a
    live reader committed silently under WAL and reported ``SQLITE_BUSY`` only
    under ``journal_mode = delete``. It is kept for that rollback-journal edge
    and for robustness if the pragma ever changes, and it is recorded here as an
    arm no test drives rather than presented as a second measured path.

    The boundary is exactly the one :func:`_prepare` records for itself and for
    the same reason, read from the other side: past ``BEGIN IMMEDIATE`` a
    failure is "the caller's statement against the caller's data", which this
    function must not reinterpret. So the conversion wraps the two statements
    and not the ``yield`` between them -- a busy arriving from the caller's own
    write keeps travelling as the driver raised it.

    **That residue is believed unreachable under WAL, and the claim is scoped the
    same way the ``COMMIT`` arm's is.** Under ``journal_mode = WAL`` a connection
    that has completed ``BEGIN IMMEDIATE`` owns the database's write lock, so no
    later statement of the caller's can be refused for contention; and
    ``SQLITE_BUSY_SNAPSHOT``, the one contention code that arises past that point
    in general, needs a *deferred* read upgrading to a write, which this function
    never opens (:data:`_CONTENTION_RESULT_CODES` records that measurement).
    Under a rollback journal the argument is weaker and is **not** claimed
    closed: ``BEGIN IMMEDIATE`` takes only ``RESERVED`` there, and a
    mid-transaction cache spill has to upgrade to ``EXCLUSIVE``, which a live
    reader can refuse. That neighbour is unproven in both directions -- nothing
    here has produced it and nothing here rules it out -- and it is stated rather
    than folded into the WAL claim.
    """
    connection = _connect(database_path, read_only=False)
    try:
        _prepare(connection, database_path)
        _execute_own(connection, "BEGIN IMMEDIATE", database_path)
        try:
            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        else:
            _execute_own(connection, "COMMIT", database_path)
    finally:
        connection.close()


def _execute_own(connection: sqlite3.Connection, statement: str, database_path: Path) -> None:
    """Run one of :func:`_open_transaction`'s own statements, naming contention.

    ``ROLLBACK`` deliberately does not come through here. It runs only while an
    exception is already travelling, and replacing that exception with a report
    about the rollback would hide the failure the caller actually needs.

    **That exclusion is a recorded decision, not a pinned one.** Routing
    ``ROLLBACK`` through here as well would be indistinguishable from this shape
    under everything the suite and the pre-round-two sweep ran: no input was
    found that makes ``ROLLBACK`` fail while a caller's exception is in flight,
    so nothing goes RED on the difference. Stated so the next reader knows the
    reasoning is argued rather than measured.
    """
    try:
        connection.execute(statement)
    except sqlite3.Error as exc:
        if not _is_contention(exc):
            raise
        raise WriteTransactionBusyError(database_path, f"this transaction's `{statement}`") from exc


@contextmanager
def write_transaction(
    database_path: Path, lock_path: Path, *, already_locked: bool = False
) -> Iterator[sqlite3.Connection]:
    """Open an exclusive write transaction.

    The lock-holding write path: an OS advisory lock is taken on ``lock_path``
    and held for the duration of the transaction, so two processes that both
    enter here serialise. A caller that writes without entering is outside that
    guarantee -- ``CanonicalStore`` publishes its write methods directly, so
    exclusivity is held by convention at each call site (ADR-0018, amended in
    Milestone 5).

    ``already_locked`` is ``False`` for every caller except ``migrate apply``'s
    own composition-root code (#468), which acquires ``lock_path`` itself
    *before* calling in here, to hold it across writes this function does not
    otherwise see (database creation, the provenance record, the pointer
    publish). Passing ``True`` there skips this function's own acquisition --
    the caller already holds it -- and is a caller's assertion, not something
    this function verifies: passing ``True`` without actually holding the lock
    is a caller bug, the same class as writing through ``CanonicalStore``
    outside ``write_transaction`` at all. Every other caller -- the
    standalone ``migrate status`` read-modify path, ``propose accept``'s
    rehearsal against a throwaway database and lock file, any future direct
    caller -- takes the default and gets the same self-contained acquisition
    this function has always done.

    NFR-8: no external I/O inside. Read and hash content files *before* entering.

    Raises:
        StateDatabaseNotAFileError: If the database path holds a named pipe, a
            socket, a device or a directory (#526). Raised before the connect, by
            :func:`_connect`, so nothing was opened.
        StateDirectoryUnwritableError: If the directory holding the database
            refuses the write preparing a connection needs (#530). Raised before
            ``BEGIN IMMEDIATE``, over a database nothing has read.
        StateDatabaseUnreadableError: If the file cannot be interpreted far
            enough to start a transaction. Raised before ``BEGIN IMMEDIATE`` and
            never after it -- see :func:`_prepare`.
        WriteLockTimeoutError: If another holder keeps the advisory lock on
            ``lock_path`` past ``WRITE_LOCK_TIMEOUT_SECONDS``, the default this
            path takes. Raised before the database is opened, so no transaction
            has begun -- see :meth:`WriteLock._acquire`. Never raised when
            ``already_locked`` is ``True``, since no acquisition happens here.
        WriteLockRefusedError: If ``flock`` refuses the call for a reason that is
            not contention -- a filesystem that does not support it (#423). Raised
            in the same place and under the same ``already_locked`` condition as
            the timeout above, and it is the sibling that must not be confused
            with it: waiting cannot clear this one.
        WriteLockUnusableError: If the lock cannot be taken at all -- a
            symbolic link taking it would otherwise write through (#481), a
            directory at the path, a mode that denies this process, an unwritable
            ``runtime`` directory, or a ``.theurian/`` that refuses to create one
            (#520), or a named pipe, socket or device where the lock file belongs
            (#526; a *directory* there is the ``EISDIR`` arm above rather than a
            shape). Raised in the same place and never when ``already_locked`` is
            ``True``, for the same reason -- see :meth:`WriteLock._open` and
            :meth:`WriteLock._prepare_the_directory`.
        WriteTransactionBusyError: If another writer holds the database itself,
            which the advisory lock cannot mediate. Raised whatever
            ``already_locked`` says, since it comes from the transaction and not
            from the lock -- see :func:`_open_transaction`.
    """
    if already_locked:
        yield from _open_transaction(database_path)
        return
    with WriteLock(lock_path).held():
        yield from _open_transaction(database_path)
