"""No bare path predicate in ``src/theurian`` without a reason (#1042, AC-G).

``os.path.exists``/``isdir``/... answer ``False`` for every ``OSError``, and on
CPython 3.14 so do ``Path.exists``/``is_file``/..., which delegate to them; an
unreadable or over-long path then reads as absent: ``project list`` at
``count: 0``, a skipped FR-K5 check. A site either asks
:mod:`theurian.security.existence` -- whose calls are ``Name`` calls and so
outside this population -- or holds a row in :data:`ALLOWED` saying why
``False`` on ``EACCES``/``ENAMETOOLONG``/``ELOOP``/``EIO`` is right there.

**Key.** A member is an ``ast.Call`` whose ``func`` is an ``Attribute`` named in
:data:`PATH_PREDICATES`, a call spelled ``os.path.<p>``, ``posixpath.<p>`` or
``genericpath.<p>`` for ``<p>`` in :data:`OS_PATH_PREDICATES` (an alias such as
``osp.isdir`` is outside the key), or a ``from os.path|posixpath|genericpath
import`` of one of those, in ``src/theurian/**/*.py`` minus
``security/existence.py``. Its row key is ``(path relative to src/theurian,
enclosing qualname, predicate, ordinal)``: the qualname in ``__qualname__`` form
(``outer.<locals>.inner``, ``Class.method``, ``<module>`` outside any
definition), the ordinal 1-based in source order among that qualname's members
of that predicate. No line numbers, so an edit elsewhere in a file moves no row.
"""

from __future__ import annotations

import ast
import textwrap
from collections import Counter
from pathlib import Path
from typing import Final

import pytest

pytestmark = pytest.mark.unit

SOURCE_ROOT: Final = Path(__file__).resolve().parents[2] / "src" / "theurian"
PROBE_MODULE: Final = "security/existence.py"

PATH_PREDICATES: Final = frozenset(
    {
        "exists",
        "is_block_device",
        "is_char_device",
        "is_dir",
        "is_fifo",
        "is_file",
        "is_junction",
        "is_mount",
        "is_socket",
        "is_symlink",
    }
)
OS_PATH_PREDICATES: Final = frozenset({"exists", "isdir", "isfile", "islink", "ismount", "lexists"})
OS_PATH_MODULES: Final = frozenset({"os.path", "posixpath", "genericpath"})

Key = tuple[str, str, str, int]


def _predicate(node: ast.Call | ast.ImportFrom) -> list[str]:
    """The predicate names ``node`` contributes to the population, if any."""
    if isinstance(node, ast.ImportFrom) and node.module in OS_PATH_MODULES:
        return [
            f"from {node.module} import {alias.name}"
            for alias in node.names
            if alias.name in OS_PATH_PREDICATES
        ]
    if isinstance(node, ast.ImportFrom) or not isinstance(node.func, ast.Attribute):
        return []
    owner = ast.unparse(node.func.value)
    if owner in OS_PATH_MODULES and node.func.attr in OS_PATH_PREDICATES:
        return [f"{owner}.{node.func.attr}"]
    if node.func.attr in PATH_PREDICATES:
        return [node.func.attr]
    return []


