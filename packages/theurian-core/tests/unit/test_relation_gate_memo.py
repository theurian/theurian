"""`_relation_is_visible`'s `memo`: one request's verdicts by item id (#1034)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Final

import pytest

from theurian.domain.context import RequestContext
from theurian.domain.enums import (
    KnowledgeKind,
    KnowledgeStatus,
    RelationType,
    Sensitivity,
    TrustLevel,
)
from theurian.domain.identifiers import ItemId, ProjectId, RevisionId
from theurian.domain.knowledge import KnowledgeItem, KnowledgeRelation
from theurian.domain.values import ValidityPeriod
from theurian.mcp.tools import _relation_is_visible

pytestmark = pytest.mark.unit

PROJECT: Final = ProjectId("sample")
CONTEXT: Final = RequestContext(project_id=PROJECT)
MOMENT: Final = datetime(2026, 9, 29, tzinfo=UTC)
VISIBLE: Final = KnowledgeItem(
    item_id=ItemId("a"),
    project_id=PROJECT,
    namespace="orders",
    kind=KnowledgeKind.DOMAIN,
    status=KnowledgeStatus.APPROVED,
    current_revision_id=RevisionId("01K1DEFREV01234567890ABCDE"),
    owner="orders-team",
    trust_level=TrustLevel.REVIEWED,
    sensitivity=Sensitivity.INTERNAL,
    validity=ValidityPeriod(valid_from=MOMENT),
)


class _Counted:
    """`_gated_endpoint`'s one read, answered from one item and counted."""

    def __init__(self) -> None:
        self.reads: Counter[ItemId] = Counter()

    def get_item_exact_metadata(
        self, _context: RequestContext, item_id: ItemId
    ) -> KnowledgeItem | None:
        self.reads[item_id] += 1
        return VISIBLE if item_id == VISIBLE.item_id else None


def test_an_empty_shared_memo_is_filled_and_then_read_instead_of_the_store() -> None:
    """An empty memo is still the request's: tested as `is not None`, never as truthiness."""
    store = _Counted()
    memo: dict[ItemId, KnowledgeItem | None] = {}
    relation = KnowledgeRelation(
        PROJECT, VISIBLE.item_id, RelationType.RELATED_TO, ItemId("b"), MOMENT, None
    )

    verdicts = [
        _relation_is_visible(
            store,  # type: ignore[arg-type]
            CONTEXT,
            relation,
            include_unapproved=False,
            visible_sensitivities=frozenset(Sensitivity),
            memo=memo,
        )
        for _ in range(2)
    ]

    assert verdicts == [False, False]
    assert memo == {VISIBLE.item_id: VISIBLE, ItemId("b"): None}
    assert store.reads == {VISIBLE.item_id: 1, ItemId("b"): 1}
