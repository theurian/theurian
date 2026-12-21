"""ADR-0042's repository facts, held from both sides (its *Compliance* item 2).

ADR-0042 ships no code, so its premises are measured claims about a tree where the
field does not exist yet. The fact half is derived from live source and goes RED
when the field lands or the set moves; the prose half is :data:`ADR_STATES`, RED
when a sentence the fact half and the Phase D slices rely on drifts.

**Reach.** The fact half reads ``$defs/opDeprecateItem`` and ``$defs/opUpsertRevision``
of ``schemas/migrations/migration.schema.json``, ``SURFACEABLE_STATUSES``, and the
literal ``STATUS_GATE_CALL_SITES`` assignment in ``test_gate_call_sites.py``. It does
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
LANDS: Final = "D2c updates this pin and ADR-0042 together when the field lands or the set moves."


@pytest.mark.parametrize("operation", ["opDeprecateItem", "opUpsertRevision"])
def test_neither_operation_carries_the_history_disclosure_field_yet(operation: str) -> None:
    """Decision 3.1: the field is D2c's, so it is absent today and an older Core refuses it."""
    properties = _schema(MIGRATION_SCHEMA)["$defs"][operation]["properties"]

    assert "itemId" in properties, "the lookup reached the operation's real properties"
    assert "historyDisclosure" not in properties, f"ADR-0042 decision 3.1. {LANDS}"


def test_the_surfaceable_set_is_unchanged() -> None:
    """Decision 1: the history predicate is separate, so this set never widens for it."""
    expected = {KnowledgeStatus.APPROVED, KnowledgeStatus.DRAFT, KnowledgeStatus.PROPOSED}

    assert expected == SURFACEABLE_STATUSES, f"ADR-0042 decision 1. {LANDS}"


#: Decision 1's "ten call sites", by value.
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


def test_the_status_gate_register_holds_the_ten_call_sites_the_adr_names() -> None:
    [pinned] = [
        ast.literal_eval(node.value)
        for node in ast.parse(REGISTER.read_bytes()).body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "STATUS_GATE_CALL_SITES" for t in node.targets)
    ]

    assert len(pinned) == 10, f"ADR-0042 decision 1 says ten. {LANDS}"
    assert pinned == GATE_CALL_SITES, f"ADR-0042 decision 1. {LANDS}"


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
    "d2-statuses": "**The predicate admits two statuses, `deprecated` and `superseded`**",
    "d2-no-rejected": "so it admits no `rejected` row whatever chain that row sits in (D2b row d)",
    "d3-field": """`deprecateItem` and `upsertRevision` each gain one optional field,
        `historyDisclosure`, whose only value is `disclosable`.""",
    "d3-absence": "Absence means not disclosable.",
    "d3-predicate": """"Mandatory, not contingent" is held by the predicate, not the
        schema.""",
    "d3-additive": "**Additive: no `apiVersion` or `protocolVersion` bump.**",
    "alt-widen": "**(a) Widen `SURFACEABLE_STATUSES`**, as `docs/roadmap.md:886` worded it",
    "compliance-no-behaviour": "**This ADR ships no behaviour.**",
    "compliance-pin": "**D2b, a claims pin for this record**, both directions",
}


@pytest.mark.parametrize(("name", "fragment"), ADR_STATES.items(), ids=list(ADR_STATES))
def test_the_adr_still_states(name: str, fragment: str) -> None:
    assert collapsed(fragment) in collapsed(ADR_0042.read_text(encoding="utf-8")), (
        f"ADR-0042 no longer states ({name}):\n\n  {collapsed(fragment)}\n\nIf the fact half is "
        f"GREEN, the tree did not move and the record is what gets restored; if it is RED, the "
        f"sentence moves with the tree."
    )
