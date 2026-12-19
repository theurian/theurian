"""The individual setup steps of §6.2, and the one step §6.2 predates.

Each step is a **probe** that reports what it found without changing anything,
and — where setup acts on the answer — an **apply** that makes that answer true.
Keeping them apart is what makes ``--dry-run`` the same code path as a real run,
and what lets the whole state machine be tested against a temporary home
directory.

A probe never writes. An apply is only ever reached for a step whose probe said
:attr:`StepStatus.MISSING` -- a conflicting step is never applied, whatever the
user approved, because approval here is consent to *proceed past* a conflict and
not consent to overwrite it (:class:`SetupRequest`, SEC-18).

**Several steps have no apply at all**, and are declared with an explicit
``None``. They exist to say what is undone and name the command that does it:
§6.2 rows 11-13 are `theurian init` and `theurian project register`, and setup
performs neither. Such a step names no paths in any arm, because ``paths`` is
read as "setup writes here" by the plan shown before consent and by the
changed-files list. It does not have to remember: :meth:`SetupService._probe`
drops them, the same way it takes criticality from the definition rather than
from the probe.
"""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import os
import platform
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from theurian.application.authorization import (
    DISCLOSURE_ORDER,
    ServingProfileError,
    load_serving_profile,
    serving_profile_path,
)
from theurian.application.project_service import (
    GITIGNORE_LINK_REMEDY,
    ProjectError,
    ProjectPaths,
    ProjectRegistry,
    locate_gitignore_block,
    render_gitignore_block,
)
from theurian.application.setup_context import SetupContext
from theurian.application.setup_withholding import (
    ANOTHER_DATA_DIRECTORY,
    failure_detail,
    unreadable_registry_summary,
    withheld_difference,
    withheld_registry_detail,
)
from theurian.domain.errors import SecurityError
from theurian.domain.extras import (
    DAEMON_EXTRA,
    DAEMON_EXTRA_REMEDY,
    DAEMON_INSTALLERS,
    DAEMON_MODULES,
    DAEMON_REINSTALL,
)
from theurian.domain.ports.daemon_manager import ServiceState
from theurian.domain.project import GITIGNORE_ENTRIES
from theurian.domain.setup import SetupStep, StepId, StepStatus
from theurian.security.env_file import (
    ENV_BLOCK_START,
    TOKEN_KEY,
    MalformedEnvBlockError,
    contains_current_block,
    contains_shadowing_assignment,
    merge_env_file,
)
from theurian.security.existence import exists, is_dir, is_file, is_symlink
from theurian.security.no_follow import (
    is_a_symbolic_link_refusal,
    open_for_reading_without_following_a_link,
    write_text_without_following_a_link,
)
from theurian.security.paths import is_world_accessible
from theurian.security.regular_file import (
    IrregularArtefactError,
    read_text_from_a_regular_file,
    shape_that_is_not_a_regular_file,
)
from theurian.security.tokens import MIN_TOKEN_LENGTH, TOKEN_ENV_VAR, generate_token

# The marker pair that used to be declared here as `PROFILE_BEGIN`/`PROFILE_END`
# now lives with the text it delimits, as
# :data:`~theurian.security.env_file.ENV_BLOCK_START`. Nothing ever read the
# constants here -- no step writes a shell profile -- while the claim attached to
# them, that only the block between them is rewritten, was false of the one file
# setup does write until #128.

_DATA_DIR_MODE: Final = 0o700

#: The mode ``<data_dir>/env`` is created with and re-asserted at. It names the
#: token's location and is meant to be sourced by its owner alone, so it takes
#: the token file's own mode rather than a derived artefact's ``0644``. Named
#: rather than repeated as a literal because the write and the ``chmod`` beside
#: it must not be able to drift apart.
_SECRET_FILE_MODE: Final = 0o600

#: How long to wait for a freshly started daemon to answer. Generous enough for
#: a cold start on a loaded machine, short enough that a daemon which will never
#: start does not hold up a person waiting on setup.
DAEMON_START_TIMEOUT_SECONDS: Final = 15.0
_POLL_SECONDS: Final = 0.2

#: Paths under `.theurian/` that are derived and must never be committed
#: (ADR-0004). `theurian init` writes these; setup only verifies them.
_REQUIRED_PROJECT_DIRS: Final = ("migrations", "knowledge", "state")


@dataclass(frozen=True, slots=True)
class Step:
    """One step, as a probe and an action."""

    step_id: StepId
    probe: Callable[[SetupContext], SetupStep]
    #: ``None`` for a step that only ever describes what it found. Absence
    #: rather than a do-nothing function, because the do-nothing function was
    #: indistinguishable from a real one at the call site: ``_apply`` called it,
    #: found no exception, and recorded CHANGED -- so three steps that write
    #: nothing reported five files as modified and journalled them as applied.
    #: A step with no action is now something the runner can see.
    #:
    #: Deliberately **not** defaulted. A default makes ``Step(id, probe)``
    #: type-check, so an edit that drops a real action produces a plausible
    #: degraded run instead of the ``Missing positional argument "apply"`` that
    #: catches it before anything is committed. Every report-only step spells
    #: the ``None`` out.
    apply: Callable[[SetupContext], None] | None
    #: A failure here halts the run rather than degrading it. Inert on a
    #: step whose ``apply`` is ``None``: nothing there can fail, and
    #: `_blocking_conflicts` consults only PLATFORM and CORE_PRESENT. Set
    #: anyway, because it records what §6.2 says the step *is* rather than what
    #: today's runner happens to read -- a step that later gains an action must
    #: not acquire halt authority silently along with it.
    critical: bool = True


# -- 1. Platform ------------------------------------------------------------


def probe_platform(_: SetupContext) -> SetupStep:
    """macOS and Linux are the 1.0 targets.

    Windows is refused up front rather than half-installed: the instance lock is
    POSIX ``fcntl``, and a setup that "succeeded" into a daemon that cannot
    enforce single-instance would be worse than a clear refusal.
    """
    supported = sys.platform == "darwin" or sys.platform.startswith("linux")
    if supported:
        return SetupStep(
            step_id=StepId.PLATFORM,
            status=StepStatus.SATISFIED,
            summary=f"{platform.system()} {platform.machine()} is supported.",
        )
    return SetupStep(
        step_id=StepId.PLATFORM,
        status=StepStatus.CONFLICTING,
        summary=f"{platform.system()} is not supported yet.",
        detail=(
            f"Theurian 1.0 targets macOS and Linux. The single-instance lock uses "
            f"POSIX fcntl, which {platform.system()} does not provide. See "
            f"packaging/windows/README.md."
        ),
    )


# -- 2. Core present --------------------------------------------------------


def _missing_daemon_modules() -> tuple[str, ...]:
    """Which of the ``daemon`` extra's modules this interpreter cannot import.

    ``find_spec`` rather than ``import``, because importing ``uvicorn`` and the
    MCP SDK costs around 430 ms and this runs inside ``setup`` and ``doctor``.

    A raise counts as missing alongside the documented ``None``. ``find_spec``
    returns ``None`` for a module that was never installed -- the case a bare
    install produces -- and raises for a package whose parent is absent or whose
    ``sys.modules`` entry has no ``__spec__``. Both mean the same thing to the
    caller, and letting the second escape would abort setup with an import
    traceback in place of the sentence written for it.
    """
    missing: list[str] = []
    for name in DAEMON_MODULES:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(name)
    return tuple(missing)


def _is_runnable_absolute_path(candidate: Path) -> bool:
    """Whether ``candidate`` is an absolute path to a regular file marked executable.

    Exactly those three things, and **not** "a service manager could exec this".
    That stronger claim was written here and is false: five shapes satisfy all
    three predicates and still fail to exec, measured on macOS --

    ===================================================  =======================
    shape                                                ``execve`` answers
    ===================================================  =======================
    0755 script whose shebang names a removed binary     ENOENT
    0755 console script whose shebang is a dangling link ENOENT
    0755 text with no shebang                            ENOEXEC
    0755 zero-byte file                                  ENOEXEC
    0755 Linux ELF on macOS                              ENOEXEC
    ===================================================  =======================

    All five are file *format* and shebang, which no ``stat`` can see. Nothing
    short of running the thing separates them, and running it would still be a
    check-to-use race, so the predicate is stated at the width it actually has.

    Deliberately not ``exists()``: that is true of a directory, and it resolves
    a relative name against whatever directory setup happened to run in, while
    the string is written verbatim into a launchd plist or a systemd unit.
    ``is_file`` also rejects FIFOs, dangling symlinks, symlink loops and
    directories, which is what it earns its place for.
    """
    return candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK)


def probe_core(context: SetupContext) -> SetupStep:
    """Whether Core is installed *and* can do what the rest of the plan needs.

    Two things, because the step's name is read as one. The executable has to be
    nameable by an absolute path -- the service unit invokes it that way, since
    launchd and systemd start with a PATH that is not the user's, so an
    installation reachable only through a shell alias or a virtualenv on
    ``PATH`` produces a service that cannot start.

    **Three shapes reported ``satisfied`` that no service manager could start**,
    all measured: a bare name, which ``exists()`` resolves against the current
    working directory; a *directory*, which ``exists()`` is also true of; and a
    regular file without the executable bit. The last two survived the first fix
    for #49, which is why the check names three predicates rather than the one
    the summary happened to mention.

    What that check establishes is narrower than "Core will start", and
    :func:`_is_runnable_absolute_path` records the five shapes that pass it and
    still fail to exec. This step does not close that gap and does not claim to;
    a Core in any of those states could not have run the ``setup`` command that
    is asking.

    ``is_file`` **and** ``os.access(X_OK)``, because neither alone is enough and
    each admits precisely what the other rejects: ``X_OK`` is true of a
    directory, where the bit means "searchable", and ``is_file`` is true of a
    0644 file. Both follow symlinks on purpose -- ``uv tool install`` and
    ``pipx`` put a symlink on ``PATH`` pointing into the tool's virtualenv, and
    that is what ``shutil.which`` hands back, so ``lstat`` semantics here would
    reject every real installation.

    ``_executable()`` resolves before it returns and ``shutil.which`` answers
    ``None`` for all three shapes, so no shipped caller reaches them today. The
    requirement is still the check's to state rather than its current caller's
    -- the same argument that closed the bare-name case, applied to the rest of
    it (#49).

    And the ``daemon`` extra has to be present. That arm exists because the path
    check alone reported ``satisfied`` for ``uv tool install theurian`` -- the
    command every install surface names -- whose very next ``theurian daemon
    start`` failed with ``ModuleNotFoundError: No module named 'uvicorn'``
    (#78). A step that asserts presence by finding a file was making a claim
    about the flow that follows it, and every remaining step in that flow either
    serves the daemon or connects a client to it.

    ``CONFLICTING`` rather than ``MISSING``, which makes this one of the two
    conflicts consent cannot buy past: setup stops and writes nothing. Measured
    on the other branch -- a bare install ran through to ``DEGRADED`` and left an
    env file, a service unit and an MCP entry behind, so the machine ended with a
    registered service that fails on every start. "Leaves nothing worth
    installing around it" is what that set is for.

    **The extra is checked in this interpreter; the path is checked on disk.**
    They are the same installation whenever ``_executable()`` resolved
    ``theurian`` to the process running setup, which is every ordinary
    invocation, and not when a *different* ``theurian`` comes first on ``PATH``.
    Recorded rather than closed: nothing here can import from another
    installation's site-packages, and the alternative -- shelling out to the
    named executable on every ``doctor`` run -- buys a subprocess to cover the
    case of a user who already has two Cores.
    """
    executable = Path(context.executable) if context.executable else None
    if executable is None or not _is_runnable_absolute_path(executable):
        return SetupStep(
            step_id=StepId.CORE_PRESENT,
            status=StepStatus.CONFLICTING,
            summary="Could not determine an absolute path to the theurian executable.",
            detail=(
                f"The daemon service must invoke Theurian by absolute path, because a "
                f"service manager starts with a PATH that is not your shell's. Install "
                f"Theurian with `{DAEMON_INSTALLERS[0]}` or `{DAEMON_INSTALLERS[1]}`."
            ),
        )

    missing = _missing_daemon_modules()
    if missing:
        return SetupStep(
            step_id=StepId.CORE_PRESENT,
            status=StepStatus.CONFLICTING,
            summary=f"Core is installed, but without its `{DAEMON_EXTRA}` extra.",
            detail=(
                f"Everything setup does from here serves the daemon or connects a client "
                f"to it, and {', '.join(missing)} cannot be imported. "
                f"{DAEMON_EXTRA_REMEDY} Then run `theurian setup` again."
            ),
        )

    return SetupStep(
        step_id=StepId.CORE_PRESENT,
        status=StepStatus.SATISFIED,
        summary=f"Core is installed at {context.executable}.",
    )