def members(source: str, module: str) -> list[Key]:
    """Every member in ``source``, keyed as the module docstring states."""
    found: list[tuple[int, int, str, str]] = []

    def visit(node: ast.AST, qualname: str, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                prefix = f"{qualname}.<locals>." if in_function else f"{qualname}."
                name = f"{prefix}{child.name}" if qualname != "<module>" else child.name
                visit(child, name, not isinstance(child, ast.ClassDef))
                continue
            if isinstance(child, ast.Call | ast.ImportFrom):
                found.extend(
                    (child.lineno, child.col_offset, qualname, predicate)
                    for predicate in _predicate(child)
                )
            visit(child, qualname, in_function)

    visit(ast.parse(source), "<module>", in_function=False)
    ordinals: Counter[tuple[str, str]] = Counter()
    keys: list[Key] = []
    for _, _, qualname, predicate in sorted(found):
        ordinals[qualname, predicate] += 1
        keys.append((module, qualname, predicate, ordinals[qualname, predicate]))
    return keys


def population() -> set[Key]:
    found: set[Key] = set()
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        module = path.relative_to(SOURCE_ROOT).as_posix()
        if module != PROBE_MODULE:
            found.update(members(path.read_text(encoding="utf-8"), module))
    return found


def violations(produced: set[Key], allowed: dict[Key, str]) -> list[str]:
    """Both directions of the reconciliation, and every row's reason."""
    return [
        *(f"unlisted member: {key}" for key in sorted(produced - allowed.keys())),
        *(f"stale row: {key}" for key in sorted(allowed.keys() - produced)),
        *(f"row without a reason: {key}" for key, why in allowed.items() if not why.strip()),
    ]


#: One reason per site that keeps a bare predicate.
ALLOWED: Final[dict[Key, str]] = {
    ("application/project_service.py", "initialize_project", "exists", 1): (
        "It is only an occupant check before the `mkdir`. A `False` on EACCES, "
        "ENAMETOOLONG or EIO, or on ELOOP at an ancestor, reaches that `mkdir`, which "
        "raises the real `OSError` into `init_command`'s envelope. On ELOOP at the leaf, "
        "`is_symlink` is `True` and refuses with the link-specific cure before the `mkdir`."
    ),
    ("application/project_service.py", "initialize_project", "exists", 2): (
        "`.gitkeep` is touched only when absent. A `False` on EACCES, ENAMETOOLONG, EIO or "
        "ELOOP reaches `touch()`, whose `os.open` raises the real `OSError`, and "
        "`init_command` grades it into its envelope."
    ),
    ("application/project_service.py", "initialize_project", "is_dir", 1): (
        "A `False` on EACCES, ENAMETOOLONG or EIO falls through to the `mkdir`, which "
        "raises the real `OSError` for the same path, and `init_command` grades that into "
        "its `{error, remedy}` envelope, ELOOP at an ancestor included, where `lstat` fails "
        "too and `is_symlink` is `False`. On ELOOP at the leaf, the `is_symlink` arm refuses "
        "with the link-specific cure, which a raising probe would pre-empt."
    ),
    ("application/project_service.py", "initialize_project", "is_symlink", 1): (
        "`lstat` fails only when an ancestor fails, and then the `mkdir` that follows "
        "raises the same `OSError`, which `init_command` grades into its envelope. A link "
        "at the leaf itself always answers `True`."
    ),
    ("cli/commands.py", "_applied_migration_ids", "is_dir", 1): (
        "This function only chooses a remedy string. For an unsearchable `.theurian` (EACCES) "
        "or a self-looping `.theurian/state` (ELOOP) the `state.glob` below returns `[]` "
        "as well, so a `False` here adds no answer. Raising would replace the caller's "
        "`UnenforceableScopeError` report with an unrelated crash."
    ),
    ("cli/commands.py", "ingest_command", "exists", 1): (
        "The manifest is a disposable cache. A `False` costs a full reparse, which is the "
        "price the read's own `except OSError` arm charges for every failure, and the "
        "manifest write below grades the errno that stops it into an envelope."
    ),
    ("cli/commands.py", "project_register", "is_dir", 1): (
        "It runs after `resolve_context`'s loader has stat'ed `.theurian/migrations` "
        "beneath this path, errno-graded (only ENOENT and ENOTDIR pass). So a non-ENOENT "
        "errno here is a race. `initialized` is a display field, and raising would cost a "
        "payload after the registration was already written."
    ),
    ("cli/commands.py", "project_status", "is_dir", 1): (
        "This is the resolved branch, reached only after `resolve_context`'s loader has "
        "stat'ed `.theurian/migrations` beneath this path, errno-graded (only ENOENT and "
        "ENOTDIR pass). So a non-ENOENT errno here is a race, and `initialized` is a "
        "display field in an exit-0 payload."
    ),
    ("cli/index_commands.py", "_reclaimable", "exists", 1): (
        "A `False` only omits a `-wal`/`-shm` sidecar from the reclaim list. The failure "
        "mode is leaving a derived file behind, never deleting one. Outside `--dry-run`, "
        "the build beside it goes through `_reclaim`'s graded unlink. Under `--dry-run` "
        "nothing is unlinked, and the only effect is that the sidecar is missing from "
        "`reclaimed` and its bytes from `bytesReclaimed`."
    ),
    ("cli/index_commands.py", "_the_scan_record_paths_are_usable", "is_symlink", 1): (
        "It is a refusal-only precheck for a planted link. A `False` lets the build proceed "
        "to the record write, which opens with `O_NOFOLLOW`, and `_record_the_scan` "
        "degrades every `OSError` there, a link included, to a `recordWarning`."
    ),
    ("cli/index_commands.py", "index_gc", "is_file", 1): (
        "This only tallies `bytesReclaimed` over names just listed from `.theurian/state`. "
        "A `False` leaves an entry's bytes out of the tally and deletes nothing. Outside "
        "`--dry-run`, `_reclaim` grades the unlink that follows into an envelope. Under "
        "`--dry-run` nothing is unlinked, and the only effect is that the entry's bytes are "
        "under-counted."
    ),
    ("infrastructure/review_evidence/store.py", "ReviewEvidenceStore._publish", "is_symlink", 1): (
        "A `False` here (3.14's answer when the `lstat` fails, 3.13's for ELOOP) falls to the "
        "`os.lstat` of the same path on the next line, whose only caught errno is ENOENT. "
        "Measured at 59ee42fd, failing the record's `lstat` with EACCES, EIO or ELOOP once "
        "`_publish` is entered: `_write_one`'s arm refuses with `could not be published` "
        "naming the record, `os.replace` is not called and no `.writing` is left, on 3.13 "
        "and 3.14. A link at the leaf answers `True`."
    ),
    ("infrastructure/services/launchagent.py", "LaunchAgentManager.install", "exists", 1): (
        "It only short-cuts a byte-identical plist to `start()`. `install` runs only on a "
        "MISSING plan, which needs `status()`'s errno-graded probe of this path to have "
        "answered absent, so another errno here is a race. Replayed without calling "
        "`install`, on 3.14: with the plist's directory at 0o000 this answers `False` and "
        "the temporary write beside the plist raises errno 13; with an over-long HOME or a "
        "looping `~/Library` it answers `False` and the parent `mkdir` raises errno 63 or "
        "62. On 3.13 this raises errno 13 or 63 for the first two shapes and answers "
        "`False` for the third, whose `mkdir` raises errno 62. `SetupService._apply` "
        "records an `OSError` from `install` as FAILED."
    ),
    ("infrastructure/services/launchagent.py", "LaunchAgentManager.install", "exists", 2): (
        "It decides whether to `back_up` before the replace. It runs only after "
        "`status()`'s errno-graded probe answered absent, so another errno here is a race. "
        "Replayed without calling `install`: with an over-long HOME or a looping "
        "`~/Library` it is never reached, because on 3.14 the `mkdir` raises errno 63 or "
        "62, and on 3.13 the first probe raises errno 63 for the over-long HOME and the "
        "`mkdir` errno 62 for the looping `~/Library`. With the plist's directory at "
        "0o000, on 3.14 this answers `False`, the backup is skipped and the temporary write "
        "beside the plist raises errno 13 with the installed plist intact, so it is not "
        "replaced without a backup; on 3.13 the first probe raises errno 13 and this is "
        "never reached."
    ),
    ("infrastructure/services/systemd_user.py", "SystemdUserManager.install", "exists", 1): (
        "It only short-cuts a byte-identical unit to `start()`. `install` runs only on a "
        "MISSING plan, which needs `status()`'s errno-graded probe of this path to have "
        "answered absent, so another errno here is a race. Replayed without calling "
        "`install`: with an over-long HOME or a looping `~/.config` the unit directory's "
        "`mkdir` above raises errno 63 or 62 on 3.13 and 3.14, so this is never reached. "
        "With the unit directory at 0o000, on 3.14 this answers `False` and the temporary "
        "write beside the unit raises errno 13; on 3.13 this raises errno 13 itself. "
        "`SetupService._apply` records an `OSError` from `install` as FAILED."
    ),
    ("infrastructure/services/systemd_user.py", "SystemdUserManager.install", "exists", 2): (
        "It decides whether to `back_up` before the replace. It runs only after "
        "`status()`'s errno-graded probe answered absent, so another errno here is a race. "
        "Replayed without calling `install`: with an over-long HOME or a looping "
        "`~/.config` the unit directory's `mkdir` above raises errno 63 or 62 on 3.13 and "
        "3.14, so this is never reached. With the unit directory at 0o000, on 3.14 this "
        "answers `False`, the backup is skipped and the temporary write beside the unit "
        "raises errno 13 with the installed unit intact, so it is not replaced without a "
        "backup; on 3.13 the first probe raises errno 13 and this is never reached."
    ),
    ("cli/okf_commands.py", "_exists_or_is_a_symbolic_link", "exists", 1): (
        "It only chooses between two cure wordings, inside an `except OSError` handler that "
        "has already refused the export, and its own `except OSError` answers `False` on "
        "every errno, which is its stated contract. For a target under a mode-000 directory "
        "(EACCES) or a 300-byte leaf (ENAMETOOLONG) it answers `False`, withholding the "
        "`ls -la <target>` suggestion, and `ls -la` on that target fails with the same "
        "errno; the cure still names the target. For a self-loop link at the target it "
        "answers `True`, and with `theurian.security.existence.exists` in place of "
        "`path.exists()` it answers `False` (all measured on 3.13 and 3.14 at 316a86cb)."
    ),
    ("cli/okf_commands.py", "_exists_or_is_a_symbolic_link", "is_symlink", 1): (
        "`lstat` failed for a target under a mode-000 directory (EACCES) and for a 300-byte "
        "leaf (ENAMETOOLONG), and `ls -la` on each failed with the same errno, so the "
        "`False` that withholds that suggestion is the right wording. It answers `True` for "
        "a link `exists()` cannot follow, a dangling link or a self-loop, which is the case "
        "this call is there for (all measured on 3.13 and 3.14 at 316a86cb)."
    ),
    ("application/okf_export.py", "_make_one_directory", "is_symlink", 1): (
        "It runs only on `mkdir`'s `FileExistsError`. An export meets it on its own staging "
        "root, and a `False` there, which EIO injected into that `lstat` gave on 3.14, let "
        "the export complete. A `False` takes the entry as the directory: with a "
        "regular file at a member directory's name, the member write or the next `mkdir` "
        "under it failed inside the staging tree, `_publish` removed that tree, and the "
        "target was untouched. A raising probe here escaped the `except` arm untyped."
    ),
    ("application/okf_export.py", "_refuse_an_unusable_ancestor", "is_dir", 1): (
        "It runs only after `exists(ancestor, follow_symlinks=False)` answered for the same "
        "component. Of the ancestor links driven (targets answering EACCES or ENAMETOOLONG, "
        "and a loop), `_the_canonical_target` kept only the loop, and on it this `False` is "
        "what the `unusable-ancestor` refusal and its repoint cure name. The probe in its "
        "place fell through to the no-blocker arm, whose cure blames the parent's mode. "
        "EIO was not driven. Inside the #577 window a link whose target denies search "
        "reaches this site too (link to `locked/inner`, `locked` at 0o600, EACCES passed "
        "in): pathlib's `is_dir` raised and gave `ancestors-not-created` on 3.13, and "
        "answered `False` and gave `unusable-ancestor` with the repoint cure on 3.14; the "
        "probe in its place gave `ancestors-not-created` on both."
    ),
    ("application/okf_export.py", "_refuse_the_target_the_rename_met", "is_symlink", 1): (
        "It runs only on the publishing rename's ENOTDIR. With a regular file planted at the "
        "target after the guard, `lstat` answered and the refusal was `not-a-directory`, "
        "whose cure is a listing and a move, with the file intact; EIO injected into that "
        "`lstat` gave `False` on 3.14 and the same refusal. A raising probe here escaped "
        "`_publish` untyped, which `okf_commands.py`'s `except OSError` arm words as a "
        "failed write."
    ),
    ("application/setup_steps.py", "_is_runnable_absolute_path", "is_file", 1): (
        "A `False` is a refusal: `probe_core` publishes `core-present` CONFLICTING, which "
        "`_blocking_conflicts` aborts on, so setup writes nothing. ELOOP -> `False` is this "
        "function's recorded contract. The shipped `_executable()` passes a path that "
        "`shutil.which` has just stat'ed (or the running process's own `argv[0]`), "
        "so EACCES, ENAMETOOLONG or EIO here is a race. "
        'Re-measured at b33aa611: 3.14 says "Could not determine an absolute path" where '
        '3.13 said "Could not check core-present.", and both abort.'
    ),
    ("application/setup_steps.py", "probe_data_directory", "exists", 1): (
        "It is reached only when `lstat` found a link at the data-dir path, and the arm is "
        "for a link that does not resolve: ENOENT (dangling) and ELOOP (self-referential) "
        "are the shapes that crash `apply_data_directory`'s `mkdir` (#362), and a raising "
        'probe would replace that cure with "Could not check". A `False` on EACCES, '
        "ENAMETOOLONG or EIO through the link's target lands in the same CONFLICTING arm, "
        "which setup never applies. Re-measured at b33aa611 (`link-to-eacces-target`)."
    ),
    ("application/setup_steps.py", "probe_data_directory", "is_dir", 1): (
        "It is reached only after the converted `exists` stat'ed the same path without "
        "error, so a non-ENOENT errno here is a race. A `False` publishes CONFLICTING "
        '"exists but is not a directory", which setup never applies.'
    ),
    ("application/setup_steps.py", "probe_migrations", "is_dir", 1): (
        "It is reached only once `check_migrations` returned without a failure. The "
        "checker's `load_migrations` stats this directory errno-graded, refusing EACCES, "
        "ELOOP and EIO as `MigrationsDirectoryUnreadableError` (measured on both "
        "interpreters), so the step publishes MISSING first and a non-ENOENT errno here "
        'is a race. A `False` only chooses "No migrations directory yet." over "0 '
        'migration(s) parse and validate."; the step has no apply. Re-measured at '
        "b33aa611 (`eio-after-the-checker`)."
    ),
    ("application/setup_steps.py", "probe_serving_profile", "is_file", 1): (
        "It is reached only after `load_serving_profile` returned. That loader's `lstat` "
        'answers FileNotFoundError as "no profile" and raises every other OSError as '
        "`UnreadableServingProfileError`, which this probe publishes CONFLICTING (measured: "
        "EACCES, ELOOP and EIO on both interpreters), so a non-ENOENT errno here is a "
        "race. A `False` publishes NOT_APPLICABLE with the ceiling the loader just read; "
        "the step has no apply. Re-measured at b33aa611 (`eio-after-the-load`)."
    ),
    (
        "infrastructure/sqlite/connection.py",
        "WriteLockUnusableError.__init__",
        "os.path.lexists",
        1,
    ): (
        "It only picks one of two remedy strings after the lock `open` has failed with a graded "
        "`cause`. `lexists` answers `False` for every `OSError` on 3.13 and 3.14, so an "
        "unsearchable `.theurian/runtime/` selects the cure that makes the directory usable. A "
        "raise here replaced that refusal with a traceback on 3.13 (measured at 8e91fce1). A link "
        "at the lock path never arrives, because `O_NOFOLLOW` fails the open with `ELOOP`."
    ),
    ("infrastructure/sqlite/connection.py", "_database_path_shape", "is_dir", 1): (
        "It runs after `irregular_shape_at` answered `None` for a failed `stat`. A `False` on "
        "EACCES, ENAMETOOLONG, ELOOP or EIO reaches `sqlite3.connect` on the same path, which "
        "raises `sqlite3.OperationalError` (measured on 3.14 at 8e91fce1), which "
        "`store.py::_reading` and `migrate apply`'s `except (OSError, sqlite3.Error)` arms "
        "grade. No artefact is opened unbounded."
    ),
    ("infrastructure/sqlite/connection.py", "create_database", "exists", 1): (
        "Its callers create into a location they hold: `migrate apply` after its own errno-graded "
        "probe under the write lock, the replay paths inside a `TemporaryDirectory` made in the "
        "same call. A non-ENOENT errno here is a race, and a `False` reaches `mkdir` and "
        "`sqlite3.connect`, which raise (measured on 3.14 at 8e91fce1) rather than overwrite."
    ),
    ("infrastructure/sqlite/findings_store.py", "SqliteReviewFindingStore._read", "is_dir", 1): (
        "It runs after `irregular_shape_at` answered `None` for a failed `stat`. A `False` reaches "
        "`sqlite3.connect(mode=ro)`, which raises `sqlite3.OperationalError` (measured on 3.14 at "
        "8e91fce1), and that lands where a raise would: its three callers convert both into "
        "`None` or `FindingsStoreError`, which the `review.findings` tool renders as one constant "
        "refusal. A raise would put `str(OSError)`, holding the absolute path, into the store "
        "error's own message, which the tool never forwards."
    ),
    ("infrastructure/sqlite/index_purge.py", "_copy", "is_symlink", 1): (
        "`lstat` fails only when an ancestor fails: `.theurian/state/`, which the purge just read "
        "the source from, so EACCES needs a race, and ENAMETOOLONG cannot arise (SQLite refuses a "
        "510-character path on both interpreters). A `False` reaches the writer `connect`, whose "
        "failure publishes nothing and taints the pointer. A link at the leaf answers `True` and "
        "is refused (measured on both: `purge-failed: IndexPurgeError`, `purgeFailed: true`)."
    ),
    ("infrastructure/sqlite/index_purge.py", "purge_into", "exists", 1): (
        "The target is the minted name in `.theurian/state/`, so EACCES needs a race and "
        "ENAMETOOLONG cannot arise. On ELOOP, a `False` lets the purge proceed and `os.replace` "
        "replaces the link's own entry (measured on both: published, `purgeFailed: false`). On "
        "EACCES the copy fails inside the `try`, publishes nothing, and the caller taints the "
        "pointer (T-17a; measured on 3.14 at 8e91fce1). No behavioural tripwire holds either "
        "outcome, and none is added. Converting the probe would fail closed: its raise reaches "
        "the caller's taint arm."
    ),
    ("infrastructure/sqlite/index_purge.py", "purge_into", "exists", 2): (
        "`<target>.building` sits beside the minted target, so EACCES needs a race and "
        "ENAMETOOLONG cannot arise. On ELOOP a `False` hands the link to `_copy`'s `lstat`, "
        "which refuses it with `IndexPurgeError` (measured on both: `purgeFailed: true`, no "
        "`.building` left). A raising probe would pre-empt that with a bare `OSError`; "
        "`test_a_link_at_the_building_name_is_refused_by_the_copy_not_the_existence_check` pins it."
    ),
    ("infrastructure/sqlite/index_store.py", "SqliteIndexStore.create", "exists", 1): (
        "Its one shipped caller, `IndexBuilder._build`, passes a minted `.building` name in "
        "`.theurian/state/` after `read_active_state`'s errno-graded probe read that directory, so "
        "EACCES needs a race. A `False` reaches `sqlite3.connect`, which raises "
        "`sqlite3.OperationalError` (measured on 3.14 at 8e91fce1) and overwrites nothing; "
        "`_run_build` grades it."
    ),
    (
        "infrastructure/sqlite/review_search_store.py",
        "SqliteReviewSearchStore._read",
        "is_dir",
        1,
    ): (
        "It runs after `irregular_shape_at` answered `None` for a failed `stat`. A `False` reaches "
        "`sqlite3.connect(mode=ro)`, which raises `sqlite3.OperationalError` (measured on 3.14 at "
        "8e91fce1), and that lands where a raise would: its three callers convert every exception "
        "into `ReviewSearchStoreError`, which the review tools render as one constant refusal. A "
        "raise would put `str(OSError)`, holding the absolute path, into the store error's own "
        "message, which the tools never forward."
    ),
}


def test_every_bare_predicate_in_the_source_holds_a_row_with_a_reason() -> None:
    produced = population()
    assert produced, "the key found no member at all, so its reconciliation asserts nothing"

    assert violations(produced, ALLOWED) == []


def _members_of(source: str) -> list[Key]:
    return members(textwrap.dedent(source), "planted.py")


def test_a_bare_pathlib_predicate_is_flagged() -> None:
    planted = _members_of("""
        from pathlib import Path

        def probe(x):
            return Path(x).exists()
    """)

    assert planted == [("planted.py", "probe", "exists", 1)]
    assert violations({*ALLOWED, *planted}, ALLOWED) == [f"unlisted member: {planted[0]}"]


@pytest.mark.parametrize("module", sorted(OS_PATH_MODULES))
def test_an_os_path_predicate_call_is_flagged(module: str) -> None:
    planted = _members_of(f"def probe(x):\n    return {module}.isdir(x)\n")

    assert planted == [("planted.py", "probe", f"{module}.isdir", 1)]


@pytest.mark.parametrize("module", sorted(OS_PATH_MODULES))
def test_an_os_path_predicate_import_is_flagged(module: str) -> None:
    planted = _members_of(f"from {module} import exists\n")

    assert planted == [("planted.py", "<module>", f"from {module} import exists", 1)]


def test_the_probe_spelling_is_not_a_member() -> None:
    """The green control: a converted site must leave the population, or no row ever goes."""
    planted = _members_of("""
        from theurian.security.existence import exists, is_file

        def probe(x):
            return exists(x) and is_file(x)
    """)

    assert planted == []


def test_the_key_spells_qualnames_and_counts_ordinals_in_source_order() -> None:
    planted = _members_of("""
        class Store:
            def load(self, a, b):
                def inner(c):
                    return c.is_file()
                return a.exists() or b.exists()

        a.is_dir()
    """)

    assert sorted(planted) == [
        ("planted.py", "<module>", "is_dir", 1),
        ("planted.py", "Store.load", "exists", 1),
        ("planted.py", "Store.load", "exists", 2),
        ("planted.py", "Store.load.<locals>.inner", "is_file", 1),
    ]

    # The AST visits an `IfExp`'s test before its body; the column says otherwise.
    assert _members_of("def probe(a, b):\n    return b.is_dir() if a.exists() else None\n") == [
        ("planted.py", "probe", "is_dir", 1),
        ("planted.py", "probe", "exists", 1),
    ]


def test_a_row_the_source_no_longer_produces_is_flagged() -> None:
    stale: Key = ("planted.py", "gone", "exists", 1)

    assert violations(set(), {stale: "a reason"}) == [f"stale row: {stale}"]


@pytest.mark.parametrize("reason", ["", "   "], ids=["empty", "whitespace"])
def test_a_row_without_a_reason_is_flagged(reason: str) -> None:
    key: Key = ("planted.py", "probe", "exists", 1)

    assert violations({key}, {key: reason}) == [f"row without a reason: {key}"]
