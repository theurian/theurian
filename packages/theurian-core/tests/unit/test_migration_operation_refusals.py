"""#849: a refused operation is named by field, or as an unknown operation, not as a failed `oneOf`.

`$defs/operation` is a `oneOf` over one branch per `op`; reporting the union's own
failure left the author a 524-character branch list and no field.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import pytest
import yaml
from adr_0039_support import SAMPLE, SCHEMAS, SECOND

from theurian.domain.errors import MigrationError
from theurian.infrastructure.filesystem.migration_loader import (
    _schema_rejection,
    _validator,
    load_migrations,
    validate_migration_document,
)
from theurian.security.yaml_loading import load_yaml_mapping

pytestmark = pytest.mark.unit

ITEM: Final = "domain.order-cancellation"
NEWER: Final = "a newer Theurian Core may define it"
UNKNOWN_OP: Final = "is not an operation this build knows"


def _document(*appended: dict[str, Any]) -> dict[str, Any]:
    document = dict(load_yaml_mapping((SAMPLE / ".theurian" / "migrations" / SECOND).read_text()))
    document["operations"] = [*document["operations"], *appended]
    return document


def _validate(document: dict[str, Any]) -> str:
    with pytest.raises(MigrationError) as refused:
        validate_migration_document(document, SCHEMAS)
    return str(refused.value)


def _load(tmp_path: Path, document: dict[str, Any]) -> str:
    root = tmp_path / "project"
    shutil.copytree(SAMPLE, root)
    (root / ".theurian" / "migrations" / SECOND).write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )
    with pytest.raises(MigrationError) as refused:
        load_migrations(root, root / ".theurian" / "migrations", SCHEMAS)
    return str(refused.value)


_SEAMS: Final = (
    pytest.param(lambda _, d: _validate(d), "invalid migration at operations/", id="validate"),
    pytest.param(_load, f"{SECOND} is invalid at operations/", id="load"),
)

#: (operation, fragments the refusal must carry). `deprecateItem` and `addRelation`
#: match their branch by `op`; the last two match no branch.
_FACES: Final = (
    (
        {"op": "deprecateItem", "itemId": ITEM, "historyDisclosure": "disclosable"},
        ("has the unexpected property", "'historyDisclosure'", "'deprecateItem'", NEWER),
    ),
    ({"op": "deprecateItem"}, ("missing the required property", "'itemId'")),
    (
        {
            "op": "addRelation",
            "sourceItemId": ITEM,
            "targetItemId": ITEM,
            "relationType": "traces_to",
        },
        ("does not satisfy 'enum'", "'traces_to'", "'addRelation'", NEWER),
    ),
    ({"op": "addTraceEdge", "itemId": ITEM}, (UNKNOWN_OP, "'addTraceEdge'")),
    ({"op": 7, "itemId": ITEM}, (UNKNOWN_OP, ": 7 is not")),
)


@pytest.mark.parametrize(("seam", "prefix"), _SEAMS)
@pytest.mark.parametrize(
    ("operation", "fragments"), _FACES, ids=["unknown-property", "required", "enum", "op", "op-int"]
)
def test_a_refused_operation_is_named_by_field_or_as_unknown_through_both_seams(
    tmp_path: Path,
    seam: Callable[[Path, dict[str, Any]], str],
    prefix: str,
    operation: dict[str, Any],
    fragments: tuple[str, ...],
) -> None:
    document = _document(operation)
    index = len(document["operations"]) - 1

    message = seam(tmp_path, document)

    assert f"{prefix}{index}" in message
    assert "'oneOf'" not in message
    for fragment in fragments:
        assert fragment in message


def test_a_branch_with_several_errors_names_the_first_and_counts_what_it_left_unnamed() -> None:
    """The author fixes one field per run. The first error names both missing
    properties, so the count is the errors it left unnamed: one `additionalProperties`
    naming both unknown fields, and the `relationType` enum."""
    document = _document(
        {"op": "addRelation", "fromItemId": ITEM, "toItemId": ITEM, "relationType": "traces_to"}
    )
    expected = (
        "invalid migration at operations/5: missing the required properties "
        "'sourceItemId', 'targetItemId' (and 2 more)"
    )

    first = _validate(document)

    assert first == expected


def _hostile_message(length: int, field: str) -> str:
    prefix = "\x1b[2J\n"
    value = prefix + "x" * (length - len(prefix))
    if field == "op":
        return _validate(_document({"op": value, "itemId": ITEM}))
    relation = {"op": "addRelation", "sourceItemId": ITEM, "targetItemId": ITEM}
    return _validate(_document({**relation, "relationType": value}))


@pytest.mark.parametrize(
    ("field", "reason"), [("relationType", "does not satisfy 'enum'"), ("op", UNKNOWN_OP)]
)
def test_a_hostile_value_stays_escaped_and_its_size_changes_the_message_by_one_digit(
    field: str, reason: str
) -> None:
    """#289: the author's value is bounded and cannot forge a terminal line."""
    message = _hostile_message(100_000, field)

    assert reason in message
    assert "\x1b" not in message
    assert "\n" not in message
    # 1,000,000 characters trips the document-size refusal first, so 10x down instead.
    assert len(_hostile_message(10_000, field)) + 1 == len(message)


def test_an_operation_without_an_op_is_not_worded_from_any_one_branch() -> None:
    """Every branch counts as `op`-matched there; picking the first would name its fields."""
    document = _document({"itemId": ITEM})
    union = next(e for e in _validator(SCHEMAS).iter_errors(document) if e.validator == "oneOf")

    message = _schema_rejection(union)

    assert "'oneOf'" in message
    assert "'kind'" not in message