# -- 3. Artifact integrity --------------------------------------------------


def probe_artifact_integrity(_: SetupContext) -> SetupStep:
    """§6.2 row 3: verify the installed artifact against the release manifest.

    Theurian does not do it, and this step's business is to say so. Setup never
    downloads or installs Core -- it runs from the very artifact it would have to
    check -- and no code in the package hashes one and compares it to a published
    checksum. A step that reported ``satisfied`` without checking anything would
    be a false assurance about supply chain integrity (T-16), so the gap is
    published as ``NOT_APPLICABLE`` rather than hidden.

    **The premise is a property of Theurian, deliberately never one of the
    world.** These strings previously read "No signed release manifest exists
    yet; nothing to verify against" and "Artifact verification arrives with the
    first tagged release". Both were true when they were written and both turn
    false at the first ``core-v*`` tag, which publishes ``SHA256SUMS`` and a
    CycloneDX SBOM on the GitHub release: the summary would tell every user not
    to bother checking a record that is sitting in front of them -- cancelling
    the only mitigation they have -- and the detail would become an overdue
    promise. One function ships on both sides of that boundary, so it asserts
    nothing the boundary moves. The schedule belongs to an issue, which has an
    owner; a string does not.
    """
    return SetupStep(
        step_id=StepId.ARTIFACT_INTEGRITY,
        status=StepStatus.NOT_APPLICABLE,
        summary="Theurian does not verify the artifact it is running from.",
        detail=(
            "Setup never downloads or installs Core, and no code in Theurian compares an "
            "installed artifact against a checksum. Checking a download against the "
            "checksums published with it is a manual step, tracked at "
            "https://github.com/theurian/theurian/issues/39 (T-16)."
        ),
    )


# -- 4. Data directory ------------------------------------------------------


def probe_data_directory(context: SetupContext) -> SetupStep:
    """Whether the data directory is there, is a directory, and is private.

    Three questions, because the summary was published for two. ``exists()`` is
    true of a *regular file*, and ``is_world_accessible`` answers whatever that
    file's mode says -- so a 0600 file at this path satisfied a step whose
    summary reads "exists with private permissions", and ``token``,
    ``token-storage`` and ``env-file`` then went on to write *inside* it while
    the run reported CONVERGED.

    The not-a-directory arm goes ahead of the mode check rather than after it. A
    0666 file answers the world-accessible question true and would be reported
    as "mode 0666, readable by other users" beside "Tighten it to 0700" -- a
    remedy that leaves a file at the path with a tidier mode and nothing else
    fixed.

    CONFLICTING rather than MISSING, because setup replaces nothing it did not
    create (SEC-18): what is there is somebody's file, and ``missing`` is the
    status that would have setup act on it.

    **The symlink arm goes ahead of ``exists()``, scoped to the shapes that
    crash ``apply`` (#362, round-one adjudication (A) -> (B)).** A dangling link
    and a self-referential one make the bare ``directory.exists()`` answer
    ``False`` (``ENOENT``/``ELOOP``) -- measured -- and ``apply_data_directory``'s
    ``mkdir(parents=True, exist_ok=True)`` then raises ``FileExistsError``:
    ``exist_ok`` suppresses the error only for a real directory at the path, not
    for a link sitting in its place. The bare call is kept on purpose: the
    converted :func:`~theurian.security.existence.exists` below would raise on
    the self-referential link and replace this cure with "Could not check". On
    CPython 3.14 the bare call also answers ``False`` for a link whose target
    is unreachable (``EACCES``, ``EIO``, ``ENAMETOOLONG``). That lands in this
    same arm, which setup never applies, so nothing is created or changed
    through the link.

    **A symlink to a real directory falls through on purpose.** The
    ``is_symlink()`` arms :func:`probe_token` and :func:`probe_token_storage`
    carry guard a *leaf*: a link at the token's own name is write-through onto
    whatever it names, and refusing to mint or read through it is the whole
    fix. A symlinked *data directory* is a different root cause -- dir-
    indirection, not leaf-write-through -- because every later step still
    writes *inside* whatever directory the link names, never over the link's
    own bytes. And :func:`~theurian.infrastructure.secrets.file_store.default_data_dir`
    never calls ``.resolve()`` on ``THEURIAN_DATA_DIR`` -- the only
    ``.resolve()`` in that module is an unrelated running-directory comparison
    -- so a symlinked ``THEURIAN_DATA_DIR`` reaches this probe, and every step
    after it, exactly as ``THEURIAN_DATA_DIR`` set to the link's target
    directly would. Setup also writes at the invoking user's own privilege
    only, with no setuid path anywhere in this flow. So a symlink to a real,
    private directory gets the identical verdict a direct env-var set to that
    same directory gets, and it falls through to the ordinary arms below:
    ``satisfied`` for a private real directory, the mode arm for a
    world-accessible one, "not a directory" for a symlink to a file.

    **Recorded decision (round one, (A) -> (B)):** an earlier version of this
    arm refused every symlink shape, including one pointing at a real, private
    directory, for consistency with the token precedent above. The security
    round measured the two as different root causes -- the two paragraphs
    above -- and narrowed the refusal to the shapes that crash ``apply``.

    **A residual (A) would have closed, accepted here as LOW.** An attacker
    with write access to the data directory's *parent* can still plant a
    symlink at the data-dir path aimed at a directory the user owns, so that
    ``apply_data_directory``'s ``chmod 0700`` lands on that victim rather than
    on anything Theurian created. That is not quite the equivalence above --
    the direct-env-var route needs control of the environment, this one needs
    only parent-write -- but the foothold it needs is already catastrophic
    (such an attacker can rewrite the user's files directly, with no help from
    setup), and the harm is a *restrictive* chmod alone: no disclosure, no
    escalation, at most a contrived denial of service against a directory the
    user already owns. The plant need not even be *timed* against the apply: a
    symlink already in place aimed at a *world-accessible* directory takes the
    ``is_world_accessible`` mode arm below (which reads through the link) and
    publishes ``MISSING``, so ``apply`` then ``chmod``s the link's target with no
    window at all -- the same world-accessible-directory arm, and the same
    accepted harm, that #610 records for a real directory; #610's fix (refusing
    such a directory rather than tightening it) would close this race-free route
    and the real-directory case together. The other route -- a symlink at an
    otherwise-absent path, planted between probe and apply -- is instead a
    timing window nothing in the plan/apply split can close in general, the same
    window
    :meth:`SetupService._apply` records for every step (``setup_service.py``,
    the comment above ``before = _snapshot(planned.paths)``) -- so closing this
    one narrow case would not close the class, and (A) bought it only at the
    cost of refusing the legitimate symlinked-data-dir configuration this
    change restores.
    """
    directory = context.data_dir
    if is_symlink(directory) and not directory.exists():
        return SetupStep(
            step_id=StepId.DATA_DIRECTORY,
            status=StepStatus.CONFLICTING,
            summary=f"{directory} is a symbolic link.",
            detail=(
                f"{directory} is a symbolic link, not the data directory Theurian "
                f"created. Setup never replaces a file it did not create -- move it "
                f"aside; setup then creates the directory with mode 0700."
            ),
        )
    if not exists(directory):
        return SetupStep(
            step_id=StepId.DATA_DIRECTORY,
            status=StepStatus.MISSING,
            summary=f"{directory} does not exist.",
            action=f"Create {directory} with mode 0700.",
            paths=(str(directory),),
        )
    if not directory.is_dir():
        return SetupStep(
            step_id=StepId.DATA_DIRECTORY,
            status=StepStatus.CONFLICTING,
            summary=f"{directory} exists but is not a directory.",
            detail=(
                "Setup never replaces a file it did not create. Move it aside; setup then "
                "creates the directory with mode 0700."
            ),
        )
    if is_world_accessible(directory):
        mode = directory.stat().st_mode & 0o777
        return SetupStep(
            step_id=StepId.DATA_DIRECTORY,
            status=StepStatus.MISSING,
            summary=f"{directory} is mode {mode:04o}, readable by other users.",
            action=f"Tighten {directory} to 0700.",
            paths=(str(directory),),
        )
    return SetupStep(
        step_id=StepId.DATA_DIRECTORY,
        status=StepStatus.SATISFIED,
        summary=f"{directory} exists with private permissions.",
    )


def apply_data_directory(context: SetupContext) -> None:
    context.data_dir.mkdir(parents=True, exist_ok=True, mode=_DATA_DIR_MODE)
    context.data_dir.chmod(_DATA_DIR_MODE)


# -- 5 & 6. Token and its storage -------------------------------------------


