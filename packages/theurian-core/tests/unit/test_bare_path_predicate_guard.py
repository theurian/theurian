"""No bare path predicate in ``src/theurian`` without a reason (#1042, AC-G).

``os.path.exists``/``isdir``/... answer ``False`` for every ``OSError``, and on
CPython 3.14 so do ``Path.exists``/``is_file``/..., which delegate to them; an
unreadable or over-long path then reads as absent: ``project list`` at
``count: 0``, a skipped FR-K5 check. A site either asks
:mod:`theurian.security.existence` -- whose calls are ``Name`` calls and so
outside this population -- or holds a row in :data:`ALLOWED` saying why
``False`` on ``EACCES``/``ENAMETOOLONG``/``ELOOP``/``EIO`` is right there, or
which later cluster owes the conversion. Each cluster deletes its deferral rows.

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


_1C: Final = "deferred: #1042 cluster 1c"
_1D: Final = "deferred: #1042 cluster 1d"

#: Site reasons for the sites a cluster kept, then one deferral per site whose
#: file a later cluster owns.
ALLOWED: Final[dict[Key, str]] = {
    ("application/ingestion_service.py", "IngestionService._discover", "is_dir", 1): (
        "`root` is `.theurian/knowledge` or `.theurian/specifications`. With `.theurian` at "
        "0o600, `theurian ingest` is refused by the loader at exit 4 before this line. With "
        "`.theurian/knowledge` an in-project link into a mode-000 directory, EACCES does "
        "reach it: 3.13 raised `PermissionError` out of `ingest --json`, and 3.14 answers "
        "`False` and publishes `succeeded: true` with that subdirectory unwalked. With "
        "`.theurian/specifications` past the path limit (ENAMETOOLONG), 3.13 raised out of "
        "`ingest()` and 3.14 skips it, and no file under it can be opened either. A "
        "self-loop link at `.theurian/knowledge` (ELOOP) answered `False` on both, with no "
        "document and no failure. EIO was not planted. Ingest's only writes are "
        "`.theurian/cache` and its manifest (`ingest_command`); `IngestionService` writes "
        "nothing. All measured on 3.13 and 3.14 at 316a86cb."
    ),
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
    ("cli/setup_commands.py", "_repository_root", "exists", 1): (
        "Its readers are probes and the redaction of their output: `probe_project_registered`, "
        "`probe_project_layout` (through `theurian_dir`), `probe_gitignore`, "
        "`probe_migrations`, `probe_initial_index`, `_published_secret_scan` and "
        "`_redaction_anchors`; no `apply_*` step reads it. With an ancestor of the working "
        "directory unsearchable, or the working directory itself at 0o600, `Path.cwd()` "
        "raises `PermissionError` before the probe. EACCES does reach the probe through a "
        "`.git` link into a mode-000 directory, and ENAMETOOLONG through a `.git` link to a "
        "300-byte name or a repository root of 1,021 bytes: 3.13 raises out of "
        "`_repository_root`, and 3.14 answers `False` and returns the nearest ancestor whose "
        "`.git` the OS can stat. A self-loop link at `.git` returned that ancestor on both. "
        "All measured on 3.13 and 3.14 at 316a86cb."
    ),
    ("application/okf_export.py", "_make_one_directory", "is_symlink", 1): _1C,
    ("application/okf_export.py", "_refuse_an_unusable_ancestor", "exists", 1): _1C,
    ("application/okf_export.py", "_refuse_an_unusable_ancestor", "is_dir", 1): _1C,
    ("application/okf_export.py", "_refuse_an_unusable_target", "exists", 1): _1C,
    ("application/okf_export.py", "_refuse_an_unusable_target", "is_dir", 1): _1C,
    ("application/okf_export.py", "_refuse_an_unusable_target", "is_symlink", 1): _1C,
    ("application/okf_export.py", "_refuse_the_target_the_rename_met", "is_symlink", 1): _1C,
    ("application/setup_steps.py", "_is_runnable_absolute_path", "is_file", 1): _1D,
    ("application/setup_steps.py", "apply_env_reference", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_data_directory", "exists", 1): _1D,
    ("application/setup_steps.py", "probe_data_directory", "exists", 2): _1D,
    ("application/setup_steps.py", "probe_data_directory", "is_dir", 1): _1D,
    ("application/setup_steps.py", "probe_data_directory", "is_symlink", 1): _1D,
    ("application/setup_steps.py", "probe_env_reference", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_gitignore", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_gitignore", "is_symlink", 1): _1D,
    ("application/setup_steps.py", "probe_initial_index", "exists", 1): _1D,
    ("application/setup_steps.py", "probe_migrations", "is_dir", 1): _1D,
    ("application/setup_steps.py", "probe_project_layout", "is_dir", 1): _1D,
    ("application/setup_steps.py", "probe_serving_profile", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_token", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_token", "is_symlink", 1): _1D,
    ("application/setup_steps.py", "probe_token_storage", "is_file", 1): _1D,
    ("application/setup_steps.py", "probe_token_storage", "is_symlink", 1): _1D,
    ("application/withdrawal_purge.py", "publish_purge_for_withdrawal", "is_file", 1): _1D,
    ("infrastructure/claude/mcp_config.py", "ClaudeCodeMcpConfig._servers", "is_file", 1): _1D,
    ("infrastructure/claude/mcp_config.py", "ClaudeCodeMcpConfig.back_up", "is_file", 1): _1D,
    (
        "infrastructure/filesystem/migration_loader.py",
        "_entry_is_migration_file",
        "is_symlink",
        1,
    ): _1D,
    ("infrastructure/filesystem/migration_loader.py", "_escape_role_of", "is_symlink", 1): _1D,
    (
        "infrastructure/filesystem/migration_loader.py",
        "_refuse_unusable_migrations_directory_symlink",
        "is_symlink",
        1,
    ): _1D,
    ("infrastructure/review_evidence/reader.py", "EvidenceReader.fingerprints", "exists", 1): _1D,
    ("infrastructure/review_evidence/reader.py", "EvidenceReader.fingerprints", "is_dir", 1): _1D,
    ("infrastructure/review_evidence/reader.py", "EvidenceReader.fingerprints", "is_dir", 2): _1D,
    ("infrastructure/review_evidence/reader.py", "EvidenceReader.fingerprints", "is_dir", 3): _1D,
    (
        "infrastructure/review_evidence/store.py",
        "ReviewEvidenceStore._publish",
        "is_symlink",
        1,
    ): _1D,
    ("infrastructure/secrets/file_store.py", "FileSecretStore.get", "exists", 1): _1D,
    (
        "infrastructure/services/launchagent.py",
        "LaunchAgentManager.differing_keys",
        "exists",
        1,
    ): _1D,
    (
        "infrastructure/services/launchagent.py",
        "LaunchAgentManager.differs_from_installed",
        "exists",
        1,
    ): _1D,
    ("infrastructure/services/launchagent.py", "LaunchAgentManager.install", "exists", 1): _1D,
    ("infrastructure/services/launchagent.py", "LaunchAgentManager.install", "exists", 2): _1D,
    ("infrastructure/services/launchagent.py", "LaunchAgentManager.status", "exists", 1): _1D,
    (
        "infrastructure/services/systemd_user.py",
        "SystemdUserManager.differing_keys",
        "exists",
        1,
    ): _1D,
    (
        "infrastructure/services/systemd_user.py",
        "SystemdUserManager.differs_from_installed",
        "exists",
        1,
    ): _1D,
    ("infrastructure/services/systemd_user.py", "SystemdUserManager.install", "exists", 1): _1D,
    ("infrastructure/services/systemd_user.py", "SystemdUserManager.install", "exists", 2): _1D,
    ("infrastructure/services/systemd_user.py", "SystemdUserManager.status", "exists", 1): _1D,
    ("infrastructure/sqlite/connection.py", "WriteLockUnusableError.__init__", "exists", 1): _1D,
    (
        "infrastructure/sqlite/connection.py",
        "WriteLockUnusableError.__init__",
        "is_symlink",
        1,
    ): _1D,
    ("infrastructure/sqlite/connection.py", "_database_path_shape", "is_dir", 1): _1D,
    ("infrastructure/sqlite/connection.py", "create_database", "exists", 1): _1D,
    ("infrastructure/sqlite/connection.py", "open_read_connection", "exists", 1): _1D,
    ("infrastructure/sqlite/findings_store.py", "SqliteReviewFindingStore._read", "is_dir", 1): _1D,
    ("infrastructure/sqlite/findings_store.py", "SqliteReviewFindingStore.dump", "exists", 1): _1D,
    ("infrastructure/sqlite/findings_store.py", "SqliteReviewFindingStore.stamp", "exists", 1): _1D,
    ("infrastructure/sqlite/index_purge.py", "_copy", "is_symlink", 1): _1D,
    ("infrastructure/sqlite/index_purge.py", "purge_into", "exists", 1): _1D,
    ("infrastructure/sqlite/index_purge.py", "purge_into", "exists", 2): _1D,
    ("infrastructure/sqlite/index_store.py", "SqliteIndexStore.create", "exists", 1): _1D,
    (
        "infrastructure/sqlite/review_search_store.py",
        "SqliteReviewSearchStore._read",
        "is_dir",
        1,
    ): _1D,
    (
        "infrastructure/sqlite/review_search_store.py",
        "SqliteReviewSearchStore.dump",
        "exists",
        1,
    ): _1D,
    ("security/paths.py", "assert_no_symlink_escape", "is_symlink", 1): _1D,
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

    assert violations(set(), {stale: _1D}) == [f"stale row: {stale}"]


@pytest.mark.parametrize("reason", ["", "   "], ids=["empty", "whitespace"])
def test_a_row_without_a_reason_is_flagged(reason: str) -> None:
    key: Key = ("planted.py", "probe", "exists", 1)

    assert violations({key}, {key: reason}) == [f"row without a reason: {key}"]
