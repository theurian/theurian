"""CLI composition root helpers.

One of the three places allowed to name a concrete adapter (ADR-0003). Every
command builds its object graph here, so wiring lives in one readable place
rather than being scattered across command bodies.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from theurian.application.migration_engine import MigrationEngine
from theurian.application.project_service import (
    ProjectError,
    ProjectPaths,
    ProjectRegistry,
    derive_project_id,
    resolve_state_hash,
)
from theurian.domain.errors import SchemaUnreadableError
from theurian.domain.extras import DAEMON_REINSTALL
from theurian.domain.identifiers import ProjectId
from theurian.domain.migration import LoadedMigrations
from theurian.domain.ports.determinism import Clock
from theurian.domain.state import StateHash
from theurian.infrastructure.determinism import SystemClock, UlidGenerator
from theurian.infrastructure.filesystem.migration_loader import load_migrations
from theurian.infrastructure.git.environment import child_environment
from theurian.infrastructure.sqlite.schema import SCHEMA_VERSION
from theurian.security.existence import exists

#: Timeout on every `git` invocation. An unbounded subprocess in a CLI that a
#: hook may call is a hang the user cannot explain (SEC-19).
GIT_TIMEOUT_SECONDS: Final = 5.0

#: The clock an in-process caller composed into the commands it drives
#: (ADR-0003), read by :func:`resolve_context`; unset, the wall clock. Not a
#: flag, environment variable or config key: nothing a user sets may move it.
#: Not Click's ``obj`` either: this factory is no command, so it would reach
#: ``obj`` by importing ``click``, which this package does not declare
#: (ADR-0014), or through a ``typer.Context`` on every command that resolves one.
_COMPOSED_CLOCK: ContextVar[Clock | None] = ContextVar("theurian_cli_clock", default=None)


@contextmanager
def composed_clock(clock: Clock) -> Iterator[None]:
    """Hand ``clock`` to :func:`resolve_context` for this block, in this context."""
    token = _COMPOSED_CLOCK.set(clock)
    try:
        yield
    finally:
        _COMPOSED_CLOCK.reset(token)


def find_git_root(start: Path) -> Path | None:
    """The working tree root containing ``start``, or ``None``.

    ``--show-toplevel`` rather than walking up looking for ``.git``: in a
    worktree, ``.git`` is a *file*, and a hand-rolled walk gets that wrong.
    Every spawn that decides or describes the project runs under this
    discovery; a ceiling may only shorten the search, so the parent's is carried.
    """
    env = child_environment(os.environ)
    if "GIT_CEILING_DIRECTORIES" in os.environ:
        env["GIT_CEILING_DIRECTORIES"] = os.environ["GIT_CEILING_DIRECTORIES"]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607 - resolved via PATH
            cwd=start,
            env=env,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    # Only git's newline is dropped: a directory name may end in whitespace (#1039).
    return Path(os.fsdecode(result.stdout.removesuffix(b"\n")))


def _line(stdout: bytes) -> str:
    # "replace": strict would raise on a non-UTF-8 ref, and surrogateescape would
    # move that raise to the SQLite bind of the recorded value.
    return stdout.removesuffix(b"\n").decode("utf-8", "replace")


def current_commit(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607 - resolved via PATH
            cwd=root,
            env=child_environment(os.environ),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _line(result.stdout) if result.returncode == 0 else None


def default_branch(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],  # noqa: S607 - resolved via PATH
            cwd=root,
            env=child_environment(os.environ),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "main"
    return _line(result.stdout) or "main"


# Not urllib.parse.urlsplit: it removes \t\r\n anywhere in the URL, which undoes
# the `\n` row of test_a_remote_url_with_trailing_whitespace_is_reported_as_stored;
# it strips leading whitespace; and it raises ValueError on `[::1`. A bare ssh
# username is a login name, not a credential, so it stays; scp-like
# `user@host:path` has no scheme and never matches.
_AUTHORITY_USERINFO = re.compile(
    r"^(?P<prefix>(?:[A-Za-z0-9+.-]+::)?(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://)(?P<userinfo>[^/?#]*)@"
)
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})


def _without_userinfo(url: str) -> str:
    match = _AUTHORITY_USERINFO.match(url)
    if match is None:
        return url
    if match["scheme"].lower() in _SSH_SCHEMES and ":" not in match["userinfo"]:
        return url
    return match["prefix"] + url[match.end() :]


def repository_url(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],  # noqa: S607 - resolved via PATH
            cwd=root,
            env=child_environment(os.environ),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _without_userinfo(_line(result.stdout)) or None


def _schema_candidate_exists(candidate: Path) -> bool:
    """Whether one candidate schema location exists, translating a probe failure.

    :func:`~theurian.security.existence.exists` answers "not there" only for
    ``ENOENT``/``ENOTDIR`` and raises every other errno, as CPython 3.13's
    ``Path.exists()`` did for ``EACCES``. 3.14's answers ``False`` for every
    ``OSError``, which published "Cannot locate the published JSON Schemas" for
    a candidate under a mode-``000`` directory (#1042). A permission problem on
    an ancestor of the installation directory is install-integrity, not a
    location that is simply absent, so it is not the ``ProjectError`` this
    function's caller raises when *neither* candidate exists -- that message
    says "reinstall" for the right reason only when reinstalling would actually
    help (issue #205's Class 1, applied to the schema-location probes rather
    than the read that follows them).
    """
    try:
        return exists(candidate)
    except OSError as exc:
        raise SchemaUnreadableError(str(candidate), exc.strerror or str(exc)) from exc


def schema_root() -> Path:
    """Locate the published JSON Schemas.

    The packaged copy is checked first, because that is the path an installed
    build actually takes -- preferring the source tree would mean the packaged
    path was only ever exercised by users, never by the developers.

    The source-checkout fallback lets a contributor edit a schema and see the
    effect without reinstalling.

    **The refusal carries its own ``remedy``, and the message alone was not
    enough** (#529, the #233/#287 class). ``_context_remedy`` prefers a
    non-empty ``exc.remedy`` and otherwise falls through to
    ``_require_project``'s default, so with the schemas gone every one of that
    function's callers -- ten, at 22ce405b, by ``grep -rn
    '_require_project(as_json)$' packages/theurian-core/src/theurian/cli/``;
    re-count rather than trusting this number -- answered "Run this inside an
    initialised Theurian project.", printed to somebody standing in one.
    Measured through the real CLI with both candidate locations moved aside:
    ``migrate validate --json`` and ``index status --json`` both published that
    remedy over this message.

    ``migrate validate`` is the specific harm rather than one caller of ten:
    `doctor`'s ``initial-index`` step names it as the command that prints why a
    migration set could not be read, so the operator whose build is broken was
    routed from a truthful step into the one sentence that misdirects them.
    """
    packaged = Path(__file__).resolve().parents[1] / "schemas"
    if _schema_candidate_exists(packaged / "migrations" / "migration.schema.json"):
        return packaged

    from_source = Path(__file__).resolve().parents[5] / "schemas"
    if _schema_candidate_exists(from_source / "migrations" / "migration.schema.json"):
        return from_source

    raise ProjectError(
        "Cannot locate the published JSON Schemas. This build is incomplete; reinstall theurian.",
        remedy=DAEMON_REINSTALL,
    )


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Everything a project-scoped command needs, resolved once."""

    project_id: ProjectId
    paths: ProjectPaths
    loaded: LoadedMigrations
    state_hash: StateHash
    clock: Clock
    ids: UlidGenerator

    @property
    def engine(self) -> MigrationEngine:
        return MigrationEngine(self.clock, self.loaded.content_by_hash)


def resolve_context(
    start: Path | None = None, project_id: ProjectId | None = None
) -> CommandContext:
    """Build a command context for the project containing ``start``.

    The id is resolved in three steps, most authoritative first: an explicit
    argument (how a user breaks a collision), then the registry keyed by root
    path, then the directory-name default. Skipping the registry lookup would
    mean a project registered under a disambiguated id was addressed by the
    colliding default on its own command line — the CLI writing to one project
    while every agent reads the other.

    The fallback to ``derive_project_id`` is only safe because the middle step
    raises rather than returning ``None`` when it cannot read an entry. ``or``
    cannot tell "no registration names this root" from "a registration might and
    is unreadable", and while it could, the second case took the fallback and
    produced exactly the misrouting the paragraph above describes
    (:meth:`ProjectRegistry.ids_for_root`). An explicit ``project_id``
    short-circuits before the lookup, which is what keeps every project on the
    machine addressable while a broken entry is being removed.

    Raises:
        ProjectError: If ``start`` is not inside a Git repository, if its root is
            registered under more than one project id, or if the registry holds
            an entry that cannot be read and no explicit ``project_id`` was
            given.
        ProjectPathEscapeError: If ``.theurian`` itself resolves outside the
            working tree -- a clone delivered it as a symbolic link (#237, #550).
            A ``ProjectError`` subtype, named because the three callers
            (``_require_project``, ``_resolve_or_refuse``, ``project_status``)
            arm against it specifically to grade it ``EXIT_STATE_ERROR``.
        PathEscapeError: If ``.theurian/migrations`` resolves outside the tree.
            The migration loader raises it (#233); a ``SecurityError``, *not* a
            ``MigrationError``, and the same three callers arm against it beside
            ``ProjectPathEscapeError`` for one grade over both.
        MigrationError: If the migrations under it do not load or validate.
        SchemaUnreadableError: If probing for the installed package's JSON
            Schema raised (``schema_root``), or the schema was found but a
            read of it failed (``_validator`` in
            ``infrastructure/filesystem/migration_loader.py``). Not a
            ``MigrationError``: install-integrity, not migration content.
    """
    cwd = (start or Path.cwd()).resolve()
    root = find_git_root(cwd)
    if root is None:
        raise ProjectError(
            f"{cwd} is not inside a Git repository. Theurian scopes a project to a "
            f"Git working tree, so that branches and worktrees stay isolated.",
            remedy="Run this inside a Git repository.",
        )

    paths = ProjectPaths.of(root)
    loaded = load_migrations(paths.root, paths.migrations, schema_root())
    composed = _COMPOSED_CLOCK.get()

    return CommandContext(
        project_id=project_id or registry().id_for_root(root) or derive_project_id(root),
        paths=paths,
        loaded=loaded,
        state_hash=resolve_state_hash(loaded, SCHEMA_VERSION),
        clock=composed if composed is not None else SystemClock(),
        ids=UlidGenerator(),
    )


def registry() -> ProjectRegistry:
    return ProjectRegistry.default()