def _a_planted_artefact(step_id: StepId, path: Path, auth_dir: Path) -> SetupStep | None:
    """The step to publish when the token's name holds a pipe, socket or device.

    ``None`` when it holds a regular file, a directory or nothing -- the three
    the probes below already answer for themselves.

    **One function for both probes, because the arm they had was one probe's**
    (#586). Each reached ``if not path.is_file()`` next, which answers ``False``
    for a named pipe, so a planted artefact was published as ``MISSING`` -- "No
    local access token yet" and "The token file does not exist yet", measured
    2026-09-06 through ``theurian doctor --json`` against a 0600 pipe at
    ``<data_dir>/auth/mcp-token``. Both sentences are false, and ``MISSING`` is
    the status that makes ``setup`` *act*: acting means minting into that name,
    which ``FileSecretStore.set`` now declines, so the run would end in a failed
    step describing a write nobody asked for. That is the same reason the symbolic
    link arm above each of them chose ``CONFLICTING``.

    ``lstat``, so the answer is about the name itself. It runs *after* the
    ``is_symlink()`` arm and never sees a link, which is what keeps the two
    refusals from competing for the same artefact.

    **The vocabulary is the verdict one, and asking the stall one is what round
    two found** (H-3). This called ``unbounded_shape``, which deliberately does
    not name a **directory** -- correct for "will a read of this wait", wrong for
    "is a file what is there". A ``mkdir`` at the token's name, one command for
    the same actor who could plant a pipe, therefore fell straight through to the
    ``is_file()`` arm below and was published as ``missing``: "No local access
    token yet", over an artefact sitting at that path, with ``MISSING`` being the
    status that makes ``setup`` try to mint into it.
    """
    try:
        shape = shape_that_is_not_a_regular_file(path.lstat().st_mode)
    except OSError:
        # Nothing there, or a name whose directory denies the lookup. Both are
        # the probes' own cases and neither is this one's to pre-empt.
        return None
    if shape is None:
        return None
    return SetupStep(
        step_id=step_id,
        status=StepStatus.CONFLICTING,
        summary=f"The token file is {shape}.",
        detail=(
            f"{path} is {shape}, not the token file Theurian wrote; `ls -ld {path}` shows "
            f"what is at the path now. Remove it and run `theurian auth rotate` to mint a "
            f"fresh token. Something with write access to {auth_dir} put it there, so "
            f"check that directory's permissions (it should be 0700)."
        ),
        paths=(str(path),),
    )


def probe_token(context: SetupContext) -> SetupStep:
    """Whether a local access token is present, and whether it is Theurian's.

    **The ``lstat`` runs before anything that follows the link**, the same arm
    :func:`probe_token_storage` carries and for the same reason (security round
    two, H-A). ``is_file()`` and ``read_text()`` both follow, so with a link at
    the token's name pointing at an attacker-owned file of at least
    ``MIN_TOKEN_LENGTH`` characters this step published ``satisfied`` -- measured
    2026-09-05, and a shorter target reached the "too short" arm instead, which
    is the same read-through wearing a different verdict.

    CONFLICTING rather than MISSING, for the reason recorded on
    :func:`probe_token_storage`'s own arm: ``MISSING`` is the status that makes
    setup *act*, and acting here means ``apply_token`` minting into the link --
    which ``FileSecretStore.set`` refuses, so the run would end in a failed step
    describing a write nobody asked for. The cure is a person removing a link
    they did not create.

    This step and ``token-storage`` are deliberately two probes over one file:
    this one is about *what the token is*, that one about *who can read it*. The
    link defeats both, so both refuse it, and neither can be relied on to cover
    the other -- ``token-storage`` was already refusing while this one answered
    ``satisfied``.
    """
    path = context.auth_dir / TOKEN_KEY
    if is_symlink(path):
        return SetupStep(
            step_id=StepId.TOKEN,
            status=StepStatus.CONFLICTING,
            summary="The token file is a symbolic link.",
            detail=(
                f"{path} is a symbolic link, not the token file Theurian wrote, so this "
                f"step cannot say what token is in use -- reading it would report on "
                f"whatever the link names. Remove it with `rm {path}` and run `theurian "
                f"auth rotate` to mint a fresh token. Something with write access to "
                f"{context.auth_dir} put it there, so check that directory's permissions "
                f"(it should be 0700), and treat any token in use since it appeared as "
                f"compromised."
            ),
        )
    planted = _a_planted_artefact(StepId.TOKEN, path, context.auth_dir)
    if planted is not None:
        # Before the `is_file()` arm, which answers `False` for a named pipe and
        # would report an absent token over a planted one (#586) -- and before the
        # `read_text` below, which would wait on it.
        return planted
    if not is_file(path):
        return SetupStep(
            step_id=StepId.TOKEN,
            status=StepStatus.MISSING,
            summary="No local access token yet.",
            action="Generate a 256-bit token with the system CSPRNG.",
            paths=(str(path),),
        )
    # The bounded reader, for the window the arms above leave (#586 round two,
    # M-7): every check before this one asks the *name*, and a co-resident
    # process can put a named pipe there between the last of them and this
    # read. `Path.read_text` would then hold `theurian doctor` with no bound;
    # this refuses by descriptor and the caller's `OSError` handling grades it.
    if len(read_text_from_a_regular_file(path).strip()) < MIN_TOKEN_LENGTH:
        return SetupStep(
            step_id=StepId.TOKEN,
            status=StepStatus.CONFLICTING,
            summary="The stored token is too short to be the one Theurian generates.",
            detail=(
                f"{path} holds fewer than {MIN_TOKEN_LENGTH} characters. Rotate it "
                f"with `theurian auth rotate` rather than having setup replace it, "
                f"so every configured client is updated deliberately."
            ),
        )
    return SetupStep(
        step_id=StepId.TOKEN,
        status=StepStatus.SATISFIED,
        summary="A local access token is present. Never regenerated by setup (ADR-0011).",
    )


def apply_token(context: SetupContext) -> None:
    """Mint a token only if there is none.

    Never regenerates: silently replacing a token breaks every configured client
    at once, with no explanation. Rotation is explicit (ADR-0011).
    """
    if asyncio.run(context.secrets.get(TOKEN_KEY)) is None:
        asyncio.run(context.secrets.set(TOKEN_KEY, generate_token()))


def _a_permissive_auth_directory(auth_dir: Path) -> SetupStep | None:
    """The step to publish when ``auth/`` grants group or other anything.

    ``None`` when it grants neither, which is the satisfied case its caller
    answers. Extracted from :func:`probe_token_storage` when #586 added the
    planted-artefact arm above it and the function reached seven exits; the two
    branches here were already one subject -- the *directory*'s mode -- while
    everything left in the caller is about the token file itself.

    **Two arms, and the split is the write bit.** ``is_world_accessible`` is
    ``st_mode & 0o077``, which includes write. A directory another user can write
    is a substitution surface (#573): they can unlink the token and drop in their
    own 0600 file, which every probe reads as satisfied, and tightening the mode
    does not undo a swap that may already have happened -- so that arm asks for
    rotation. A merely *readable* directory never made the token's contents
    readable, so its cure is the ``chmod`` alone.

    The *symlink* half of that surface is closed and does not belong in either
    sentence: ``FileSecretStore`` opens with ``O_NOFOLLOW`` on both sides and
    refuses rather than minting through -- or reading back through -- a planted
    link (#371, and the read side from security round one), and the
    ``is_symlink()`` arm at the top of the caller reports one rather than stating
    it away. The substitution above is what is left, and it is why the write arm
    survived that fix rather than being deleted with it.
    """
    if not is_world_accessible(auth_dir):
        return None
    directory_mode = auth_dir.stat().st_mode & 0o777
    if directory_mode & 0o022:
        return SetupStep(
            step_id=StepId.TOKEN_STORAGE,
            status=StepStatus.CONFLICTING,
            summary="The token's directory is writable by group or other.",
            detail=(
                f"{auth_dir} is mode {directory_mode:04o}; tighten it with "
                f"`chmod 0700 {auth_dir}`. A writable directory lets another "
                f"user replace the token file, so rotate it with `theurian auth "
                f"rotate` as well -- tightening the mode does not undo a substitution "
                f"that may already have happened."
            ),
        )
    return SetupStep(
        step_id=StepId.TOKEN_STORAGE,
        status=StepStatus.CONFLICTING,
        summary="The token's directory grants group or other access.",
        detail=(
            f"{auth_dir} is mode {directory_mode:04o}; tighten it with "
            f"`chmod 0700 {auth_dir}`. Rotation is not asked for here: "
            f"the token file's own bits grant nothing to group or other, so the "
            f"directory's mode never made its contents readable."
        ),
    )


