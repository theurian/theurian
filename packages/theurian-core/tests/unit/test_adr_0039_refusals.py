"""ADR-0039's measured refusals: what an unknown value meets today, and the freeze.

``test_adr_0039_claims.py`` names the rest of the pin and states its reach.
"""

from __future__ import annotations

import ast
import collections
import copy
import re
import shutil
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any, Final

import pytest
import typer
import yaml
from adr_0037_support import collapsed, revision
from adr_0039_support import (
    MIGRATION_SCHEMA,
    SAMPLE,
    SCHEMAS,
    SECOND,
    SRC,
    _adr,
    _function,
    _named,
    _schema,
    _spelled,
    _trees,
)
from jsonschema import ValidationError
from threat_model_claims import WORD_FOR_COUNT
from typer.testing import CliRunner, Result

from theurian.application.migration_engine import (
    verify_no_applied_migration_changed,
    verify_no_applied_migration_removed,
)
from theurian.application.okf_import import ImportedConcept, ImportRefusal, _map_concept
from theurian.cli import propose_commands
from theurian.cli.propose_commands import propose_app
from theurian.domain.context import RequestContext
from theurian.domain.enums import (
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    TrustLevel,
    may_surface,
)
from theurian.domain.errors import (
    MigrationChecksumMismatchError,
    MigrationError,
    MigrationHistoryMissingError,
)
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.domain.migration import (
    MIGRATION_API_VERSION,
    MIGRATION_ENGINE_VERSION,
    LoadedMigrations,
)
from theurian.infrastructure.filesystem.migration_loader import (
    MAX_ECHOED_VALUE,
    load_migrations,
    validate_migration_document,
)
from theurian.infrastructure.sqlite.connection import (
    StateDatabaseUnreadableError,
    create_database,
)
from theurian.infrastructure.sqlite.store import (
    SqliteCanonicalStore,
    _edge_from_row,
    _item_from_row,
    _reading,
    _relation_from_row,
    _revision_from_row,
)
from theurian.mcp.tools import ToolError, _closed_value
from theurian.security import load_yaml_mapping

pytestmark = pytest.mark.unit


def _governed_positions() -> set[tuple[str, str]]:
    """``(definition, property)`` for every place the schema admits a governed value."""
    defs = _schema(MIGRATION_SCHEMA)["$defs"]
    enum_defs = {name for name, body in defs.items() if "enum" in body}
    positions = {("<root>", "apiVersion")}
    for definition, body in defs.items():
        for prop, value in body.get("properties", {}).items():
            if value.get("$ref", "").removeprefix("#/$defs/") in enum_defs or "enum" in value:
                positions.add((definition, prop))
            elif prop == "op" and "const" in value:
                positions.add(("operation", "op"))
    return positions


#: The sample project lacks these two operations, so every refusal case appends them
#: with legal values: the control loads with them, and a planted value is the only
#: difference between the control and the refused copy.
_APPENDED: Final = (
    {
        "op": "removeRelation",
        "sourceItemId": "domain.order-cancellation",
        "relationType": "constrained_by",
        "targetItemId": "architecture.auth-policy",
    },
    {
        "op": "changeSensitivity",
        "itemId": "domain.order-cancellation",
        "sensitivity": "confidential",
        "reason": "Reclassified.",
    },
)


#: One case per governed position (the input grammar), plus the ADR's own
#: `registerSpecification renamed away`: (position, operation, path, planted value).
_CASES: Final = (
    (("opCreateItem", "kind"), "createItem", ("kind",), "requirement"),
    (("revisionMetadata", "kind"), "upsertRevision", ("metadata", "kind"), "requirement"),
    (("opAddRelation", "relationType"), "addRelation", ("relationType",), "traces_to"),
    (("opRemoveRelation", "relationType"), "removeRelation", ("relationType",), "traces_to"),
    (("revisionMetadata", "status"), "upsertRevision", ("metadata", "status"), "archived"),
    (("opCreateItem", "sensitivity"), "createItem", ("sensitivity",), "secret"),
    (("revisionMetadata", "sensitivity"), "upsertRevision", ("metadata", "sensitivity"), "secret"),
    (("opChangeSensitivity", "sensitivity"), "changeSensitivity", ("sensitivity",), "secret"),
    (("opCreateItem", "trustLevel"), "createItem", ("trustLevel",), "verified"),
    (("revisionMetadata", "trustLevel"), "upsertRevision", ("metadata", "trustLevel"), "verified"),
    (("opRegisterSpecification", "status"), "registerSpecification", ("status",), "archived"),
    (("operation", "op"), "addEvidence", ("op",), "addTrace"),
    (("operation", "op"), "registerSpecification", ("op",), "registerSpec"),
)


