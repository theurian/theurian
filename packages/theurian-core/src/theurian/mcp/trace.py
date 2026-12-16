"""The traversal ADR-0040 decisions 6-9 specify for ``knowledge.trace``.

The caller passes in both gates; this module never imports ``mcp/tools.py``,
which defines them. ``run_trace`` fills ``verdicts`` with ``read_endpoint``'s
answers, and ``relation_visible`` must read and fill that same memo, so a request
reads each endpoint at most once and a relation hop and an edge hop cannot
disagree about an item.

Nothing here keys on ``state_hash``, and no response field is computed before
the gate: counts and limits take only units that passed it, except a ``CODE``
start, which is the caller's own string and takes a node slot ungated (ADR-0040
decision 7).
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Any, Final, NoReturn

from theurian.domain.context import RequestContext
from theurian.domain.enums import RelationType, TraceNodeType
from theurian.domain.errors import InvalidIdentifierError, TheurianError
from theurian.domain.identifiers import ItemId
from theurian.domain.knowledge import KnowledgeItem, KnowledgeRelation
from theurian.domain.specification import TraceabilityEdge, TraceNode
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore
from theurian.mcp.results import SAFETY

MAX_DEPTH: Final = 4
DEFAULT_DEPTH: Final = 2
MAX_NODES: Final = 100
MAX_EDGES: Final = 500
#: ``startId``'s published ``maxLength``.
MAX_START_ID_CHARS: Final = 1000
#: ``startType``'s, ``direction``'s and ``edgeType``'s published ``maxLength``. A registering
#: handler must apply it through ``bounded`` before ``_closed_value``, the parse ADR-0040
#: decision 8 keeps in the handler.
MAX_VOCABULARY_CHARS: Final = 200

type EndpointRead = Callable[[ItemId], KnowledgeItem | None]
type RelationGate = Callable[[KnowledgeRelation], bool]


class TraceQueryError(TheurianError):
    """A trace request outside its bounds; ``_forwarding`` republishes the message as is."""


def bounded(name: str, value: str, limit: int) -> str:
    """``value``, or a refusal giving its length and never quoting it."""
    if len(value) > limit:
        msg = (
            f"`{name}` is {len(value)} characters long, and a trace accepts at most "
            f"{limit}. Nothing was traced. Send a shorter `{name}`."
        )
        raise TraceQueryError(msg)
    return value


class TraceDirection(StrEnum):
    """Which way a recorded traceability edge is followed from the node being expanded.

    A relation hop ignores it (decided 2026-12-08, #1034): a node's
    ``knowledge_relations`` rows are followed whichever end it holds, as ``knowledge.get``
    lists them, because either end of an invertible type can state the relation.
    """

    OUTGOING = "outgoing"
    INCOMING = "incoming"
    BOTH = "both"


def run_trace(  # noqa: PLR0913 -- the request's parameters, its two gates and their shared memo
    store: SqliteCanonicalStore,
    context: RequestContext,
    *,
    start: TraceNode,
    direction: TraceDirection,
    edge_type: RelationType | None,
    depth: int,
    verdicts: dict[ItemId, KnowledgeItem | None],
    read_endpoint: EndpointRead,
    relation_visible: RelationGate,
    refuse_start: Callable[[], NoReturn],
) -> dict[str, Any]:
    bounded("startId", start.node_id, MAX_START_ID_CHARS)
    if not 1 <= depth <= MAX_DEPTH:
        msg = f"`depth` must be between 1 and {MAX_DEPTH}."
        raise TraceQueryError(msg)
    walk = _Walk(
        store=store,
        context=context,
        direction=direction,
        edge_type=edge_type,
        verdicts=verdicts,
        read_endpoint=read_endpoint,
        relation_visible=relation_visible,
    )
    # One snapshot: an apply landing mid-walk is invisible (ADR-0040 decision 9 row 8).
    with store.read_snapshot():
        # No second judgement here: a row `read_endpoint` answers has already passed one.
        if start.node_type is TraceNodeType.KNOWLEDGE and walk.item(start.node_id) is None:
            refuse_start()
        walk.nodes[_key(start)] = start
        frontier = [start]
        for _ in range(depth):
            frontier = [new for node in frontier for new in walk.expand(node)]
            if walk.truncated or not frontier:
                break

        record = store.walk_record()

    return {
        "projectId": context.project_id.value,
        "nodes": [
            {"nodeType": n.node_type.value, "nodeId": n.node_id} for n in walk.nodes.values()
        ],
        "edges": [_edge_payload(e) for e in walk.edges],
        "relations": walk.relations,
        "truncated": walk.truncated,
        "recordedEdgesCommit": record.walk_commit if record else None,
        "recordedEdgesWalked": len(walk.edges),
        "recordedEdgesHistoryShallow": bool(record and record.shallow_digest is not None),
        "recordedEdgesDepthBounded": bool(record and record.depth_bounded),
        "recordedEdgesBudgetBounded": bool(record and record.budget_bounded),
        "recordedEdgesCapped": bool(record and record.capped_digest is not None),
        "recordedEdgesCoverage": "not-claimed",
        **SAFETY,
    }


def _key(node: TraceNode) -> tuple[str, str]:
    return (node.node_type.value, node.node_id)


def _edge_payload(edge: TraceabilityEdge) -> dict[str, Any]:
    return {
        "edgeId": edge.edge_id.value,
        "source": {"nodeType": edge.source.node_type.value, "nodeId": edge.source.node_id},
        "target": {"nodeType": edge.target.node_type.value, "nodeId": edge.target.node_id},
        "relationType": edge.relation_type.value,
        "evidence": [
            {
                "provider": a.provider,
                "sourceUri": a.source_uri,
                "repository": a.repository,
                "commitSha": a.commit_sha,
                "blobSha": a.blob_sha,
                "filePath": a.file_path,
                "lineStart": a.line_start,
                "lineEnd": a.line_end,
                "externalId": a.external_id,
            }
            for a in edge.evidence
        ],
        "confidence": edge.confidence,
    }


class _Walk:
    def __init__(  # noqa: PLR0913 -- one request's fixed inputs
        self,
        *,
        store: SqliteCanonicalStore,
        context: RequestContext,
        direction: TraceDirection,
        edge_type: RelationType | None,
        verdicts: dict[ItemId, KnowledgeItem | None],
        read_endpoint: EndpointRead,
        relation_visible: RelationGate,
    ) -> None:
        self._store = store
        self._context = context
        self._direction = direction
        self._edge_type = edge_type
        self._read = read_endpoint
        self._relation_visible = relation_visible
        self._verdicts = verdicts
        self._seen_edges: set[str] = set()
        self._seen_relations: set[tuple[str, str, str]] = set()
        self.nodes: dict[tuple[str, str], TraceNode] = {}
        self.edges: list[TraceabilityEdge] = []
        self.relations: list[dict[str, Any]] = []
        self.truncated = False

    def endpoint(self, item_id: ItemId) -> KnowledgeItem | None:
        if item_id not in self._verdicts:
            self._verdicts[item_id] = self._read(item_id)
        return self._verdicts[item_id]

    def item(self, raw: str) -> KnowledgeItem | None:
        try:
            return self.endpoint(ItemId(raw))
        except InvalidIdentifierError:
            return None

    def expand(self, node: TraceNode) -> list[TraceNode]:
        added: list[TraceNode] = []
        # Once truncated, nothing more is listed, gate-read or admitted, in this node's
        # loops or the rest of the frontier: the response holds what came before the limit.
        if self.truncated:
            return added
        for edge in self._edges_at(node):
            if not self._edge_passes(edge) or edge.edge_id.value in self._seen_edges:
                continue
            other = edge.target if edge.source == node else edge.source
            if not self._admit(other, added):
                break
            self._seen_edges.add(edge.edge_id.value)
            self.edges.append(edge)
        if node.node_type is TraceNodeType.KNOWLEDGE and not self.truncated:
            for listed in self._store.list_relations_by_literal_id(
                self._context, ItemId(node.node_id)
            ):
                # `edgeType` matches either form of an invertible row and publishes the
                # form equal to it, so a filtered trace answers the same from either end
                # (decided 2026-12-08, #1034). Unfiltered, the form listed is kept.
                relation = next(
                    (
                        r
                        for r in (listed, listed.inverse)
                        if r is not None
                        and (self._edge_type is None or r.relation_type is self._edge_type)
                    ),
                    None,
                )
                if relation is None or not self._relation_visible(relation):
                    continue
                # One key for a row and its mirror, so both ends publish it once; a
                # database storing both orientations of one pair publishes one row.
                row = min(
                    (r.source_item_id.value, r.relation_type.value, r.target_item_id.value)
                    for r in (relation, relation.inverse)
                    if r is not None
                )
                if row in self._seen_relations:
                    continue
                near = relation.source_item_id.value == node.node_id
                far = relation.target_item_id if near else relation.source_item_id
                if not self._admit(TraceNode(TraceNodeType.KNOWLEDGE, far.value), added):
                    break
                self._seen_relations.add(row)
                self.relations.append(
                    {
                        # Not `node`: an incoming non-invertible row is returned
                        # unmirrored, and would read as a self-edge (#812).
                        "nodeId": relation.source_item_id.value,
                        "relationType": relation.relation_type.value,
                        "targetItemId": relation.target_item_id.value,
                        "note": relation.note,
                    }
                )
        return added

    def _edges_at(self, node: TraceNode) -> list[TraceabilityEdge]:
        found: list[TraceabilityEdge] = []
        if self._direction is not TraceDirection.INCOMING:
            found += self._store.list_traceability_edges(self._context, source=node)
        if self._direction is not TraceDirection.OUTGOING:
            found += self._store.list_traceability_edges(self._context, target=node)
        return found

    def _edge_passes(self, edge: TraceabilityEdge) -> bool:
        if self._edge_type is not None and edge.relation_type is not self._edge_type:
            return False
        items = [n for n in (edge.source, edge.target) if n.node_type is TraceNodeType.KNOWLEDGE]
        return bool(items) and all(self.item(n.node_id) is not None for n in items)

    def _admit(self, node: TraceNode, added: list[TraceNode]) -> bool:
        """Count a gated unit against its limit; a full limit sets ``truncated`` instead."""
        if len(self.edges) + len(self.relations) >= MAX_EDGES:
            self.truncated = True
            return False
        if _key(node) in self.nodes:
            return True
        if len(self.nodes) >= MAX_NODES:
            self.truncated = True
            return False
        self.nodes[_key(node)] = node
        added.append(node)
        return True