def probe_token_storage(context: SetupContext) -> SetupStep:
    """Which permission bits the token file and its directory grant (SEC-4).

    The check is ``st_mode & 0o077 == 0`` on the file and on the directory
    holding it. The satisfied summary used to read "stored 0600 inside a 0700
    directory", which is a *different* claim: a 0400 token passes the check and
    falsifies the sentence, and no mode here was ever compared to 0600 at all.

    **The sentence says permission bits, and claims nothing wider.** "Not
    accessible to other local users" was the same overclaim one step further
    out, because mode bits are not the only thing that grants access. A macOS
    ACL overrides them: a 0600 token carrying a ``group:everyone allow read``
    entry -- inherited from the directory it was created in, or set by hand with
    ``chmod +a`` -- reported ``satisfied`` under that wording (measured). This
    probe never asks for an ACL and cannot say what one would grant, so what it
    publishes is the thing it measured. That line is what an operator quotes in
    a security review.

    **Three conflicts, and two of them are an exposed credential.** A
    world-accessible *file* has been readable, and tightening the mode restores
    the permissions rather than the secrecy -- so that arm names `theurian auth
    rotate`. A file whose own bits are clean inside a *readable* directory is a
    different fact: the directory's mode never made the token's contents
    readable, so the remedy is only to tighten the directory, and rotation is not
    asked for. A *writable* directory is the third case, and it splits from the
    readable one because ``is_world_accessible`` is ``st_mode & 0o077`` -- which
    includes the write bits. A directory another user can write is not a listing
    exposure: they can unlink the token and drop in their own 0600 file, which
    every probe here then reads as satisfied. The credential may already have
    been substituted, and tightening the directory does not undo that -- so this
    arm asks for `theurian auth rotate` the way the readable-file arm does.

    **The symlink half of that surface is closed at the token's own name, and this
    paragraph used to name it as live.** Planting a link *at* ``mcp-token`` is what
    #371 was, and it had two directions: the next mint writing through it, and a
    later read handing back what the attacker had already put there.
    Four production sites access that file -- ``git grep -n "TOKEN_KEY" --
    packages/theurian-core/src``, filtered to the ones that open or stat it -- and
    each is closed by name rather than by a claim about the class:
    ``FileSecretStore.set`` and ``.get`` open with ``O_NOFOLLOW`` and refuse, and
    both :func:`probe_token` and this probe carry an ``is_symlink()`` arm that
    reports the plant instead of stat-ing through it. Naming three of the four is
    what an earlier version of this paragraph did, while ``probe_token`` was still
    publishing ``satisfied`` about an attacker-owned file (round two, H-A).

    That is the **final component** and nothing wider: a link
    at ``auth/`` itself is followed by every call here, the same prefix bound
    :mod:`theurian.security.no_follow` records
    ([#577](https://github.com/theurian/theurian/issues/577)). What is left inside
    the leaf's own scope is the substitution above (#573), which is a *different*
    mechanism -- an attacker's own regular file, indistinguishable from Theurian's
    by mode -- and it is why this arm survived that fix. The
    original single directory arm dropped rotation on the write bit too, telling
    an operator whose 0770 ``auth/`` an attacker could rewrite that nothing needed
    replacing.
    """
    path = context.auth_dir / TOKEN_KEY
    # `lstat` before anything that follows the link, and *before* the
    # `is_file()` arm below, which does follow it (security round one, HIGH-1).
    # With a link here naming an attacker-owned 0600 file, all three of this
    # probe's predicates passed -- `is_file()` true, target not world-accessible,
    # `auth` 0700 -- and the report read `satisfied` about a token somebody else
    # wrote. The store refuses to read or write through it now, so `doctor`
    # saying "converged" would be the one surface still claiming otherwise.
    #
    # CONFLICTING rather than MISSING, and that is the SEC-18 rule rather than a
    # preference: `MISSING` is the status that makes setup *act*, and acting here
    # means writing the token, which is the operation the store declines. The
    # remedy is a person removing a link they did not create.
    if is_symlink(path):
        return SetupStep(
            step_id=StepId.TOKEN_STORAGE,
            status=StepStatus.CONFLICTING,
            summary="The token file is a symbolic link.",
            detail=(
                f"{path} is a symbolic link, not the token file Theurian wrote. Anything "
                f"reading it gets whatever the link names, so remove it with `rm {path}` "
                f"and run `theurian auth rotate` to mint a fresh token. Something with "
                f"write access to {context.auth_dir} put it there -- check that directory's "
                f"permissions (it should be 0700), and treat any token in use since it "
                f"appeared as compromised."
            ),
        )
    planted = _a_planted_artefact(StepId.TOKEN_STORAGE, path, context.auth_dir)
    if planted is not None:
        # The same ordering :func:`probe_token` records, and for the same reason:
        # `is_file()` reports a named pipe as an absent token (#586).
        return planted
    if not is_file(path):
        return SetupStep(
            step_id=StepId.TOKEN_STORAGE,
            status=StepStatus.MISSING,
            summary="The token file does not exist yet.",
            action="Store the token as a 0600 file inside a 0700 directory.",
            paths=(str(path),),
        )
    if is_world_accessible(path):
        return SetupStep(
            step_id=StepId.TOKEN_STORAGE,
            status=StepStatus.CONFLICTING,
            summary="The token is readable by other local users.",
            detail=(
                f"{path} is mode {path.stat().st_mode & 0o777:04o}. Tightening the "
                f"mode is not enough once a credential has been exposed -- rotate it "
                f"with `theurian auth rotate`."
            ),
        )
    permissive = _a_permissive_auth_directory(context.auth_dir)
    if permissive is not None:
        return permissive
    return SetupStep(
        step_id=StepId.TOKEN_STORAGE,
        status=StepStatus.SATISFIED,
        summary="No group or other permission bits are set on the token file or its directory.",
    )


def apply_token_storage(context: SetupContext) -> None:
    apply_token(context)


# -- 6a. The deployment serving profile (#119, ADR-0025) ---------------------


def probe_serving_profile(context: SetupContext) -> SetupStep:
    """Which sensitivity ceiling this deployment serves, and whether it is honoured.

    The only security setting `doctor` did not look at, and the one that decides
    what every ``knowledge.search`` may return. A profile the loader refuses
    stops the daemon from starting and refuses every ``theurian index build``,
    and until this step existed the health check had nothing to say about either.

    **Three statuses, and none of them is ``MISSING``.** ``MISSING`` is
    ``would_change``, so `doctor` counts it a problem and exits 1 -- and an
    undeclared ceiling is the ordinary state of every deployment, cleared by no
    command Theurian ships. A permanent non-zero exit that nothing can clear is
    how a health check stops being read (§6.2), and
    ``test_doctor_names_a_remedy_for_every_problem`` would demand an ``action``
    naming a command that does not exist. So:

    - **not-applicable** -- no profile declared. Reported rather than omitted,
      with the level in force named, because an operator who has never opened
      that file has no other way to learn what their deployment withholds. This
      is ``probe_serena``'s shape: probed, found not to apply, and said so.
    - **satisfied** -- a profile is declared and honoured, and the summary names
      the ceiling. That is the split ``mcp/search.py``'s ``_PROFILE_MISMATCH``
      note defers here: a degraded search never names a level to an agent, and
      this is the operator at their own terminal.
    - **conflicting** -- the file is present and cannot be honoured. Never
      ``MISSING``: setup overwrites nothing it did not install, and this file is
      the operator's own (SEC-18), so what a conflict buys is consent to proceed
      past it. The detail carries the refusal's own remedy, which is the only
      text that says what would have worked.

    ``paths`` is empty on every arm, because no arm writes: setup neither creates
    a profile nor repairs one, and a path listed there is read as "setup would
    touch this" by the plan and by ``changedPaths``.

    The word from the file reaches ``detail`` on the conflicting arm only, and
    only when the report is not for publication. ``UnknownSensitivityCeilingError``
    echoes what it read -- deliberately, since an operator cannot fix a typo they
    cannot see -- and that is a value Theurian did not author, so
    ``doctor --report`` gets the type name instead (:func:`failure_detail`).
    """
    path = serving_profile_path(context.data_dir)
    try:
        profile = load_serving_profile(context.data_dir)
    except ServingProfileError as exc:
        return SetupStep(
            step_id=StepId.SERVING_PROFILE,
            status=StepStatus.CONFLICTING,
            summary=f"{path} does not declare a ceiling Theurian can honour.",
            detail=(
                failure_detail(exc, for_publication=True)
                if context.for_publication
                else f"{exc} {exc.remedy}".strip()
            ),
        )

    # `is_file` and never `exists`, which follows a symlink and answers False for
    # a dangling one -- the widening `load_serving_profile` was corrected for.
    # Reached only after a successful load, which leaves exactly two shapes: no
    # entry at all, or a regular file the loader read. Every other shape raised.
    if not path.is_file():
        return SetupStep(
            step_id=StepId.SERVING_PROFILE,
            status=StepStatus.NOT_APPLICABLE,
            summary=(
                f"No deployment serving profile is declared, so this deployment serves "
                f"{profile.ceiling.value} and below."
            ),
            detail=(
                f"Write one of {', '.join(level.value for level in DISCLOSURE_ORDER)} into "
                f"{path} at mode 0600 to declare a different ceiling, then rebuild each "
                f"project's index with `theurian index build`."
            ),
        )

    return SetupStep(
        step_id=StepId.SERVING_PROFILE,
        status=StepStatus.SATISFIED,
        summary=f"This deployment serves {profile.ceiling.value} and below.",
    )


# -- 7. Env reference -------------------------------------------------------


def probe_env_reference(context: SetupContext) -> SetupStep:
    """The file that exports the token by *reference* (SEC-5).

    The question is whether *the Theurian block* is current, not whether the
    file matches something. Comparing the whole file answered ``Missing`` for
    every user who had appended a line to it -- and the apply then rewrote the
    file from scratch, which is how a line somebody added disappeared with no
    diff and no backup (#128). §6.2 row 7 says "the Theurian-owned block only",
    and this is that sentence in both arms: what is compared, and what is
    written.

    Blind to the lines around the block, but not to what they appear to *do*: a
    line below it assigning the same variable is what the shell keeps, so the
    arm that finds one reports the block current and says so rather than
    claiming the file exports the token by reference.

    That arm rests on a heuristic.
    :func:`~theurian.security.env_file.contains_shadowing_assignment` recognises
    the direct assignment forms and no others, and its docstring tabulates the
    shapes that evade it and the one that trips it. Both sentences this step
    publishes therefore say the line *appears* to assign: a shape the heuristic
    misses leaves the final arm's "exports it by reference" standing, which is
    the failure this step inherits and does not close.
    """
    path = context.env_file
    if not exists(path, follow_symlinks=False):
        return SetupStep(
            step_id=StepId.ENV_REFERENCE,
            status=StepStatus.MISSING,
            summary=f"{path} does not exist.",
            action=f"Write {path}, exporting {TOKEN_ENV_VAR} from the token file.",
            paths=(str(path),),
        )

    try:
        content = _read_env_file(path)
        current = contains_current_block(content, context.data_dir)
    except (IrregularArtefactError, OSError) as exc:
        shape = _refused_env_shape(exc)
        if shape is None:
            raise
        return SetupStep(
            step_id=StepId.ENV_REFERENCE,
            status=StepStatus.CONFLICTING,
            summary=f"{path} is {shape}, not the env file Theurian writes.",
            detail=_env_refusal(path, context.data_dir, shape),
        )
    except MalformedEnvBlockError as exc:
        # Not a difference setup can resolve: the markers are what tells it
        # which lines are its own. Reported as a conflict, which is never
        # applied -- so the file is left exactly as its owner left it, and the
        # detail says what to do about it (SEC-18).
        return SetupStep(
            step_id=StepId.ENV_REFERENCE,
            status=StepStatus.CONFLICTING,
            summary=f"The Theurian block in {path} is not delimited.",
            # Marker text and the path only. Every other byte of that file was
            # written by somebody else, and `doctor --report` publishes this.
            detail=f"{path}: {exc}",
        )

    if not current:
        return SetupStep(
            step_id=StepId.ENV_REFERENCE,
            status=StepStatus.MISSING,
            summary=f"The Theurian block in {path} is missing or out of date.",
            action=f"Rewrite the Theurian-owned block in {path}. Other lines are left as they are.",
            paths=(str(path),),
        )

    if contains_shadowing_assignment(content):
        # Satisfied, because the block *is* current and applying this step would
        # write the same bytes -- and reported, because the machine may well not
        # export what the block says. Not a conflict: a conflict asks the user
        # for consent to proceed past it, and there is nothing here setup wants
        # to do. `SetupService` turns this detail into a warning, which is what
        # ends a real run DEGRADED instead of CONVERGED and what puts it in
        # `doctor`'s payload.
        return SetupStep(
            step_id=StepId.ENV_REFERENCE,
            status=StepStatus.SATISFIED,
            summary=(
                f"The Theurian block in {path} is current, but a later line appears to override it."
            ),
            # The path, the variable and the marker -- all Theurian's own text.
            # Not the offending line: `doctor --report` publishes this, and
            # somebody wrote that line for their own reasons. Which also means
            # the reader cannot see what was matched, so the sentence has to
            # carry its own uncertainty rather than lean on them checking.
            detail=(
                f"A line below the block in {path} appears to assign {TOKEN_ENV_VAR} again, "
                f"and a shell keeps the last assignment it reads. Theurian does not edit "
                f"lines outside its markers: remove that line, or move it above "
                f"{ENV_BLOCK_START!r}, for the block's value to be the one your shell exports."
            ),
        )

    return SetupStep(
        step_id=StepId.ENV_REFERENCE,
        status=StepStatus.SATISFIED,
        summary=f"{path} exports {TOKEN_ENV_VAR} by reference.",
    )