def _document() -> dict[str, Any]:
    return dict(load_yaml_mapping((SAMPLE / ".theurian" / "migrations" / SECOND).read_text()))


def _plant(document: dict[str, Any], op: str, path: Sequence[str], value: str) -> int:
    """Replace one value in place; the operation's index."""
    index = [operation["op"] for operation in document["operations"]].index(op)
    target = document["operations"][index]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return index


def _project(tmp_path: Path, document: Mapping[str, Any]) -> Path:
    root = tmp_path / "project"
    shutil.copytree(SAMPLE, root)
    (root / ".theurian" / "migrations" / SECOND).write_text(
        yaml.safe_dump(dict(document), sort_keys=False), encoding="utf-8"
    )
    return root


def _load(root: Path) -> LoadedMigrations:
    return load_migrations(root, root / ".theurian" / "migrations", SCHEMAS)


def _refusal(root: Path) -> MigrationError:
    with pytest.raises(MigrationError) as refused:
        _load(root)
    return refused.value


def test_the_refusal_cases_cover_every_position_the_schema_admits_a_governed_value_in() -> None:
    held_apart = ("<root>", "apiVersion")  # its own test, below: its refusal is exact

    assert {position for position, *_ in _CASES} | {held_apart} == _governed_positions()


@pytest.mark.parametrize(
    ("position", "op", "path", "value"),
    _CASES,
    ids=[f"{position[0]}.{position[1]}-{op}" for position, op, _, _ in _CASES],
)
def test_the_loader_refuses_an_unknown_value_by_field_and_says_a_newer_core_may_define_it(
    tmp_path: Path, position: tuple[str, str], op: str, path: tuple[str, ...], value: str
) -> None:
    """ADR-0039 *Context*, *Negative*: the refusal names the field and the value (#849).

    A value this build's enum or `op` const does not hold is what a newer Core may
    send; the author must be told which one, and that it is a version question.
    """
    control = _document()
    control["operations"].extend(copy.deepcopy(_APPENDED))
    planted = copy.deepcopy(control)
    index = _plant(planted, op, path, value)

    _load(_project(tmp_path / "control", control))
    refused = _refusal(_project(tmp_path / "planted", planted))

    message = str(refused)
    assert type(refused) is MigrationError
    assert isinstance(refused.__cause__, ValidationError), "refused at an enum constructor"
    assert message.startswith(f"{SECOND} is invalid at operations/{index}")
    assert "'oneOf'" not in message
    assert repr(value) in message
    if path == ("op",):
        assert "is not an operation this build knows" in message
    else:
        assert f"{op!r}" in message
        assert path[-1] in message
        assert "a newer Theurian Core may define it" in message


def test_an_unknown_api_version_is_refused_at_the_schema_const_before_an_unknown_member(
    tmp_path: Path,
) -> None:
    document = _document()
    document["apiVersion"] = "theurian.dev/v2"
    _plant(document, "createItem", ("kind",), "requirement")

    refused = _refusal(_project(tmp_path, document))
    quoted = (
        f"is invalid at apiVersion: does not satisfy 'const' (expected "
        f"{MIGRATION_API_VERSION!r}); the value there is 'theurian.dev/v2'"
    )

    assert isinstance(refused.__cause__, ValidationError), "reached the compiled comparison"
    assert str(refused) == f"{SECOND} {quoted}"
    assert collapsed(quoted) in _adr()


def test_a_legal_note_no_longer_truncates_the_unknown_relation_type_out_of_the_refusal(
    tmp_path: Path,
) -> None:
    """#849 closed ADR-0039's residual: a 990-character legal `note` used to push the
    unknown value out of the whole-operation echo; the refusal now names it at its field.
    """
    note = "x" * 990
    control = _document()
    _plant(control, "addRelation", ("note",), note)
    planted = copy.deepcopy(control)
    _plant(planted, "addRelation", ("relationType",), "traces_to")
    limit = _schema(MIGRATION_SCHEMA)["$defs"]["opAddRelation"]["properties"]["note"]["maxLength"]

    _load(_project(tmp_path / "control", control))
    message = str(_refusal(_project(tmp_path / "planted", planted)))

    assert len(note) < limit == MAX_ECHOED_VALUE == 1_000
    assert "relationType" in message
    assert "'traces_to'" in message


