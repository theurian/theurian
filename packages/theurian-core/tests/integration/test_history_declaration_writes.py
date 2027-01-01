"""The history declaration's write side, and that nothing reads it (ADR-0042 decision 3, #273).

Operations are constructed in memory, since no document needs to exist to drive the
engine; the rows are read back from a real state database.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final

import pytest
from fakes import FrozenClock, InMemoryWriter

from theurian.application.migration_engine import MigrationEngine
from theurian.domain.enums import (
    HistoryDisclosure,
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    TrustLevel,
)
from theurian.domain.errors import (
    RevisionConflictError,
    StatusTransitionError,
)
from theurian.domain.identifiers import ItemId, MigrationId, ProjectId, RevisionId
from theurian.domain.knowledge import SourceAnchor
from theurian.domain.migration import (
    MIGRATION_ENGINE_VERSION,
    AddAlias,
    AddRelation,
    ChangeOwner,
    ChangeSensitivity,
    CreateItem,
    DeprecateItem,
    Migration,
    MigrationSet,
    Operation,
    RemoveRelation,
    RestoreItem,
    RevisionMetadataSpec,
    UpsertRevision,
)
from theurian.domain.project import Project
from theurian.domain.values import MARKDOWN, ContentHash
from theurian.infrastructure.sqlite.connection import (
    SchemaVersionMismatchError,
    create_database,
    open_read_connection,
    write_transaction,
)
from theurian.infrastructure.sqlite.store import SqliteWriter

pytestmark = pytest.mark.integration

PROJECT: Final = ProjectId("demo")
NOW: Final = datetime(2026, 8, 2, tzinfo=UTC)
ITEM: Final = ItemId("architecture.auth-policy")
OTHER: Final = ItemId("architecture.caching-policy")
REV_1: Final = RevisionId("01K1REV00101234567890ABCDE")
REV_2: Final = RevisionId("01K1REV00201234567890ABCDE")
BODY: Final = "A body."
DECLARE: Final = HistoryDisclosure.DISCLOSABLE


def _mig(n: int) -> str:
    return f"01K1AAAAA{n}01234567890ABCDE"


def _migration(n: int, *operations: Operation) -> Migration:
    """Migration ``n``, dated August ``n`` so that a renewal moves the date."""
    return Migration(
        migration_id=MigrationId(_mig(n)),
        created_at=datetime(2026, 8, n, tzinfo=UTC),
        author="engineer@example.com",
        operations=operations,
        checksum=ContentHash.of_text(_mig(n)),
        source_path=f"{_mig(n)}.yaml",
    )


def _row(n: int, revision: RevisionId = REV_1) -> tuple[str, str, str, str]:
    return (ITEM.value, revision.value, _mig(n), datetime(2026, 8, n, tzinfo=UTC).isoformat())


def _revise(
    status: KnowledgeStatus,
    *,
    revision: RevisionId = REV_1,
    expected: RevisionId | None = None,
    declared: bool = False,
) -> UpsertRevision:
    return UpsertRevision(
        item_id=ITEM,
        revision_id=revision,
        content_file_path="../knowledge/a.md",
        metadata=RevisionMetadataSpec(
            title="Auth policy",
            content_type=MARKDOWN,
            kind=KnowledgeKind.ARCHITECTURE,
            namespace="backend",
            status=status,
            owner="platform-team",
            trust_level=TrustLevel.REVIEWED,
            source_anchors=(SourceAnchor(provider="git", source_uri="git://demo/a.md"),),
        ),
        content_sha256=ContentHash.of_text(BODY),
        expected_revision=expected,
        history_disclosure=DECLARE if declared else None,
    )


def _deprecate(*, declared: bool = False, expected: RevisionId | None = REV_1) -> DeprecateItem:
    return DeprecateItem(
        item_id=ITEM, expected_revision=expected, history_disclosure=DECLARE if declared else None
    )


def _create(item: ItemId) -> CreateItem:
    return CreateItem(
        item_id=item,
        kind_=KnowledgeKind.ARCHITECTURE,
        namespace="backend",
        owner="platform-team",
    )


#: ITEM approved at REV_1, and a second item for relations to point at.
FIRST: Final = _migration(1, _create(ITEM), _revise(KnowledgeStatus.APPROVED), _create(OTHER))


def _engine() -> MigrationEngine:
    return MigrationEngine(FrozenClock(NOW), {ContentHash.of_text(BODY).value: BODY})


class _State:
    """A state database the engine applies into, one migration set at a time."""

    def __init__(self, directory: Path) -> None:
        self.database = directory / "state.sqlite"
        self.lock = directory / "write.lock"
        self.applied: list[Migration] = []
        create_database(self.database, "a" * 64, MIGRATION_ENGINE_VERSION)
        with write_transaction(self.database, self.lock) as connection:
            SqliteWriter(connection).register_project(
                Project(
                    project_id=PROJECT,
                    root_path="/tmp/demo",  # noqa: S108 - a value, never opened
                    repository_url="https://example.com/demo",
                    default_branch="main",
                    knowledge_directory=PurePosixPath(".theurian"),
                    registered_at=NOW,
                )
            )

    def apply(self, *migrations: Migration) -> None:
        with write_transaction(self.database, self.lock) as connection:
            _engine().apply(
                SqliteWriter(connection),
                PROJECT,
                MigrationSet.ordered((*self.applied, *migrations)),
            )
        self.applied += migrations

    def query(self, sql: str) -> list[tuple[str, ...]]:
        with closing(sqlite3.connect(self.database)) as raw:
            return raw.execute(sql).fetchall()

    def declarations(self) -> list[tuple[str, ...]]:
        return self.query(
            "SELECT item_id, revision_id, migration_id, created_at FROM history_declarations"
        )


@pytest.fixture
def state(tmp_path: Path) -> _State:
    built = _State(tmp_path)
    built.apply(FIRST)
    return built


# -- declaring ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("operation", "revision"),
    [
        (_deprecate(declared=True), REV_1),
        (
            _revise(KnowledgeStatus.DEPRECATED, revision=REV_2, expected=REV_1, declared=True),
            REV_2,
        ),
        (
            _revise(KnowledgeStatus.SUPERSEDED, revision=REV_2, expected=REV_1, declared=True),
            REV_2,
        ),
    ],
    ids=["deprecateItem", "upsert-deprecated", "upsert-superseded"],
)
def test_a_declaring_write_records_the_body_current_after_it(
    state: _State, operation: Operation, revision: RevisionId
) -> None:
    state.apply(_migration(2, operation))

    assert state.declarations() == [_row(2, revision)]


def test_a_declaring_self_transition_records_a_declaration(state: _State) -> None:
    """Decision 3.1: an item already ``deprecated`` can still be declared."""
    state.apply(_migration(2, _deprecate()))
    assert state.declarations() == []

    state.apply(_migration(3, _deprecate(declared=True)))

    assert state.declarations() == [_row(3)]


def test_the_field_beside_a_status_that_is_not_history_records_nothing(state: _State) -> None:
    """Decision 3.1: "beside any other status it is inert"."""
    state.apply(
        _migration(
            2, _revise(KnowledgeStatus.APPROVED, revision=REV_2, expected=REV_1, declared=True)
        )
    )

    assert state.declarations() == []


# -- ending and renewing ------------------------------------------------------------


@pytest.mark.parametrize(
    "ending",
    [
        _deprecate(),
        _revise(KnowledgeStatus.DEPRECATED, revision=REV_2, expected=REV_1),
        _revise(KnowledgeStatus.DEPRECATED),
        RestoreItem(item_id=ITEM),
    ],
    ids=["deprecateItem", "upsertRevision", "in-place-redeclaration", "restoreItem"],
)
def test_a_later_status_or_revision_write_without_the_field_ends_the_declaration(
    state: _State, ending: Operation
) -> None:
    """Decision 3.3: consent covers one body in one status, never a later one."""
    state.apply(_migration(2, _deprecate(declared=True)))
    assert state.declarations() == [_row(2)]

    state.apply(_migration(3, ending))

    assert state.declarations() == []


def test_a_write_carrying_the_field_renews_the_declaration_and_redates_it(state: _State) -> None:
    state.apply(_migration(2, _deprecate(declared=True)))

    state.apply(_migration(3, _deprecate(declared=True)))

    assert state.declarations() == [_row(3)]


@pytest.mark.parametrize(
    "operation",
    [
        ChangeSensitivity(item_id=ITEM, sensitivity=Sensitivity.CONFIDENTIAL, reason="r"),
        AddRelation(
            source_item_id=ITEM, relation_type=RelationType.RELATED_TO, target_item_id=OTHER
        ),
        RemoveRelation(
            source_item_id=ITEM, relation_type=RelationType.RELATED_TO, target_item_id=OTHER
        ),
        AddAlias(alias=ItemId("architecture.auth"), item_id=ITEM),
    ],
    ids=["changeSensitivity", "addRelation", "removeRelation", "addAlias"],
)
def test_a_write_that_is_neither_status_nor_revision_keeps_the_declaration(
    state: _State, operation: Operation
) -> None:
    state.apply(_migration(2, _deprecate(declared=True)))

    state.apply(_migration(3, operation))

    assert state.declarations() == [_row(2)]


# -- expectedRevision (decision 3.2, ADR-0006) --------------------------------------


@pytest.mark.parametrize("declared", [True, False], ids=["declaring", "plain"])
def test_a_deprecation_naming_a_stale_revision_applies_none_of_its_migration(
    state: _State, declared: bool
) -> None:
    """A declaration must cover the body its author read, not one landed since. The
    earlier ``changeOwner`` shows the whole migration is refused."""
    stale = _migration(
        2,
        ChangeOwner(item_id=ITEM, owner="someone-else"),
        _deprecate(declared=declared, expected=REV_2),
    )

    with pytest.raises(RevisionConflictError):
        state.apply(stale)

    assert state.query("SELECT status, owner FROM knowledge_items ORDER BY item_id")[0] == (
        "approved",
        "platform-team",
    )
    assert state.declarations() == []


# -- rejected (ADR-0041) ------------------------------------------------------------


@pytest.mark.parametrize(
    "operation",
    [
        _deprecate(declared=True),
        _revise(KnowledgeStatus.DEPRECATED, revision=REV_2, expected=REV_1, declared=True),
    ],
    ids=["deprecateItem", "upsertRevision"],
)
def test_a_declaring_move_out_of_rejected_records_nothing(operation: Operation) -> None:
    """The in-memory writer has no transaction to roll back, so it shows a declaration
    written ahead of the guard's refusal."""
    rejected = _migration(2, _revise(KnowledgeStatus.REJECTED))
    writer = InMemoryWriter()
    engine = _engine()
    engine.apply(writer, PROJECT, MigrationSet.ordered((FIRST, rejected)))

    with pytest.raises(StatusTransitionError):
        engine.apply(
            writer,
            PROJECT,
            MigrationSet.ordered((FIRST, rejected, _migration(3, operation))),
        )

    assert writer.declarations == {}