def _read_env_file(path: Path) -> str:
    """The env file exactly as it is on disk, ``\\r`` bytes and all.

    ``newline=""`` on the *read*, which is half of a byte-for-byte promise that
    the write cannot keep on its own: universal newline translation turns every
    ``\\r\\n`` into ``\\n`` before the merge ever sees the file, so a rewrite of
    the block silently rewrote the line endings of lines it does not own -- and
    a ``\\r`` inside a quoted value, ``export GREETING="hello\\rworld"``, came
    back as a newline that splits the assignment in two. Measured on a CRLF file
    through the real ``SetupService``: two ``\\r`` bytes in, zero out.

    **Refuses a link and every non-regular shape**, as the writer and
    ``auth rotate``'s reader do (#1042): a link is not read through, and a named
    pipe at ``<data_dir>/env`` does not hold this read for a writer that never
    comes.
    """
    fd = open_for_reading_without_following_a_link(path)
    try:
        handle = os.fdopen(fd, encoding="utf-8", newline="")
    except BaseException:
        os.close(fd)  # fdopen refuses a directory without taking the descriptor
        raise
    with handle:
        return handle.read()


def _refused_env_shape(exc: OSError) -> str | None:
    if isinstance(exc, IrregularArtefactError):
        return exc.shape
    if exc.errno == errno.EISDIR:
        return "a directory"
    return "a symbolic link" if is_a_symbolic_link_refusal(exc) else None


def _env_refusal(path: Path, data_dir: Path, shape: str) -> str:
    return (
        f"{path} is {shape}, not the env file Theurian writes, so the block was not "
        f"written and nothing outside {data_dir} was touched. `ls -ld {path}` "
        f"shows what is at the path now. Remove it and run `theurian setup` again; "
        f"something with write access to {data_dir} put it there, so check "
        f"that directory's permissions (it should be 0700)."
    )


def apply_env_reference(context: SetupContext) -> None:
    """Rewrite the Theurian-owned block, leaving every other line alone (#128).

    Read, merge, then write -- in that order, and the order is the point. The
    merge is computed before the file is opened, so a failure to read it, or a
    file whose markers cannot be delimited, leaves the original untouched
    rather than truncated. What cannot be deferred is the truncation the write
    itself performs, so the merged content exists in full before the ``open``
    that shortens the file to nothing.

    **In place, rather than written beside and renamed over.** Not because a
    rename cannot be made atomic here -- ``os.replace`` onto ``path.resolve()``
    keeps a symlink into a dotfiles repository pointing where it pointed, which
    is what the note here used to deny. The reasons are the ones a rename brings
    with it: the temporary file needs write permission in the *target's*
    directory, which a read-only dotfiles checkout does not give; a failure
    between the write and the rename leaves that temporary file behind in a
    directory whose whole contents a person curates; and a rename replaces the
    inode, so any hard link to this file stops following it. An in-place write
    trades atomicity for those three, and the trade is recorded rather than
    inherited.

    **A buffered writer and not a bare ``os.write``**, for the reason
    :meth:`~theurian.application.setup_service.SetupService._journal` adopted
    one: ``write(2)`` may write fewer bytes than it was handed and return that
    count without raising, and a short write here now destroys lines Theurian
    did not author. :class:`io.BufferedWriter` loops until the buffer is empty
    and raises what the flush or the close hit, which reaches the runner as a
    failed step instead of a silently truncated file.
    """
    path = context.env_file
    path.parent.mkdir(parents=True, exist_ok=True, mode=_DATA_DIR_MODE)
    # 0600 from the moment it is created: the file names the token's location,
    # and its whole purpose is to be sourced by its owner alone. `newline=""` is
    # what the writer already passes, for the reason `_read_env_file` passes it:
    # what this writes is what the merge produced, byte for byte.
    #
    # **Through `no_follow`'s writer since #586.** This was the builtin `open`
    # with an opener carrying the creation mode and nothing else -- no
    # `O_NOFOLLOW`, no `O_NONBLOCK` -- so a symbolic link at `<data_dir>/env`
    # was followed *out of the data directory* and the victim it named was
    # truncated and overwritten at exit 0 (measured), and a named pipe there held
    # the open with no bound. The shared writer carries both flags and asks the
    # descriptor its shape, and it takes the same creation mode.
    try:
        existing = _read_env_file(path) if exists(path, follow_symlinks=False) else None
        merged = merge_env_file(existing, context.data_dir)
        write_text_without_following_a_link(path, merged, mode=_SECRET_FILE_MODE)
    except (IrregularArtefactError, OSError) as exc:
        # The refusal is graded here rather than left to the runner's
        # `except Exception`, which records `f"{type(exc).__name__}: {exc}"` --
        # measured as `OSError: [Errno 62] Too many levels of symbolic links`,
        # a sentence naming nothing an operator can do. A `SecurityError` reaches
        # the same recorder with a cure in it.
        shape = _refused_env_shape(exc)
        if shape is None:
            raise
        raise SecurityError(_env_refusal(path, context.data_dir, shape)) from exc
    # Re-asserted, because the mode above is ANDed with the umask and because a
    # file an earlier version created keeps whatever mode it was given. Safe to
    # follow: the write above has just refused every non-regular shape and every
    # link at this name.
    path.chmod(_SECRET_FILE_MODE)


# -- 8. Daemon service ------------------------------------------------------


def probe_daemon_service(context: SetupContext) -> SetupStep:
    service = context.service
    if service is None:
        return SetupStep(
            step_id=StepId.DAEMON_SERVICE,
            status=StepStatus.NOT_APPLICABLE,
            summary="This platform has no user-scoped service manager.",
            detail=(
                "Theurian works without one: start the daemon with "
                "`theurian daemon start --foreground`. Nothing was installed."
            ),
        )

    status = asyncio.run(service.status())
    if status.state is ServiceState.NOT_INSTALLED:
        return SetupStep(
            step_id=StepId.DAEMON_SERVICE,
            status=StepStatus.MISSING,
            summary=f"No {service.platform_id} service is registered.",
            action=f"Install a user-scoped {service.platform_id} service. No root is required.",
            paths=(_service_path(context),),
        )

    directory = str(context.data_dir)
    # Both called through the port rather than reached with `getattr`. A manager
    # missing `differing_keys` used to answer `None` silently, which published a
    # withholding sentence naming no field at all.
    difference = service.differs_from_installed(port=context.port, data_directory=directory)
    if difference:
        return SetupStep(
            step_id=StepId.DAEMON_SERVICE,
            status=StepStatus.CONFLICTING,
            summary="A service is registered with a different definition.",
            detail=(
                withheld_difference(
                    _service_path(context),
                    service.differing_keys(port=context.port, data_directory=directory),
                )
                if context.for_publication
                else difference
            ),
        )
    return SetupStep(
        step_id=StepId.DAEMON_SERVICE,
        status=StepStatus.SATISFIED,
        summary=f"A user-scoped {service.platform_id} service is registered.",
    )


def apply_daemon_service(context: SetupContext) -> None:
    if context.service is None:  # pragma: no cover - probe reports NOT_APPLICABLE
        return
    asyncio.run(context.service.install(port=context.port, data_directory=str(context.data_dir)))


def _service_path(context: SetupContext) -> str:
    """Where this platform's service definition lives.

    Still ``getattr``, unlike the two comparison calls beside it, because the
    attribute genuinely differs by platform -- ``plist_path`` or ``unit_path`` --
    and neither is on the port. It fails to ``""``, which reaches a report as a
    sentence missing its subject rather than as a disclosure, so it is left for
    the milestone that gives :class:`DaemonManager` a definition path.
    """
    service = context.service
    for attribute in ("plist_path", "unit_path"):
        path = getattr(service, attribute, None)
        if path is not None:
            return str(path)
    return ""  # pragma: no cover - both adapters expose one


# -- 9 & 10. Daemon running, single instance --------------------------------


def probe_daemon_running(context: SetupContext) -> SetupStep:
    """Whether anything healthy answers on the one address this run probes.

    ``context.health()`` asks ``127.0.0.1:<port>`` and nothing else, so every
    sentence here names that address. "No daemon is running" was a claim about
    the whole machine drawn from one probe of one port, and it is wrong in the
    state operators actually hit: a daemon serving this data directory on
    *another* port holds ``daemon.lock``, so `doctor` sent the reader to start a
    second one that ``theurian daemon start`` then refuses as a duplicate (#93).
    """
    if context.health() is not None:
        return SetupStep(
            step_id=StepId.DAEMON_RUNNING,
            status=StepStatus.SATISFIED,
            summary=f"A daemon is answering on 127.0.0.1:{context.port}.",
        )
    if context.service is None:
        return SetupStep(
            step_id=StepId.DAEMON_RUNNING,
            status=StepStatus.NOT_APPLICABLE,
            summary=(
                f"Nothing is answering on 127.0.0.1:{context.port}, and this platform "
                f"has no service manager."
            ),
            detail="Start it with `theurian daemon start --foreground`.",
        )
    return SetupStep(
        step_id=StepId.DAEMON_RUNNING,
        status=StepStatus.MISSING,
        summary=f"Nothing is answering on 127.0.0.1:{context.port}.",
        action="Start the service that was just registered.",
    )


def apply_daemon_running(context: SetupContext) -> None:
    """Start the service, then wait for it to actually answer.

    Without the wait, the verification pass re-probes health microseconds after
    the start command returns -- long before the daemon has bound its port -- so
    a perfectly healthy install would report ``degraded`` almost every time.
    Asking the service manager to start something and having something answer
    are separate events, and setup reports the second.
    """
    if context.service is None:  # pragma: no cover - probe reports NOT_APPLICABLE
        return
    asyncio.run(context.service.start())

    deadline = time.monotonic() + DAEMON_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if context.health() is not None:
            return
        time.sleep(_POLL_SECONDS)