def test_the_proposal_services_validator_refuses_at_the_loaders_seam() -> None:
    validate_migration_document(_document(), SCHEMAS)

    for op, path, value in (
        ("addRelation", ("relationType",), "traces_to"),
        ("addEvidence", ("op",), "addTrace"),
    ):
        document = _document()
        index = _plant(document, op, path, value)
        with pytest.raises(MigrationError) as refused:
            validate_migration_document(document, SCHEMAS)

        assert str(refused.value).startswith(f"invalid migration at operations/{index}")
        assert "'oneOf'" not in str(refused.value)


def test_a_new_api_version_is_refused_by_name_as_an_unknown_operation_is() -> None:
    """Decision 3's *What it buys*: the clearer refusal the operation bump is kept for."""
    unknown_op = _document()
    unknown_op["operations"][0]["op"] = "addTrace"
    new_version = _document()
    new_version["apiVersion"] = "theurian.dev/v2"

    refusals = []
    for document in (unknown_op, new_version):
        with pytest.raises(MigrationError) as refused:
            validate_migration_document(document, SCHEMAS)
        refusals.append(str(refused.value))

    assert refusals[0].startswith("invalid migration at operations/0")
    assert "is not an operation this build knows" in refusals[0]
    assert "'addTrace'" in refusals[0]
    assert "'oneOf'" not in refusals[0]
    assert refusals[1] == (
        "invalid migration at apiVersion: does not satisfy 'const' (expected 'theurian.dev/v1'); "
        "the value there is 'theurian.dev/v2'"
    )


def test_the_v1_gate_skips_an_unknown_op_for_the_validator_to_refuse() -> None:
    """Read from source, as the ADR's row is: the skip is the ``continue``."""
    gate = _function("application/proposal_service.py", "_refuse_operations_outside_the_v1_set")
    skips = [
        handler.body
        for node in ast.walk(gate)
        if isinstance(node, ast.Try) and "OperationKind" in _spelled(ast.Module(node.body, []))
        for handler in node.handlers
        if handler.type is not None and _named(handler.type) == "ValueError"
    ]
    wrap = _function("application/proposal_service.py", "_refuse_a_document_the_schema_rejects")
    raised = {
        _named(node.exc.func)
        for node in ast.walk(wrap)
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
    }

    assert [[type(statement) for statement in body] for body in skips] == [[ast.Continue]]
    assert raised == {"ProposalError"}


def test_closed_value_names_the_field_and_the_valid_set_but_not_the_value() -> None:
    valid = ", ".join(member.value for member in KnowledgeKind)

    with pytest.raises(ToolError) as refused:
        _closed_value(KnowledgeKind, "requirement", "kind")

    assert str(refused.value) == f"`kind` must be one of: {valid}."
    assert collapsed(str(refused.value)) in _adr()
    assert _closed_value(KnowledgeKind, "domain", "kind") is KnowledgeKind.DOMAIN


def test_propose_kind_is_refused_at_option_parsing_naming_the_value_and_the_valid_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Message and param measured through CliRunner on typer 0.29.1: typer 0.29
    # validates with Pydantic, hence the "Value error, " prefix.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "data"))
    drafted: list[object] = []
    monkeypatch.setattr(propose_commands, "_draft", lambda inputs, **_: drafted.append(inputs))
    (tmp_path / "body.md").write_text("Body.\n", encoding="utf-8")
    valid = ", ".join(repr(member.value) for member in KnowledgeKind)

    def invoke(kind: str) -> Result:
        args = [
            "--item-id", "01K1AAAAAAAAAAAAAAAAAAAAAA",
            "--title", "A title",
            "--kind", kind,
            "--owner", "owner",
            "--author", "author",
            "--description", "A description",
            "--body-file", "body.md",
            "--agent-id", "agent",
            "--task-id", "task",
            "--model", "model",
            "--reasoning", "reason",
        ]  # fmt: skip
        return CliRunner().invoke(propose_app, args, standalone_mode=False)

    refused = invoke("requirement")
    assert drafted == []
    accepted = invoke("domain")

    assert isinstance(refused.exception, typer.BadParameter)
    assert refused.exception.param is not None
    assert refused.exception.param.opts == ["--kind"]
    assert str(refused.exception) == f"Value error, 'requirement' is not one of {valid}."
    assert len(drafted) == 1
    assert accepted.exception is None


