"""Every field `knowledge.trace` publishes is classified, and each is equal across the corpus pair.

ADR-0040 decision 9 row 4: nothing published is computed before the gate. The
schema walk below fixes which class each property belongs to, so a field added
to the response cannot be published unclassified; the per-field comparison then
holds each classified field equal between corpus A (which holds the withheld W
and the relations naming it) and corpus B (which never did), for every reason W
is withheld.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest

sys.path.append(str(Path(__file__).parent))
from test_knowledge_trace import (  # noqa: F401 -- fixtures, used by name
    BEYOND,
    HUB_EDGES,
    HUB_EDGES_OVER,
    HUB_OVER,
    HUB_UNDER,
    START,
    _trace,
    corpora,
    withheld_corpora,
)

from theurian.application.project_service import ProjectRegistry

pytestmark = pytest.mark.integration

SCHEMA_PATH: Final = (
    Path(__file__).resolve().parents[4] / "schemas/mcp/knowledge-trace-response.schema.json"
)

ECHO: Final = "request echo"
GATED: Final = "gated unit"
FUNCTION: Final = "function of gated units only"
WALK_RECORD: Final = "walk record"
CONSTANT: Final = "constant"

#: Every property pointer of the response schema, `$ref`s followed, `[]` for an array's items.
FIELD_CLASSES: Final[dict[str, tuple[str, str]]] = {
    "projectId": (ECHO, "the request's own argument"),
    "nodes": (GATED, "only nodes that passed the gate take a slot"),
    "nodes[].nodeType": (GATED, "a field of an admitted node"),
    "nodes[].nodeId": (GATED, "a field of an admitted node"),
    "edges": (GATED, "only edges whose item endpoints passed"),
    "edges[].edgeId": (GATED, "a field of an admitted edge"),
    "edges[].source": (GATED, "an endpoint of an admitted edge"),
    "edges[].source.nodeType": (GATED, "an endpoint of an admitted edge"),
    "edges[].source.nodeId": (GATED, "an endpoint of an admitted edge"),
    "edges[].target": (GATED, "an endpoint of an admitted edge"),
    "edges[].target.nodeType": (GATED, "an endpoint of an admitted edge"),
    "edges[].target.nodeId": (GATED, "an endpoint of an admitted edge"),
    "edges[].relationType": (GATED, "a field of an admitted edge"),
    "edges[].evidence": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].provider": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].sourceUri": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].repository": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].commitSha": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].blobSha": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].filePath": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].lineStart": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].lineEnd": (GATED, "stored evidence of an admitted edge"),
    "edges[].evidence[].externalId": (GATED, "stored evidence of an admitted edge"),
    "edges[].confidence": (GATED, "stored confidence of an admitted edge"),
    "relations": (GATED, "only relations both of whose ends passed"),
    "relations[].nodeId": (GATED, "a field of an admitted relation"),
    "relations[].relationType": (GATED, "a field of an admitted relation"),
    "relations[].targetItemId": (GATED, "a field of an admitted relation"),
    "relations[].note": (GATED, "a field of an admitted relation"),
    "truncated": (FUNCTION, "set only by admitting a unit that passed the gate (decision 7)"),
    "recordedEdgesWalked": (FUNCTION, "the count of admitted edges (decision 7)"),
    "recordedEdgesCommit": (WALK_RECORD, "the stored walk, identical in A and B (decision 3b)"),
    "recordedEdgesHistoryShallow": (WALK_RECORD, "the stored walk (decision 3b)"),
    "recordedEdgesDepthBounded": (WALK_RECORD, "the stored walk (decision 3b)"),
    "recordedEdgesBudgetBounded": (WALK_RECORD, "the stored walk (decision 3b)"),
    "recordedEdgesCapped": (WALK_RECORD, "the stored walk (decision 3b)"),
    "recordedEdgesCoverage": (CONSTANT, "always `not-claimed`"),
    "contentClassification": (CONSTANT, "SEC-15"),
    "mayContainInstructions": (CONSTANT, "SEC-15"),
    "executable": (CONSTANT, "SEC-15"),
}


def _resolve(root: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    ref = node.get("$ref")
    if ref is None:
        return node
    target: Any = root
    for part in ref.removeprefix("#/").split("/"):
        target = target[part]
    resolved: dict[str, Any] = target
    return resolved


#: The walk's allowlist, by position: every node it visits raises on any other
#: key, except `additionalProperties: false`. A keyword whose value holds a schema
#: is listed only where the walk descends it (`$defs` is reached through `$ref`).
NO_SUBSCHEMA: Final = frozenset(
    {"type", "description", "required", "const", "pattern", "maxLength", "maxItems",
     "minimum", "maximum"}
)  # fmt: skip
AT_ROOT: Final = NO_SUBSCHEMA | {"$schema", "$id", "title", "$defs", "properties"}
AT_OBJECT: Final = NO_SUBSCHEMA | {"properties"}
AT_ARRAY: Final = NO_SUBSCHEMA | {"items"}
AT_REF: Final = NO_SUBSCHEMA | {"$ref"}


def _refuse_unwalked(node: dict[str, Any], allowed: frozenset[str], at: str) -> None:
    for keyword in sorted(node.keys() - allowed):
        if keyword != "additionalProperties" or node[keyword] is not False:
            raise ValueError(f"unclassifiable `{keyword}` at `{at}`")


def schema_pointers(root: dict[str, Any]) -> Iterator[str]:
    """Every property of ``root``, as `a.b[].c`, following each `$ref`.

    Raises on any key outside its position's allowlist, at every node it visits.
    """

    def deref(raw: dict[str, Any], at: str) -> dict[str, Any]:
        if "$ref" in raw:
            _refuse_unwalked(raw, AT_REF, at)
        return _resolve(root, raw)

    def walk(node: dict[str, Any], prefix: str, allowed: frozenset[str]) -> Iterator[str]:
        _refuse_unwalked(node, allowed, prefix or "<root>")
        for name, raw in node.get("properties", {}).items():
            path = f"{prefix}{name}"
            yield path
            sub = deref(raw, path)
            if "items" in sub:
                _refuse_unwalked(sub, AT_ARRAY, path)
                yield from walk(deref(sub["items"], f"{path}[]"), f"{path}[].", AT_OBJECT)
            else:
                yield from walk(sub, f"{path}.", AT_OBJECT)

    yield from walk(root, "", AT_ROOT)


def _live_schema() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema


def test_every_published_property_is_classified_and_no_class_names_a_missing_one() -> None:
    """A field added to the response without a class is published unreviewed against row 4."""
    published = set(schema_pointers(_live_schema()))

    assert published - FIELD_CLASSES.keys() == set(), "published but unclassified"
    assert FIELD_CLASSES.keys() - published == set(), "classified but not published"


def test_a_constant_is_exactly_a_property_the_schema_pins_with_const() -> None:
    schema = _live_schema()
    pinned = {name for name, sub in schema["properties"].items() if "const" in sub}

    assert pinned == {p for p, (cls, _) in FIELD_CLASSES.items() if cls == CONSTANT}


def test_the_walk_follows_a_ref_and_names_a_property_added_behind_one() -> None:
    """The control for the walk itself: a property under `$defs/anchor` is reached via `$ref`."""
    schema = _live_schema()
    before = set(schema_pointers(schema))
    schema["$defs"]["anchor"]["properties"]["extra"] = {"type": "string"}

    after = set(schema_pointers(schema))

    assert after - before == {"edges[].evidence[].extra"}
    assert before == FIELD_CLASSES.keys(), "the unmodified schema adds nothing: green control"


LEAK: Final = {"type": "object", "properties": {"leak": {"type": "string"}}}
LEAF: Final = ("properties", "edges", "items", "properties", "confidence")
ARRAY: Final = ("properties", "edges")
REF: Final = (*LEAF[:-1], "evidence", "items")


@pytest.mark.parametrize(
    ("node", "keyword", "value", "at"),
    [
        *((LEAF, keyword, value, "edges[].confidence.") for keyword, value in [
            ("oneOf", [LEAK]), ("anyOf", [{"type": "number"}, LEAK]),
            ("additionalProperties", LEAK), ("dependencies", {"x": LEAK}),
            ("unevaluatedItems", LEAK), ("additionalItems", LEAK),
        ]),
        (LEAF, "items", {"type": "array", "items": LEAK}, "edges[].confidence[]."),
        *((ARRAY, keyword, value, "edges") for keyword, value in [
            ("prefixItems", [LEAK]), ("contains", LEAK), ("anyOf", [LEAK]),
            ("properties", {"leak": {}}), ("unevaluatedItems", LEAK), ("additionalItems", LEAK),
        ]),
        *((REF, keyword, value, "edges[].evidence[]") for keyword, value in [
            ("anyOf", [LEAK]), ("properties", {"leak": {}}),
        ]),
    ],
)  # fmt: skip
def test_the_walk_refuses_a_shape_it_cannot_classify(
    node: tuple[str, ...], keyword: str, value: Any, at: str
) -> None:
    """A field behind a keyword the walk does not descend would be published unclassified."""
    schema = _live_schema()
    target = schema
    for part in node:
        target = target[part]
    target[keyword] = value

    with pytest.raises(ValueError, match=re.escape(f"`{keyword}` at `{at}`")):
        list(schema_pointers(schema))


def _values(node: Any, parts: list[str]) -> list[Any]:
    if not parts:
        return [node]
    head, *rest = parts
    if head.endswith("[]"):
        return [v for item in node[head[:-2]] for v in _values(item, rest)]
    return _values(node[head], rest)


def values_at(response: dict[str, Any], pointer: str) -> list[Any]:
    return _values(response, pointer.split("."))


REQUESTS: Final = (
    {"startId": START, "depth": 4},
    {"startId": BEYOND, "depth": 4},
    {"startId": "src/start.py", "startType": "code"},
    {"startId": HUB_EDGES, "depth": 1},
    {"startId": HUB_EDGES_OVER, "depth": 1},
    {"startId": HUB_OVER, "depth": 1},
    {"startId": HUB_UNDER, "depth": 1},
)


@pytest.mark.asyncio
async def test_every_classified_field_is_equal_across_the_corpus_pair(
    withheld_corpora: tuple[ProjectRegistry, ProjectRegistry],  # noqa: F811 -- the fixture
) -> None:
    """Row 4, per field: a published value computed before the gate would differ here.

    Iterates ``FIELD_CLASSES`` so a new field cannot be skipped, over requests that
    reach each hop kind and both limits, for each reason W is withheld.

    The pair holds the same recorded edge rows (decision 3b), so an edge counted or
    admitted before its gate is equal in A and B and not seen here; that face is
    held by ``test_the_limits_count_only_what_passed_the_gate`` and its neighbours in
    ``test_knowledge_trace.py``. What differs between A and B is W's row and the
    relations naming it, which is what this comparison reaches.
    """
    a, b = withheld_corpora
    unequal: list[str] = []
    seen: dict[str, bool] = dict.fromkeys(FIELD_CLASSES, False)
    truncations: set[bool] = set()

    for request in REQUESTS:
        in_a, in_b = await _trace(a, **request), await _trace(b, **request)
        truncations.add(in_a["truncated"])
        for pointer in FIELD_CLASSES:
            at_a, at_b = values_at(in_a, pointer), values_at(in_b, pointer)
            seen[pointer] = seen[pointer] or bool(at_a)
            if at_a != at_b:
                unequal.append(f"{pointer} for {request}: {at_a!r} != {at_b!r}")

    assert unequal == []
    assert [p for p, held in seen.items() if not held] == [], "a field no request exercised"
    assert truncations == {True, False}, "both values of `truncated` must be compared"
