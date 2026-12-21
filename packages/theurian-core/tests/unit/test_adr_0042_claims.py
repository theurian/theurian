"""ADR-0042's repository facts, held from both sides (its *Compliance* item 2).

ADR-0042 ships no code, so its premises are measured claims about a tree where the
field does not exist yet. The fact half is derived from live source and goes RED
when the field lands or the set moves; the prose half is :data:`ADR_STATES`, RED
when one of the fragments below drifts.

**Reach.** The fact half reads ``$defs/opDeprecateItem`` and ``$defs/opUpsertRevision``
of ``schemas/migrations/migration.schema.json``, ``SURFACEABLE_STATUSES``, and the
literal ``STATUS_GATE_CALL_SITES``, ``SURFACEABLE_READ_ONLY_SITES`` and
``SURFACEABLE_PERSISTED_SITES`` assignments in ``test_gate_call_sites.py``. It does
not hold a call expression or the drafters' no-emit rule; both are D2c's pins.
"""

from __future__ import annotations

import ast
from typing import Final

import pytest
from adr_0037_support import collapsed
from adr_0039_support import ADR_DIR, MIGRATION_SCHEMA, REPO_ROOT, _schema

from theurian.domain.enums import SURFACEABLE_STATUSES, KnowledgeStatus

pytestmark = pytest.mark.unit

ADR_0042: Final = ADR_DIR / "0042-opt-in-historical-access-along-the-supersedes-chain.md"
REGISTER: Final = REPO_ROOT / "packages/theurian-core/tests/unit/test_gate_call_sites.py"


def _defs(operation: str) -> dict[str, object]:
    defs: dict[str, dict[str, object]] = _schema(MIGRATION_SCHEMA)["$defs"]
    return defs[operation]


@pytest.mark.parametrize("operation", ["opDeprecateItem", "opUpsertRevision"])
def test_neither_operation_carries_the_history_disclosure_field_yet(operation: str) -> None:
    """Decision 3.1: the field is D2c's, so it is absent today and an older Core refuses it."""
    properties = _defs(operation)["properties"]

    assert isinstance(properties, dict)
    assert "itemId" in properties, "the lookup reached the operation's real properties"
    assert "historyDisclosure" not in properties, (
        "ADR-0042 decision 3.1: the field has landed; D2c updates this pin and the ADR together."
    )


def test_opdeprecateitem_has_the_shape_context_states() -> None:
    """Context: `{op, itemId, reason?, supersededBy?}`, requiring `op` and `itemId`, closed."""
    shape = _defs("opDeprecateItem")

    assert isinstance(shape["properties"], dict)
    assert set(shape["properties"]) == {"op", "itemId", "reason", "supersededBy"}, MOVED
    assert shape["required"] == ["op", "itemId"], MOVED
    assert shape.get("additionalProperties") is False, MOVED


def test_opupsertrevision_refuses_an_unknown_property() -> None:
    """Decision 3.9: the fail-closed ground for no `apiVersion` bump."""
    assert _defs("opUpsertRevision").get("additionalProperties") is False, (
        "ADR-0042 decision 3.9's fail-closed ground moved: an older Core must refuse a document "
        "using the new field, so a change here moves decision 3.9 in the same change."
    )


MOVED: Final = (
    "ADR-0042 Context's operation shape moved. D2c adds the field and `expectedRevision` "
    "(decisions 3.1, 3.2) and updates this pin and Context together; any other change "
    "to the shape moves Context in the same change."
)


def test_the_surfaceable_set_is_unchanged() -> None:
    """Decision 1: the history predicate is separate, so this set never widens for it."""
    expected = {KnowledgeStatus.APPROVED, KnowledgeStatus.DRAFT, KnowledgeStatus.PROPOSED}

    assert expected == SURFACEABLE_STATUSES, (
        "ADR-0042 decision 1: D2c may not move SURFACEABLE_STATUSES, and alternative (a) "
        "rejects widening it. A change to this set takes its own ADR first (ADR-0039 decision 8)."
    )


def _register(*names: str) -> set[tuple[str, str]]:
    """The union of the literal set assignments ``names`` in ``test_gate_call_sites.py``."""
    found = {
        target.id: ast.literal_eval(node.value)
        for node in ast.parse(REGISTER.read_bytes()).body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and target.id in names
    }
    assert found.keys() == set(names)
    return set().union(*found.values())