def test_okf_import_refuses_a_concept_of_an_unknown_type_on_its_own(tmp_path: Path) -> None:
    (tmp_path / "decisions").mkdir()
    for name, kind in (("unknown", "specification"), ("known", "domain")):
        (tmp_path / "decisions" / f"{name}.md").write_text(
            f"---\ntype: {kind}\ntitle: A concept\nstatus: stable\n---\n\nBody.\n",
            encoding="utf-8",
        )

    refused = _map_concept(tmp_path, PurePosixPath("decisions/unknown.md"))
    mapped = _map_concept(tmp_path, PurePosixPath("decisions/known.md"))

    assert refused == ImportRefusal(
        kind="concept", key="decisions/unknown.md", literal="unrecognized type: 'specification'"
    )
    assert isinstance(mapped, ImportedConcept)
    assert mapped.kind is KnowledgeKind.DOMAIN


def test_okf_import_drafts_every_relation_verbatim_into_one_document_refused_whole() -> None:
    """Read from source, as the ADR's row is."""
    operation = _function("application/okf_import.py", "_relation_operation")
    draft = _function("application/okf_import.py", "_draft_relations")
    carried = {
        key.value: ast.unparse(value)
        for node in ast.walk(operation)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
    }
    [handler] = [
        handler
        for node in ast.walk(draft)
        if isinstance(node, ast.Try)
        for handler in node.handlers
    ]
    [refusal] = [
        node
        for node in ast.walk(handler)
        if isinstance(node, ast.Call) and _named(node.func) == "ImportRefusal"
    ]
    drafts = [
        node
        for node in ast.walk(draft)
        if isinstance(node, ast.Call) and _named(node.func) == "draft_from_document"
    ]

    assert carried["relationType"] == "entry.type"
    assert {k.arg: ast.unparse(k.value) for k in refusal.keywords}.items() >= {
        ("kind", "KIND_RELATIONS"),
        ("key", "'addRelation'"),
    }
    assert (
        isinstance(handler.body[-1], ast.Return) and ast.unparse(handler.body[-1]) == "return None"
    )
    assert len(drafts) == 1


def _item_row() -> dict[str, object]:
    return {
        "item_id": "domain.example",
        "project_id": "demo",
        "namespace": "domain",
        "kind": "domain",
        "status": "approved",
        "current_revision_id": None,
        "owner": "team",
        "trust_level": "reviewed",
        "sensitivity": "internal",
        "valid_from": "2026-09-30T00:00:00+00:00",
        "valid_to": None,
        "tenant_id": "local",
        "acl_group": "default",
    }


def _relation_row() -> dict[str, object]:
    return {
        "project_id": "demo",
        "source_item_id": "domain.example",
        "relation_type": "constrained_by",
        "target_item_id": "domain.other",
        "created_at": "2026-09-30T00:00:00+00:00",
        "note": None,
    }


def _edge_row() -> dict[str, object]:
    return {
        "edge_id": "01K1DEFEDG01234567890ABCDE",
        "project_id": "demo",
        "source_type": "code",
        "source_id": "services/auth/token.py",
        "relation_type": "related_to",
        "target_type": "knowledge",
        "target_id": "domain.example",
        "evidence": "[]",
        "confidence": 0.5,
        "created_at": "2026-09-30T00:00:00+00:00",
        "source_commit": "c" * 40,
    }


def _revision_row() -> dict[str, object]:
    fixture = revision()
    return {
        **_item_row(),
        "revision_id": fixture.revision_id.value,
        "item_id": fixture.item_id.value,
        "migration_id": fixture.migration_id.value,
        "title": fixture.title,
        "body": fixture.body,
        "content_type": str(fixture.content_type),
        "content_sha256": fixture.content_sha256.value,
        "scope_paths": "[]",
        "labels": '["authored-in-theurian"]',
        "author": fixture.author,
        "created_at": "2026-09-30T00:00:00+00:00",
        "source_commit": None,
        "structured": None,
    }