def probe_single_instance(context: SetupContext) -> SetupStep:
    """Confirms the reuse guarantee holds after everything above ran.

    Never repairs. Two daemons on one data directory is a state to report, not
    one to resolve by killing something that may belong to another session
    (ADR-0002).

    **The silent arm says outright what it did not look at**, and this step is
    where that matters most, because duplicate daemons are its whole subject. "No
    daemon is running, so there is nothing to be duplicated" is exactly the
    conclusion one silent port does not support: a second daemon serving this
    data directory on another port holds its lock and answers a different
    address, and this check never asked (#93).
    """
    health = context.health()
    if health is None:
        return SetupStep(
            step_id=StepId.SINGLE_INSTANCE,
            status=StepStatus.NOT_APPLICABLE,
            summary=(
                f"Nothing is answering on 127.0.0.1:{context.port}, so single-instance "
                f"cannot be assessed from here. A daemon serving this data directory on "
                f"another port would not be seen by this check."
            ),
        )

    running_dir = str(health.get("dataDir", ""))
    if running_dir and Path(running_dir).resolve() != context.data_dir.resolve():
        # The other daemon's directory came off the wire from a process this one
        # does not own, so it is a path the local context never held and no
        # anchor in `cli/setup_commands._redacted` can reach. Which directory it
        # is only matters on the terminal of the person who has to go and stop
        # it; a reader of a public issue needs to know that it is not this one.
        served = ANOTHER_DATA_DIRECTORY if context.for_publication else running_dir
        return SetupStep(
            step_id=StepId.SINGLE_INSTANCE,
            status=StepStatus.CONFLICTING,
            summary="The daemon on this port serves a different data directory.",
            detail=(
                f"Port {context.port} is held by a Theurian serving {served}, not "
                f"{context.data_dir}. Nothing was changed: stop it deliberately, or "
                f"run this daemon on another port."
            ),
        )
    return SetupStep(
        step_id=StepId.SINGLE_INSTANCE,
        status=StepStatus.SATISFIED,
        summary="Exactly one daemon serves this data directory.",
    )


# -- 11 & 12 & 13. The repository -------------------------------------------


def probe_project_registered(context: SetupContext) -> SetupStep:
    """Whether this repository is registered -- or, honestly, that it cannot be told.

    Uses :meth:`ProjectRegistry.ids_for_root`, not a hand-rolled scan of
    ``load()``: a malformed entry names no root path, so there is no way to tell
    whether it is *this* directory's own registration -- the same impossibility
    ``ids_for_root`` itself refuses on rather than guesses. A scan of ``load()``
    would have silently skipped that entry and reported ``MISSING`` beside a
    remedy that cannot work: registering while an unreadable entry might hold
    this very root's id is refused by :meth:`ProjectRegistry.register`, and the
    step this report is shown on is the first screen a person reads when
    something is broken.

    Every summary here names the repository by its **whole path**, never by
    ``root.name``. `doctor --report` redacts by substituting known paths, and a
    bare directory name is not a path: it survived every anchor and published
    the repository's name into output meant for a public issue (O-3). The full
    path redacts to ``<repository>`` and, unredacted, says which checkout --
    which is the more useful answer to "not registered where?" anyway.
    """
    root = context.project_root
    if root is None:
        return SetupStep(
            step_id=StepId.PROJECT_REGISTERED,
            status=StepStatus.NOT_APPLICABLE,
            summary="Not inside a Git repository; nothing to register.",
        )

    registry = ProjectRegistry.default(context.data_dir)
    try:
        found = registry.ids_for_root(root)
    except ProjectError as exc:
        # `paths` is left empty, unlike a MISSING step's: this step never writes
        # to `registry.path`, whatever the user decides, so listing it there
        # would claim setup "would touch" a file it only ever reads.
        return SetupStep(
            step_id=StepId.PROJECT_REGISTERED,
            status=StepStatus.CONFLICTING,
            summary=unreadable_registry_summary(registry, root),
            detail=(
                withheld_registry_detail(registry)
                if context.for_publication
                else f"{exc} {exc.remedy}".strip()
            ),
        )
    if found:
        return SetupStep(
            step_id=StepId.PROJECT_REGISTERED,
            status=StepStatus.SATISFIED,
            summary=f"{root} is registered.",
        )
    # `paths` is empty for the same reason it is empty above: this step has no
    # apply, so setup never writes `registry.path` whatever the user decides.
    # Naming it there put the file in the plan's "would be created or modified"
    # list and then in `changed_paths`, for a run that only ever read it.
    #
    # The location moves into the summary rather than being dropped. It is the
    # one fact here that is not recoverable from the rest of the step, and
    # `paths` was carrying it by accident -- somebody asking "not registered
    # *where*?" was the only reader that field served honestly.
    return SetupStep(
        step_id=StepId.PROJECT_REGISTERED,
        status=StepStatus.MISSING,
        summary=f"{root} has no entry in {registry.path}.",
        action="Register this repository. Run `theurian project register`.",
        critical=False,
    )


def probe_project_layout(context: SetupContext) -> SetupStep:
    directory = context.theurian_dir
    if directory is None:
        return SetupStep(
            step_id=StepId.PROJECT_LAYOUT,
            status=StepStatus.NOT_APPLICABLE,
            summary="Not inside a Git repository.",
        )
    missing = [name for name in _REQUIRED_PROJECT_DIRS if not is_dir(directory / name)]
    if missing:
        # No `paths`: `init` creates these, not setup. The summary already names
        # every directory that is absent, so nothing a reader needs is lost by
        # keeping them out of a list that means "setup would write this".
        return SetupStep(
            step_id=StepId.PROJECT_LAYOUT,
            status=StepStatus.MISSING,
            summary=f"{directory} is missing {', '.join(missing)}.",
            action="Create the missing directories. Run `theurian init`.",
            critical=False,
        )
    return SetupStep(
        step_id=StepId.PROJECT_LAYOUT,
        status=StepStatus.SATISFIED,
        summary=f"{directory} has the expected layout.",
    )


def probe_gitignore(context: SetupContext) -> SetupStep:
    """Whether the managed block is there and current (ADR-0004, O-2).

    The predicate is **block identity**, not entry presence: exactly one
    well-formed marker pair, and the span between the markers byte-for-byte the
    block `theurian init` writes. That is deliberately the same question
    :func:`ensure_gitignore` answers when it decides whether to rewrite, and it
    is asked through the same two functions so the two cannot drift.

    Entry presence was the old check, over the whole file, and a substring is not
    a rule (#87). Two files satisfied it while Git ignored nothing: every entry
    prefixed with ``!``, which is the syntax for *un*-ignoring, and every entry
    prefixed with ``# ``, which is the syntax for not writing a rule. Measured
    against the first, ``git check-ignore .theurian/state/index.db`` exits 1
    while the step reported ``satisfied`` -- so ADR-0004's derived artifacts and
    ADR-0028's deliberately machine-local `.theurian/proposals-local/` were
    committable on a machine `doctor` called converged.

    A third file satisfied it for a reason that is not a disclosure: the managed
    entries written by hand, with no markers. Those rules do ignore what they
    name. What is wrong there is the *next* `theurian init`, which finds no block
    to rewrite, appends its own, and leaves the file carrying two lists that
    drift apart with nothing to say so -- which is why block identity is a
    **different question** than "is it ignored", and the step says so in its own
    sentence.

    **Different, and not strictly stronger.** The residual runs the other way
    too, because block identity is blind to everything outside the markers. Two
    inputs are ``satisfied`` here while ``git check-ignore
    .theurian/state/index.db`` exits 1 (both measured):

    - the current block, followed further down the same file by
      ``!.theurian/state/`` -- the negation re-includes the directory, and the
      derived artifacts inside it with it;
    - the current block alone, beside a nested `.theurian/.gitignore` holding
      ``!state/`` -- a file this step never opens.

    Recorded rather than closed here, because what settles the actual guarantee
    is not a wider read of ignore files: it is asking Git what is *tracked*.
    Issue #64 owns that check -- ``git ls-files`` over the derived artifacts --
    and it answers "is a derived artifact in the repository" for every way one
    can get there, negation patterns and a `git add -f` alike.

    HIGH-2 (#49) is the same class one step earlier and stays closed by
    construction: a stale block -- every project initialised before ADR-0028
    added `.theurian/proposals-local/` -- is not the rendered block, and the
    summary names the entry a re-run brings in.

    ``newline=""`` on the read is load-bearing. `ensure_gitignore` reads and
    writes with it so a CRLF file is not silently rewritten end to end, and it
    *does* rewrite a CRLF block (measured, ``changed=True``); a universal-newline
    read here would find the rendered block in what it read and report satisfied
    for a file every `theurian init` changes.
    """
    root = context.project_root
    if root is None:
        return SetupStep(
            step_id=StepId.GITIGNORE,
            status=StepStatus.NOT_APPLICABLE,
            summary="Not inside a Git repository.",
        )
    gitignore = root / ".gitignore"
    # Ahead of `is_file()`, which follows the link and answers `True` about the
    # *target*. Round one, three reviewers converging: a clone carrying a tracked
    # mode-120000 `.gitignore` made this step read the block through the link and
    # publish `satisfied` -- from `theurian doctor` and from `theurian setup
    # --dry-run` alike -- for a repository where Git ignores nothing at all. Git
    # refuses a symlinked `.gitignore` outright rather than following it
    # (measured: "unable to access '.gitignore': Too many levels of symbolic
    # links", `git check-ignore .theurian/state/` exits 1, and one `git add -A`
    # then tracks `.theurian/`), so the file this step was reading is not the
    # file Git reads. Its own verdict was the most confident thing in the report.
    if is_symlink(gitignore):
        return SetupStep(
            step_id=StepId.GITIGNORE,
            status=StepStatus.MISSING,
            summary=(
                f"{gitignore} is a symbolic link. Git does not follow one, so nothing "
                f"in it ignores the derived artifacts however it reads."
            ),
            # Never `_gitignore_missing`'s action, which says to run `theurian
            # init` -- and `init` refuses this file rather than repairing it
            # (`ensure_gitignore`), so that instruction returns the reader to
            # where they started. The two acts are `GITIGNORE_LINK_REMEDY`'s, in
            # its order: look at what the link names, then replace it.
            action=GITIGNORE_LINK_REMEDY.format(path=gitignore),
            critical=False,
        )
    if not is_file(gitignore):
        return _gitignore_missing(
            f"{gitignore} does not exist, so nothing ignores the derived artifacts."
        )

    # `errors="surrogateescape"`, or a `.gitignore` holding one non-UTF-8 byte
    # raises `UnicodeDecodeError` here -- caught only by `SetupService._probe`'s
    # generic net, which reports `conflicting`, "Could not check gitignore." and
    # demands consent over an encoding artefact the file's own rules never
    # touch (#367). Surrogate-escaping never fails to decode, so this step goes
    # back to answering the question it is about -- block identity -- for a file
    # `ensure_gitignore` reads and rewrites the same way.
    content = gitignore.read_text(encoding="utf-8", newline="", errors="surrogateescape")
    try:
        span = locate_gitignore_block(content, gitignore)
    except ProjectError:
        # The refusal's own text is not published: it names the marker line and
        # the path, both Theurian's, but the remedy it carries tells the reader
        # to re-run `theurian init` -- and that command refuses a file in this
        # state. The action here says what to repair instead.
        return SetupStep(
            step_id=StepId.GITIGNORE,
            status=StepStatus.MISSING,
            summary=(
                f"{gitignore}'s Theurian block markers are malformed; "
                f"`theurian init` refuses the file in this state."
            ),
            action="Repair the Theurian block markers by hand, then run `theurian init`.",
            critical=False,
        )

    if span is None:
        return _gitignore_missing(
            f"{gitignore} has no Theurian block. Rules written by hand are not evaluated here."
        )
    return _managed_block_verdict(gitignore, content[span[0] : span[1]])


