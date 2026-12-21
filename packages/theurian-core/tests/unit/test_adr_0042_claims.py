"""ADR-0042's repository facts, held from both sides (its *Compliance* item 2).

ADR-0042 ships no code, so its premises are measured claims about a tree where the
field does not exist yet. The prose half is :data:`ADR_STATES`, RED when one of the
fragments below drifts.

**Reach.** The fact half holds exactly: ``historyDisclosure`` absent from both
operations; ``SURFACEABLE_STATUSES``; ``opDeprecateItem``'s key set, ``required`` set
and ``additionalProperties``; ``opUpsertRevision``'s ``additionalProperties``;
``STATUS_GATE_CALL_SITES`` by value; and the count of ``SURFACEABLE_DIRECT_READERS``.
The readers' classification, read-only against persisted, is not held here, nor is a
call expression or the drafters' no-emit rule; the last two are D2c's pins.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Final

import pytest
from adr_0037_support import collapsed
from adr_0039_support import ADR_DIR, MIGRATION_SCHEMA, _schema

from theurian.domain.enums import SURFACEABLE_STATUSES, KnowledgeStatus

sys.path.append(str(Path(__file__).parent))
from test_gate_call_sites import STATUS_GATE_CALL_SITES, SURFACEABLE_DIRECT_READERS

pytestmark = pytest.mark.unit

ADR_0042: Final = ADR_DIR / "0042-opt-in-historical-access-along-the-supersedes-chain.md"


def _defs(operation: str) -> dict[str, Any]:
    defs: dict[str, dict[str, Any]] = _schema(MIGRATION_SCHEMA)["$defs"]
    return defs[operation]


@pytest.mark.parametrize("operation", ["opDeprecateItem", "opUpsertRevision"])
def test_neither_operation_carries_the_history_disclosure_field_yet(operation: str) -> None:
    """Decision 3.1: the field is D2c's, so it is absent today and an older Core refuses it."""
    properties = _defs(operation)["properties"]

    assert "itemId" in properties, "the lookup reached the operation's real properties"
    assert "historyDisclosure" not in properties, (
        "ADR-0042 decision 3.1: the field has landed; D2c updates this pin and the ADR together."
    )


def test_opdeprecateitem_has_the_shape_context_states() -> None:
    """Context: `{op, itemId, reason?, supersededBy?}`, requiring `op` and `itemId`, closed."""
    shape = _defs("opDeprecateItem")

    assert set(shape["properties"]) == {"op", "itemId", "reason", "supersededBy"}, SHAPE
    assert set(shape["required"]) == {"op", "itemId"}, SHAPE
    assert shape.get("additionalProperties") is False, SHAPE


def test_opupsertrevision_refuses_an_unknown_property() -> None:
    """Decision 3.9: the fail-closed ground for no `apiVersion` bump."""
    assert _defs("opUpsertRevision").get("additionalProperties") is False, SHAPE


SHAPE: Final = "An operation's shape moved: update this pin and ADR-0042 together."


def test_the_surfaceable_set_is_unchanged() -> None:
    """Decision 1: the history predicate is separate, so this set never widens for it."""
    expected = {KnowledgeStatus.APPROVED, KnowledgeStatus.DRAFT, KnowledgeStatus.PROPOSED}

    assert expected == SURFACEABLE_STATUSES, (
        "ADR-0042 decision 1: D2c may not move SURFACEABLE_STATUSES, and alternative (a) "
        "rejects widening it. A change to this set takes its own ADR first (ADR-0039 decision 8)."
    )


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
    moved = "STATUS_GATE_CALL_SITES moved: update GATE_CALL_SITES here and ADR-0042 together."

    assert len(STATUS_GATE_CALL_SITES) == 10, moved
    assert STATUS_GATE_CALL_SITES == GATE_CALL_SITES, moved


def test_the_surfaceable_set_has_the_four_direct_readers_decision_1_counts() -> None:
    assert len(SURFACEABLE_DIRECT_READERS) == 4, (
        "SURFACEABLE_DIRECT_READERS no longer has four entries: "
        "update this pin and ADR-0042 together."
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
    "context-replay-order": """The bullet above is false, and a measurement refuted it: replay
        order does not differ between clones.""",
    "context-new-database": """So a set changed at any migration id names a different database,
        one only that set is applied into, and a new one receives the whole set in the set's
        one application order""",
    "d3.2-ordering-shape": """The requirement stands; its reason is the ordering shape alone.
        Absent a `dependsOn` between them, a revision write whose migration id sorts before the
        declaration's, but which merges after it, replays before the declaration on every
        clone.""",
}
#: Blockquote markers dropped, so an amendment's wrapped sentence reads whole.
_TEXT: Final = collapsed(re.sub(r"(?m)^\s*>", "", ADR_0042.read_text(encoding="utf-8")))


@pytest.mark.parametrize(("name", "fragment"), ADR_STATES.items(), ids=list(ADR_STATES))
def test_the_adr_still_states(name: str, fragment: str) -> None:
    assert collapsed(fragment) in _TEXT, (
        f"ADR-0042 no longer states ({name}):\n\n  {collapsed(fragment)}\n\nIf ADR-0042 changed "
        f"deliberately, or the tree moved with it, update ADR_STATES[{name!r}] in the same "
        f"change; otherwise restore the sentence."
    )