#: Each decoder the ADR's store row and its Amendment 2 name, plus the three wire-enumerated
#: columns decision 8 says ``_item_from_row`` decodes: (decode, a valid row, column, planted, enum).
_DECODERS: Final[
    dict[str, tuple[Callable[[Any], object], Callable[[], dict[str, object]], str, str, type]]
] = {
    "item": (_item_from_row, _item_row, "kind", "requirement", KnowledgeKind),
    "item-status": (_item_from_row, _item_row, "status", "archived", KnowledgeStatus),
    "item-sensitivity": (_item_from_row, _item_row, "sensitivity", "secret", Sensitivity),
    "item-trust-level": (_item_from_row, _item_row, "trust_level", "verified", TrustLevel),
    "revision": (
        lambda row: _revision_from_row(row, ()),
        _revision_row,
        "kind",
        "requirement",
        KnowledgeKind,
    ),
    "relation": (_relation_from_row, _relation_row, "relation_type", "traces_to", RelationType),
    "edge": (_edge_from_row, _edge_row, "relation_type", "traces_to", RelationType),
}


@pytest.mark.parametrize("decoder", _DECODERS)
def test_a_store_row_naming_an_unknown_member_reads_as_an_unreadable_database(
    decoder: str,
) -> None:
    decode, valid, column, value, cls = _DECODERS[decoder]
    quoted = (
        "This project's state database cannot be read (ValueError): it is damaged, or holds a "
        "value this build cannot interpret."
    )

    with _reading():
        decode(valid())
    with pytest.raises(StateDatabaseUnreadableError) as refused, _reading():
        decode({**valid(), column: value})

    assert value not in str(refused.value)
    assert str(refused.value).startswith(f"{quoted} A state database")
    assert collapsed(quoted) in _adr()
    assert "delete `.theurian/state/` and run `theurian migrate apply`" in str(refused.value)
    assert isinstance(refused.value.__cause__, ValueError)
    assert str(refused.value.__cause__) == f"{value!r} is not a valid {cls.__name__}"


def test_every_store_read_decodes_its_row_inside_the_reading_guard() -> None:
    tree = _trees()["infrastructure/sqlite/store.py"]
    decoders = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.endswith("_from_row")
    }
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and "_reading" in _spelled(node.items[0].context_expr):
            guarded |= {id(inner) for inner in ast.walk(node)}
        elif isinstance(node, ast.Call) and _named(node.func) in {"_read_one", "_read_all"}:
            guarded |= {id(inner) for arg in node.args for inner in ast.walk(arg)}
        elif isinstance(node, ast.FunctionDef) and node.name in decoders:
            guarded |= {id(inner) for inner in ast.walk(node)}
    references = [
        node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in decoders
    ]
    readers = {
        name: _function("infrastructure/sqlite/store.py", name)
        for name in ("_read_one", "_read_all")
    }

    assert {"_item_from_row", "_revision_from_row", "_relation_from_row", "_edge_from_row"} <= {
        node.id for node in references
    }, "positive control: the key no longer sees the four decoders the ADR names"
    assert [node.lineno for node in references if id(node) not in guarded] == []
    for name, reader in readers.items():
        [block] = [node for node in ast.walk(reader) if isinstance(node, ast.With)]
        assert "_reading" in _spelled(block.items[0].context_expr), name
        assert "mapper" in _spelled(ast.Module(block.body, [])), name


def _row_mapping_keys(text: str) -> tuple[int, collections.Counter[str]]:
    """The two greps store.py's *Row mapping* comment pastes, over ``text``."""
    code = [line for line in text.splitlines() if not line.startswith("#")]
    references = sum("_from_row" in line and not line.startswith("def ") for line in code)
    return references, collections.Counter(re.findall(r"_[a-z_]+_from_row", "\n".join(code)))


def test_the_row_mapping_comment_states_what_its_two_pasted_keys_print() -> None:
    """On ``main`` the comment said 16 while its first key printed 25, and nothing caught it."""
    text = (SRC / "infrastructure/sqlite/store.py").read_text(encoding="utf-8")
    block = text.split("# -- Row mapping", 1)[1].split("\n\n", 1)[0]
    comment = collapsed(" ".join(line.removeprefix("#") for line in block.splitlines()))
    references, mappers = _row_mapping_keys(text)
    mapped, many = (WORD_FOR_COUNT[n] for n in (len(mappers), sum(c > 2 for c in mappers.values())))
    control = "def _a_from_row():\n# _a_from_row\n    _a_from_row, _b_from_row\n"

    assert _row_mapping_keys(control) == (1, {"_a_from_row": 2, "_b_from_row": 1}), (
        "positive control: a column-0 comment is skipped, a def line counts in the second key only"
    )
    assert (
        f"is {references} over {mapped} mappers, and {many} of the {mapped} are reached from more "
        "than one place"
    ) in comment