def _managed_block_verdict(gitignore: Path, managed: str) -> SetupStep:
    """What to say about a well-formed block that is or is not the current one.

    *managed* is the span between the markers, and every question below is asked
    of it alone -- never of the whole file. An entry below the end marker ignores
    what it names today and is not in what the next `theurian init` rewrites, so
    crediting it would report a block as complete that comes back incomplete,
    leaving the user's own line as the only thing ignoring an ADR-0028 directory
    in a file they may reasonably tidy.
    """
    if managed == render_gitignore_block():
        return SetupStep(
            step_id=StepId.GITIGNORE,
            status=StepStatus.SATISFIED,
            summary=f"{gitignore}'s Theurian block is present and current.",
        )
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in managed]
    if missing:
        return _gitignore_missing(
            f"{gitignore}'s Theurian block is out of date: it does not ignore {', '.join(missing)}."
        )
    return _gitignore_missing(
        f"{gitignore}'s Theurian block differs from the one `theurian init` writes."
    )


def _gitignore_missing(summary: str) -> SetupStep:
    """One MISSING step, whichever way the block is not the current one.

    Several summaries share the status and the same action, because a file that
    is absent, one that is silent, one whose block is stale and one whose block
    was edited are different things to be told and the reader acts on them
    differently. The malformed-marker arm is MISSING too and deliberately does
    *not* come through here: `theurian init` refuses a file in that state, so its
    action is to repair the markers by hand rather than to re-run the command.

    The path is named in every summary: `init` appends the block and setup only
    ever reads the file, so this step names no ``paths`` -- which is how a
    `.gitignore` that was never created came to be reported as one setup had
    modified.
    """
    return SetupStep(
        step_id=StepId.GITIGNORE,
        status=StepStatus.MISSING,
        summary=summary,
        action="Add the Theurian block to .gitignore. Run `theurian init`.",
        critical=False,
    )


# -- 14 & 15. The MCP connection --------------------------------------------


def probe_mcp_connection(context: SetupContext) -> SetupStep:
    config = context.mcp_config
    if not config.is_available():
        return SetupStep(
            step_id=StepId.MCP_CONNECTION,
            status=StepStatus.NOT_APPLICABLE,
            summary="Claude Code is not installed; there is no MCP entry to add.",
            detail=(
                "Theurian serves any MCP client. Point yours at "
                f"{context.connection.url} with an Authorization header."
            ),
        )

    difference = config.difference(context.connection)
    if difference:
        return SetupStep(
            step_id=StepId.MCP_CONNECTION,
            status=StepStatus.CONFLICTING,
            summary="Claude Code already has a different `theurian` MCP entry.",
            detail=(
                withheld_difference(
                    f"The Theurian MCP entry in {config.path}",
                    config.differing_keys(context.connection),
                )
                if context.for_publication
                else difference
            ),
        )
    if config.installed_entry() is None:
        return SetupStep(
            step_id=StepId.MCP_CONNECTION,
            status=StepStatus.MISSING,
            summary="Claude Code has no `theurian` MCP entry.",
            action=(
                f"Add an HTTP MCP server at {context.connection.url}, with the token "
                f"passed as ${{{TOKEN_ENV_VAR}}} rather than a literal value."
            ),
            paths=(str(config.path),),
        )
    return SetupStep(
        step_id=StepId.MCP_CONNECTION,
        status=StepStatus.SATISFIED,
        summary="Claude Code points at this daemon.",
    )


def apply_mcp_connection(context: SetupContext) -> None:
    from theurian.domain.setup import SetupError  # noqa: PLC0415 - avoids a cycle

    failure = context.mcp_config.install(context.connection)
    if failure:
        raise SetupError(failure)


def probe_mcp_health(context: SetupContext) -> SetupStep:
    """Whether the daemon answers MCP at all.

    Never critical: a Theurian whose knowledge is built and whose daemon runs is
    useful even if this machine's Claude Code cannot reach it yet, and reporting
    that in ``degraded`` beats halting everything that did work (§6.1).

    The third member of #93's class, and the same evidence as the other two: one
    call to ``context.health()`` against one address, so the sentence names the
    address rather than concluding anything about the machine.
    """
    if context.health() is None:
        return SetupStep(
            step_id=StepId.MCP_HEALTH,
            status=StepStatus.NOT_APPLICABLE,
            summary=(
                f"Nothing is answering on 127.0.0.1:{context.port}, so the MCP endpoint "
                f"cannot be checked."
            ),
        )
    return SetupStep(
        step_id=StepId.MCP_HEALTH,
        status=StepStatus.SATISFIED,
        summary=f"The daemon answers on {context.connection.url}.",
    )


# -- 16 & 17. Knowledge state ------------------------------------------------

#: What ``migrations-valid`` publishes when the *installation* refused the load
#: rather than the migration set (#529). Named constants rather than literals at
#: the arm, because these two sentences are the whole of the rescue on a shared
#: report -- ``failure_detail`` publishes a type name there and nothing else,
#: and the step's other published fields are an id, a status, an outcome and an
#: empty ``paths``. ``tests/integration/test_setup_migrations_checker.py::
#: test_the_shared_report_carries_the_reinstall_cause_and_not_only_a_type_name``
#: builds the real redacted payload and asserts all three strings, so a change
#: that moved the rescue back into ``detail`` fails there.
SCHEMAS_UNUSABLE_SUMMARY: Final = (
    "The migration set could not be validated: this installation cannot use the "
    "JSON Schemas it ships."
)
#: Names the thing to act on -- the installation, not ``.theurian/migrations``
#: -- and a command that acts on it. The last sentence is what #529 is about:
#: a reader told only that validation failed goes looking at their own YAML.
#:
#: The command comes from :data:`~theurian.domain.extras.DAEMON_REINSTALL` and
#: is not written out here. Spelled locally it was a fourth ``--python 3.13``
#: literal outside the population
#: ``test_daemon_extra.py::test_the_install_commands_pin_the_python_core_requires``
#: sweeps, so a raised ``requires-python`` floor would have shipped this arm
#: pinning an interpreter the only installable wheel rejects -- a remedy that
#: cannot resolve, printed as the cure for an installation that does not work.
#: It is also where both installers come from: every other remedy in the tree
#: names uv *and* pipx, and a pipx user handed only the uv form has none.
#:
#: It says the files are not implicated, and deliberately not that they were
#: never read. Where the refusal lands relative to the read is not one answer,
#: and the tempting shorter sentence is false at the third point:
#:
#: * ``schema_root()`` finding no candidate is raised before ``load_migrations``
#:   is called at all.
#: * A schema file that will not parse is refused where the validator is built
#:   -- after the migrations directory is listed, before any migration file is
#:   opened. Measured 2026-09-05 at 22ce405b: a corrupt ``migration.schema.json``
#:   against ``examples/sample-project`` raised ``SchemaUnreadableError`` with
#:   **zero** calls to the loader's ``read_source_file``.
#: * An unresolvable ``$ref`` is raised inside ``validator.validate(document)``
#:   (``_validate_document``), with that document already read.
#:
#: "Not implicated" holds at all three. The same distinction, from the other
#: side, is why :func:`probe_initial_index` states no cause at all.
SCHEMAS_UNUSABLE_ACTION: Final = (
    f"{DAEMON_REINSTALL} The files under `.theurian/migrations` are not "
    f"implicated -- the schemas they are checked against are the installation's."
)


def probe_migrations(context: SetupContext) -> SetupStep:
    """Runs the static validation `theurian migrate validate` runs; never repairs.

    Migrations are Git-tracked authored content, and setup has no business
    editing them (§6.2 row 16) -- so no arm here names a path and no arm writes.
    What changed with #91 is that the step now *opens* them: it counted
    ``migrations/*.yaml`` and reported ``satisfied`` for any directory at all, so
    one file of nonsense read as converged while every ``theurian migrate``
    against that project refused.

    The count is the checker's and never a second enumeration taken beside it.
    ``glob("*.yaml")`` is not the loader's answer -- a symlinked or unreadable
    entry is a refusal there rather than a file -- and two commands reporting
    different numbers for the same directory is the same defect in a quieter
    form.

    The checker is injected (:attr:`SetupContext.check_migrations`) rather than
    imported, because loading a migration set means reading YAML off disk against
    the published JSON Schemas and the application layer does not reach for the
    infrastructure loader (ADR-0003).

    **Static validation only.** These are the checks over the *files*: parse,
    schema, ``contentFile`` containment, the ``contentSha256`` pins, application
    order, and the three whole-set guards. FR-K5's history verification -- an
    already-``APPLIED`` migration edited since the state database recorded its
    checksum -- is *not* among them. ``migrate validate`` reaches that through
    ``_require_project``, which opens the previously active state database
    (``_verify_history``); this step has no project context and opens no
    database, so a tampered applied migration is invisible here and reported by
    ``theurian migrate validate`` alone. Issue #366 owns whether `doctor` should
    reach it.

    **The checker decides the verdict, and nothing is asked ahead of it.** An
    ``is_dir()`` pre-gate was a second discovery predicate the loader does not
    share, and the two disagreed wherever a directory entry exists and cannot be
    read: a dangling ``.theurian/migrations`` symlink and a symlink loop both
    reported ``not-applicable`` -- "No migrations directory yet." -- while
    ``migrate validate`` exited 4 on the same tree, and a ``.theurian`` denying
    traversal made ``is_dir()`` raise ``PermissionError`` *before* the checker
    ran, so the refusal never reached ``_MIGRATION_REFUSALS`` and the reader got
    "Could not check migrations-valid" instead (three measured splits). What the
    gate saved does not pay for that: the whole checker call against a repository
    with no migrations directory measures ~0.14 ms, the load inside it 0.016 ms,
    because ``load_migrations`` answers an absent directory with an empty set
    rather than reading anything.

    The ``is_dir()`` that remains chooses **between two green wordings only** --
    "No migrations directory yet." against "0 migration(s) parse and validate."
    -- and it is reached only once the checker has returned without a failure. A
    disagreement between it and the loader can no longer make `doctor` green
    where ``migrate validate`` refuses, because every refusal now raises through
    the checker first.

    A refusal quotes the author's own file, and that is not Theurian's to publish
    (O-3, SEC-6): :func:`failure_detail` puts the message on the operator's
    terminal and the type name in a shared report.

    **Two failure arms, because a broken installation is not a broken migration
    set** (#529). A build whose published JSON Schemas cannot be located or read
    refuses the same load, and until this split it was published as "The
    migrations in <dir> do not validate." with the action "Fix the file it
    names" -- sending the author to YAML that is not the problem. Under
    ``doctor --report`` that was the whole of it: ``failure_detail`` publishes a
    type name and nothing else there, so the shareable copy carried the
    misattribution with no cause to correct it.

    So the rescue lives in :attr:`SetupStep.summary` and
    :attr:`SetupStep.action`, which are Theurian's own sentences and travel into
    a report, rather than in ``detail``, which is the withholding control and
    stays exactly as strict. Which arm to take is
    :attr:`MigrationsCheck.schemas_unusable` -- the checker's classification,
    read rather than re-derived here.
    """
    root = context.project_root
    if root is None:
        return SetupStep(
            step_id=StepId.MIGRATIONS_VALID,
            status=StepStatus.NOT_APPLICABLE,
            summary="Not inside a Git repository.",
        )
    paths = ProjectPaths.of(root)
    check = context.check_migrations(root)
    if check.failure is not None:
        # MISSING on both arms rather than CONFLICTING: there is nothing of the
        # operator's here to consent past -- setup neither edits migrations nor
        # replaces its own installation -- only something whose owner has to fix
        # it, and a problem `doctor` has to count.
        if check.schemas_unusable:
            return SetupStep(
                step_id=StepId.MIGRATIONS_VALID,
                status=StepStatus.MISSING,
                summary=SCHEMAS_UNUSABLE_SUMMARY,
                action=SCHEMAS_UNUSABLE_ACTION,
                detail=failure_detail(check.failure, for_publication=context.for_publication),
            )
        return SetupStep(
            step_id=StepId.MIGRATIONS_VALID,
            status=StepStatus.MISSING,
            summary=f"The migrations in {paths.migrations} do not validate.",
            action="Fix the file it names; `theurian migrate validate` prints the full refusal.",
            detail=failure_detail(check.failure, for_publication=context.for_publication),
        )
    if check.count == 0 and not paths.migrations.is_dir():
        return SetupStep(
            step_id=StepId.MIGRATIONS_VALID,
            status=StepStatus.NOT_APPLICABLE,
            summary="No migrations directory yet.",
        )
    return SetupStep(
        step_id=StepId.MIGRATIONS_VALID,
        status=StepStatus.SATISFIED,
        summary=f"{check.count} migration(s) parse and validate.",
    )