# -- the schema version -------------------------------------------------------------


def test_a_v5_state_database_is_refused_at_open(state: _State) -> None:
    """A v5 database has no ``history_declarations`` table to record into. The literal 5
    catches a reverted bump, which a ``SCHEMA_VERSION - 1`` check cannot."""
    with closing(sqlite3.connect(state.database)) as raw, raw:
        raw.execute("UPDATE schema_metadata SET schema_version = 5")

    with pytest.raises(SchemaVersionMismatchError):
        open_read_connection(state.database)


# -- no reader (AC1.8) --------------------------------------------------------------

SRC: Final = Path(__file__).resolve().parents[2] / "src/theurian"
_KEY: Final = re.compile(r"history_declaration|declare_history")

_ENGINE: Final = "application/migration_engine.py"
_STORE: Final = "infrastructure/sqlite/store.py"
_SCHEMA: Final = "infrastructure/sqlite/schema.py"
_SIX: Final = "(ADR-0042 decision 3, #273): a"
_DECLARATION: Final = "self, declaration: HistoryDeclaration"
_ENDED: Final = "self, project_id: ProjectId, item_id: ItemId"


def test_the_declaration_is_named_only_by_its_ddl_and_its_writes() -> None:
    """D2c-1 ships no reader; the read side is D2c-2, which updates this set with the
    two-corpora legs for what it adds. The key is the table's and the two methods' names
    over every file under ``src/theurian``: a reader that builds the name at run time,
    or iterates every table, names neither and is not held here."""
    hits = {
        (path.relative_to(SRC).as_posix(), line.strip())
        for path in SRC.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
        for line in path.read_text(encoding="utf-8").splitlines()
        if _KEY.search(line)
    }

    assert hits == {
        (_SCHEMA, f"#: **6** adds the `history_declarations` table below {_SIX}"),
        (_SCHEMA, "CREATE TABLE history_declarations ("),
        (_ENGINE, f"def declare_history({_DECLARATION}) -> None: ..."),
        (_ENGINE, f"def end_history_declaration({_ENDED}) -> None: ..."),
        (_ENGINE, "writer.declare_history("),
        (_ENGINE, "writer.end_history_declaration(landed.project_id, landed.item_id)"),
        (_STORE, f"def declare_history({_DECLARATION}) -> None:"),
        (_STORE, '"INSERT OR REPLACE INTO history_declarations "'),
        (_STORE, f"def end_history_declaration({_ENDED}) -> None:"),
        (_STORE, '"DELETE FROM history_declarations WHERE project_id = ? AND item_id = ?",'),
    }