#: The ADR counts ten and names three: `OkfExporter._walk`, `_readable_row`, `current_item`.
GATE_CALL_SITES: Final = {
    ("application/index_builder.py", "IndexBuilder._build"),
    ("application/migration_engine.py", "revisions_to_purge"),
    ("application/okf_export.py", "OkfExporter._walk"),
    ("application/visibility.py", "CanonicalVisibility._may_surface"),
    ("mcp/search.py", "_scan"),
    ("mcp/tools.py", "_readable_row"),
    ("mcp/tools.py", "register._draft_only_proposals.current_item"),
    ("application/item_labels.py", "readmitted_items"),
    ("application/proposal_service.py", "_refuse_a_retired_item"),
    ("application/permissive_moves.py", "_loosens"),
}


def test_the_status_gate_register_holds_the_ten_call_sites_decision_1_fixes() -> None:
    pinned = _register("STATUS_GATE_CALL_SITES")

    assert len(pinned) == 10, (
        "ADR-0042 decision 1 and Context say ten call sites; a change to the count moves them too."
    )
    assert pinned == GATE_CALL_SITES, (
        "The register moved. A rename updates GATE_CALL_SITES here; a change to the count or to "
        "the three sites the ADR names moves ADR-0042 decision 1 too."
    )


def test_the_surfaceable_set_has_the_four_direct_readers_decision_1_names() -> None:
    readers = _register("SURFACEABLE_READ_ONLY_SITES", "SURFACEABLE_PERSISTED_SITES")

    assert len(readers) == 4, (
        "ADR-0042 decision 1 says four direct readers; a change to the count moves it too."
    )


#: Sentences of ADR-0042, in its own markup and wrapped at will: the comparison
#: collapses whitespace, emphasis and code markers on both sides.
ADR_STATES: Final[dict[str, str]] = {
    "context-set": "`SURFACEABLE_STATUSES` is `{approved, draft, proposed}`",
    "context-ten": "It is called from the ten functions `STATUS_GATE_CALL_SITES` enumerates",
    "context-format": """`opDeprecateItem` is `{op, itemId, reason?, supersededBy?}`, with no
        `expectedRevision`, requires `op` and `itemId`, and is `additionalProperties: false`""",
    "context-refused-whole": "A property neither lists is refused whole.",
    "d1-unchanged": """`SURFACEABLE_STATUSES` and `may_surface` do not change, nor do the ten
        call sites' calls or the four direct readers.""",
    "d1-search": "`knowledge.search` gains no parameter and never consults it.",
    "d2-statuses": """**The predicate admits two statuses, `deprecated` and `superseded`**, and
        only on a row with a current revision, a live declaration (decision 3) and a
        sensitivity the caller's grant permits (decision 5).""",
    "d2-no-rejected": "so it admits no `rejected` row whatever chain that row sits in (D2b row d)",
    "d3-field": """`deprecateItem` and `upsertRevision` each gain one optional field,
        `historyDisclosure`, whose only value is `disclosable`.""",
    "d3-absence": "Absence means not disclosable.",
    "d3-predicate": """"Mandatory, not contingent" is held by the predicate, not the
        schema.""",
    "d3-no-row": """No row is served as history without the declaration, which is the
        author's explicit act in an explicit, reviewed write.""",
    "d3-additive": "**Additive: no `apiVersion` or `protocolVersion` bump.**",
    "alt-widen": "**(a) Widen `SURFACEABLE_STATUSES`**, as `docs/roadmap.md:886` worded it",
    "compliance-no-behaviour": "**This ADR ships no behaviour.**",
    "compliance-pin": "**D2b, a claims pin for this record**, both directions",
}


@pytest.mark.parametrize(("name", "fragment"), ADR_STATES.items(), ids=list(ADR_STATES))
def test_the_adr_still_states(name: str, fragment: str) -> None:
    assert collapsed(fragment) in collapsed(ADR_0042.read_text(encoding="utf-8")), (
        f"ADR-0042 no longer states ({name}):\n\n  {collapsed(fragment)}\n\nIf the fact this "
        f"sentence states still holds in the tree, restore the sentence; if the tree moved, the "
        f"sentence moves with it, in the same change."
    )