def probe_initial_index(context: SetupContext) -> SetupStep:
    """Whether the knowledge state for the migrations on disk *right now* is built.

    Reported rather than omitted, so that a report never silently lacks a step
    the specification lists. Setup builds nothing here: `theurian migrate apply`
    writes the state database, which is why this step has no apply function and
    why its summary names that command instead.

    **The question is which state, not whether any state was ever built** (#451).
    This asked ``read_active_state(...) is not None`` -- does an active-state
    pointer exist at all -- and the pointer a first `migrate apply` writes is
    never removed, so from that moment the step answered "Knowledge state is
    built." for every later migration set and the arm naming the remedy was
    unreachable. That is exactly the state a `git pull` leaves a deployment in --
    migrations fetched, `migrate apply` not yet run -- so the false claim was
    published precisely when someone was running `doctor` to find out what to do,
    and ``theurian project status`` said ``stateBuilt: false`` about the same
    tree in the same minute.

    So the predicate is `project status`' own: ``database_for(state_hash)``
    exists, for the hash the *loaded* set resolves to. The hash arrives through
    :attr:`SetupContext.current_state_hash` rather than being computed here,
    because resolving it means loading YAML off disk (ADR-0003) -- the same
    reasoning, and the same shape, as :attr:`SetupContext.check_migrations`.

    **A set the loader refuses gets its own answer rather than a raise.** The
    resolver returns ``None`` there, and answering "not built" would be the #451
    defect pointing the other way: a set nothing could read is not a state anyone
    can say anything about. The refusal itself belongs to ``migrations-valid``,
    which publishes it in the same report; this step says only that it could not
    tell and names the command that prints why.

    **And that answer names no culprit**, which is a requirement rather than a
    style. Two install-integrity failures reach ``None`` here besides a set the
    loader refuses: ``schema_root()`` finding neither candidate location -- "This
    build is incomplete; reinstall theurian" -- and
    :class:`~theurian.domain.errors.SchemaUnreadableError`, a schema that is
    there and cannot be read. Both are recorded across this tree as
    install-integrity and *not* migration content, and both were measured landing
    on this arm, where a sentence about the project's migrations sends the reader
    to their own YAML for a broken install.

    **The three fail at different points, so the published claim is the weakest
    one true of all of them.** No candidate schema means the load never starts;
    an unreadable schema stops it before a migration is parsed; a malformed
    migration *is* read, and then refused. "Its migration set could not be read"
    holds for each. "The read did not happen" does not, and neither does anything
    naming YAML.

    **Wording here, a keyed catch one step over.** ``_check_migrations`` does
    partition the refusal by type since #529 -- ``(SchemaUnreadableError,
    ProjectError)`` against the rest -- so ``migrations-valid`` publishes a
    "reinstall" arm for exactly these two faces, in the same report as this
    sentence. That is where the split pays: that step's misattribution survived
    ``doctor --report``, and this one has no cause to lose. Repeating it here
    would buy a cause this arm is deliberately not stating, and the union of
    ``_check_migrations``' two clauses is still exactly ``TheurianError`` --
    the same set this resolver refuses on, which is what #91 requires of the
    pair.

    **What does not come back as an answer at all** is a ``.theurian`` resolving
    outside the working tree. ``ProjectPaths.of`` refuses that (#237, T-5) and it
    is the *first* call the resolver makes, outside its ``try``, so the refusal
    raises through this probe and is reported by :meth:`SetupService._probe` as
    ``conflicting``, "Could not check initial-index." -- measured end to end, and
    the same bytes ``main`` produces. Correct rather than a gap: a containment
    refusal says nothing about the migration set, and answering it above would
    publish it as though it did. The ``ProjectPaths.of`` on the line below is the
    second call on the same root, so it can refuse only for a reason the resolver
    did not already hit -- which means the tree changed between the two.

    **NOT_APPLICABLE on every arm, deliberately.** ``MISSING`` is
    :attr:`SetupStep.would_change` -- what `doctor` counts as a problem and
    `setup` re-probes, warns about and ends DEGRADED over -- and setup neither
    runs `migrate apply` nor could. Grading an unapplied migration set as work
    *setup* would do is a claim about the run, and a separate decision from the
    truth of the sentence.
    """
    root = context.project_root
    if root is None:
        return SetupStep(
            step_id=StepId.INITIAL_INDEX,
            status=StepStatus.NOT_APPLICABLE,
            summary="Not inside a Git repository.",
        )
    state_hash = context.current_state_hash(root)
    if state_hash is None:
        # `could not be read`, never "your migrations do not load": a build whose
        # published JSON Schemas are missing or unreadable arrives here too
        # (measured, both faces), and the three causes fail at three different
        # points -- one before the load starts, one during it, one after a
        # migration has been read. This sentence is the weakest claim true of all
        # three; the docstring above carries why this arm states no cause even
        # though `_check_migrations` now keys a catch on the two install faces
        # (#529). `theurian migrate validate` prints which cause it was, and in a
        # `doctor` run `migrations-valid` probes the same load and publishes what
        # refused it -- naming the installation when that is what refused.
        return SetupStep(
            step_id=StepId.INITIAL_INDEX,
            status=StepStatus.NOT_APPLICABLE,
            summary=(
                "Cannot tell what state this project is at: its migration set "
                "could not be read. Run `theurian migrate validate`, which "
                "prints why."
            ),
        )
    built = exists(ProjectPaths.of(root).database_for(state_hash))
    return SetupStep(
        step_id=StepId.INITIAL_INDEX,
        status=StepStatus.NOT_APPLICABLE,
        summary=(
            "Knowledge state is built."
            if built
            else "No knowledge state built yet. Run `theurian migrate apply`."
        ),
        # The canonical state and the retrieval index over it are two artefacts,
        # and this step reports the first. Said here because the step is *named*
        # for the second, and because the sentence that stood in this field
        # announced retrieval indexes as unstarted work and told the reader there
        # was nothing to build -- while `theurian index build` was a shipped
        # command in `cli/index_commands.py`, which is where the reader was being
        # sent away from.
        detail=(
            "This is the canonical state `theurian migrate apply` writes. The "
            "retrieval index over it is separate: `theurian index build` builds "
            "it and `theurian index status` reports it."
        ),
    )


# -- 18. Serena --------------------------------------------------------------


def probe_serena(context: SetupContext) -> SetupStep:
    """Detected and reported. Never modified (§18).

    They answer different questions: Theurian answers "what did we decide and
    why", Serena answers "where is this symbol defined".
    """
    if context.mcp_config.serena_detected():
        return SetupStep(
            step_id=StepId.SERENA_DETECTION,
            status=StepStatus.SATISFIED,
            summary="Serena is configured. Theurian coexists with it; nothing was changed.",
        )
    return SetupStep(
        step_id=StepId.SERENA_DETECTION,
        status=StepStatus.NOT_APPLICABLE,
        summary="Serena is not configured.",
    )


#: Every step, in the order §6.2 lists them, plus the one step §6.2 predates.
#: The order is the contract: the token must exist before the env file
#: references it, and the service must be registered before anything tries to
#: start it. ``serving-profile`` sits after ``token-storage`` because it is the
#: other operator-owned file in ``auth/``; §6.2 calls it row 6a rather than
#: renumbering the rows it is cited by.
STEPS: Final[tuple[Step, ...]] = (
    Step(StepId.PLATFORM, probe_platform, None),
    Step(StepId.CORE_PRESENT, probe_core, None),
    Step(StepId.ARTIFACT_INTEGRITY, probe_artifact_integrity, None),
    Step(StepId.DATA_DIRECTORY, probe_data_directory, apply_data_directory),
    Step(StepId.TOKEN, probe_token, apply_token),
    Step(StepId.TOKEN_STORAGE, probe_token_storage, apply_token_storage),
    Step(StepId.SERVING_PROFILE, probe_serving_profile, None, critical=False),
    Step(StepId.ENV_REFERENCE, probe_env_reference, apply_env_reference),
    Step(StepId.DAEMON_SERVICE, probe_daemon_service, apply_daemon_service),
    Step(StepId.DAEMON_RUNNING, probe_daemon_running, apply_daemon_running, critical=False),
    Step(StepId.SINGLE_INSTANCE, probe_single_instance, None),
    Step(StepId.PROJECT_REGISTERED, probe_project_registered, None, critical=False),
    Step(StepId.PROJECT_LAYOUT, probe_project_layout, None, critical=False),
    Step(StepId.GITIGNORE, probe_gitignore, None, critical=False),
    Step(StepId.MCP_CONNECTION, probe_mcp_connection, apply_mcp_connection, critical=False),
    Step(StepId.MCP_HEALTH, probe_mcp_health, None, critical=False),
    Step(StepId.MIGRATIONS_VALID, probe_migrations, None, critical=False),
    Step(StepId.INITIAL_INDEX, probe_initial_index, None, critical=False),
    Step(StepId.SERENA_DETECTION, probe_serena, None, critical=False),
)