def _state_database(path: Path, status: str) -> Path:
    """A real state database holding one item row whose ``trust_level`` no build defines."""
    create_database(path, "0" * 64, MIGRATION_ENGINE_VERSION)
    row = {**_item_row(), "status": status, "trust_level": "verified"}
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO projects (project_id, root_path, default_branch, knowledge_directory, "
            "registered_at) VALUES ('demo', '/demo', 'main', '.theurian', :valid_from)",
            row,
        )
        connection.execute(
            "INSERT INTO knowledge_items (item_id, project_id, namespace, kind, status, "
            "current_revision_id, owner, trust_level, sensitivity, valid_from, valid_to, "
            "tenant_id, acl_group) VALUES (:item_id, :project_id, :namespace, :kind, :status, "
            ":current_revision_id, :owner, :trust_level, :sensitivity, :valid_from, :valid_to, "
            ":tenant_id, :acl_group)",
            row,
        )
    return path


_DEMO: Final = RequestContext(project_id=ProjectId("demo"))


def _search_fallback_read(store: SqliteCanonicalStore) -> tuple[object, ...]:
    """``_scan``'s store read under the widest gate: every flag, every level granted."""
    return store.list_items_by_status(
        _DEMO,
        statuses=frozenset(s for s in KnowledgeStatus if may_surface(s, include_unapproved=True)),
        sensitivities=frozenset(Sensitivity),
    )


def test_the_search_fallback_filters_a_withheld_row_in_sql_before_it_decodes_it(
    tmp_path: Path,
) -> None:
    """Decision 8's exception to #853's decode-before-gate order.

    A withheld row naming a member this build lacks answers as absent on ``_scan``'s
    read and is refused on ``knowledge.get``'s, which decodes before its gate.
    """
    withheld = _state_database(tmp_path / "withheld.sqlite3", "rejected")
    visible = _state_database(tmp_path / "visible.sqlite3", "approved")

    with SqliteCanonicalStore(withheld) as store:
        listed = _search_fallback_read(store)
        with pytest.raises(StateDatabaseUnreadableError):
            store.get_item_metadata(_DEMO, ItemId("domain.example"))
    with SqliteCanonicalStore(visible) as store, pytest.raises(StateDatabaseUnreadableError):
        _search_fallback_read(store)

    assert listed == ()


def test_the_search_fallback_resolves_its_statuses_before_the_store_read() -> None:
    scan = _function("mcp/search.py", "_scan")
    [read] = [
        node
        for node in ast.walk(scan)
        if isinstance(node, ast.Call) and _named(node.func) == "list_items_by_status"
    ]
    statuses = {keyword.arg: keyword.value for keyword in read.keywords}["statuses"]
    [resolved] = [
        node
        for node in ast.walk(scan)
        if isinstance(node, ast.Assign)
        and [ast.unparse(target) for target in node.targets] == [ast.unparse(statuses)]
    ]

    assert "may_surface" in _spelled(resolved.value)
    assert (resolved.lineno, resolved.col_offset) < (read.lineno, read.col_offset)


def _history(root: Path) -> dict[Any, str]:
    return {m.migration_id: m.checksum.value for m in _load(root).migration_set}


def test_an_applied_migration_edited_in_place_is_refused(tmp_path: Path) -> None:
    root = _project(tmp_path, _document())
    recorded = _history(root)
    verify_no_applied_migration_changed(recorded, _load(root).migration_set)
    migration = root / ".theurian" / "migrations" / SECOND

    migration.write_text(migration.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")

    with pytest.raises(MigrationChecksumMismatchError):
        verify_no_applied_migration_changed(recorded, _load(root).migration_set)


def test_an_applied_migration_deleted_is_refused(tmp_path: Path) -> None:
    root = _project(tmp_path, _document())
    applied = tuple(_history(root).items())
    verify_no_applied_migration_removed(applied, _load(root).migration_set)

    (root / ".theurian" / "migrations" / SECOND).unlink()

    with pytest.raises(MigrationHistoryMissingError):
        verify_no_applied_migration_removed(applied, _load(root).migration_set)
