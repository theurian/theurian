"""The fixed JSON nesting ceiling (SEC-8, T-6, #1042)."""

from __future__ import annotations

import ast
import json
import pathlib
from collections.abc import Iterator
from typing import Final

import pytest
from hang_guard import CAN_INTERRUPT_A_HANG, fails_rather_than_hanging

import theurian
from theurian.security.json_loading import MAX_JSON_NESTING, JsonNestingError, load_json

pytestmark = pytest.mark.unit


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def test_the_ceiling_is_pinned() -> None:
    assert MAX_JSON_NESTING == 256, "load-bearing; changing it is a security decision"


def test_a_document_at_the_ceiling_parses_and_one_level_past_it_is_refused() -> None:
    at_the_ceiling = _nested(MAX_JSON_NESTING)
    assert load_json(at_the_ceiling) == json.loads(at_the_ceiling)

    with pytest.raises(JsonNestingError) as caught:
        load_json(_nested(MAX_JSON_NESTING + 1))
    assert isinstance(caught.value, json.JSONDecodeError)
    assert str(caught.value) == (
        f"more than {MAX_JSON_NESTING} levels of nesting: "
        f"line 1 column {MAX_JSON_NESTING + 1} (char {MAX_JSON_NESTING})"
    ), "the refusal names the ceiling and the bracket that crossed it"


def test_objects_nest_toward_the_ceiling_as_arrays_do() -> None:
    def objects(depth: int) -> str:
        return '{"a":' * depth + "0" + "}" * depth

    assert load_json(objects(MAX_JSON_NESTING)) == json.loads(objects(MAX_JSON_NESTING))
    with pytest.raises(JsonNestingError):
        load_json(objects(MAX_JSON_NESTING + 1))


@pytest.mark.parametrize("sibling", ["[]", "{}"])
def test_closed_siblings_add_no_depth(sibling: str) -> None:
    """More siblings than the ceiling, two levels deep: a scan that counted
    opening brackets rather than depth would refuse it."""
    document = "[" + ",".join([sibling] * (MAX_JSON_NESTING + 1)) + "]"
    assert load_json(document) == json.loads(document)


def test_a_document_no_interpreter_can_decode_is_refused_by_the_ceiling_not_the_decoder() -> None:
    """Past the deepest onset measured anywhere (465,619 levels, 3.14 under
    ``ulimit -s 65520``), so a check made after ``json.loads`` raises
    ``RecursionError`` here rather than ``JsonNestingError``."""
    with pytest.raises(JsonNestingError):
        load_json(_nested(1_000_000))


def test_brackets_inside_strings_do_not_count_toward_the_ceiling() -> None:
    """An escaped quote does not end a string, so the brackets after it are text too."""
    text = json.dumps("[" * (MAX_JSON_NESTING + 10) + '"[{')
    document = "[" * MAX_JSON_NESTING + text + "]" * MAX_JSON_NESTING
    assert load_json(document) == json.loads(document)


@pytest.mark.skipif(not CAN_INTERRUPT_A_HANG, reason="needs SIGALRM to bound the scan")
def test_an_unterminated_string_is_scanned_in_linear_time() -> None:
    """Quadratic here measured 12.6 s at 32,000 escaped quotes; this is 200,000."""
    with (
        fails_rather_than_hanging(5, waiting_for="the nesting scan of an unterminated string"),
        pytest.raises(json.JSONDecodeError, match="Unterminated string"),
    ):
        load_json('["' + '\\"' * 200_000)


@pytest.mark.parametrize(
    "document",
    [
        '{"a": ["é"]}'.encode(),
        '{"a": ["é"]}'.encode("utf-8-sig"),
        '{"a": ["é"]}'.encode("utf-16"),
        b'{"a": "\xed\xa0\x80"}',
        b'{"a": "\xff"}',
    ],
    ids=["utf-8", "utf-8-bom", "utf-16-bom", "lone-surrogate", "invalid-utf-8"],
)
def test_bytes_decode_exactly_as_json_loads_decodes_them(document: bytes) -> None:
    try:
        expected: object = json.loads(document)
    except UnicodeDecodeError as exc:
        with pytest.raises(UnicodeDecodeError) as caught:
            load_json(document)
        assert str(caught.value) == str(exc)
        return
    assert load_json(document) == expected


def test_bytes_are_scanned_after_decoding() -> None:
    with pytest.raises(JsonNestingError):
        load_json(_nested(MAX_JSON_NESTING + 1).encode("utf-16"))


#: The names of ``json`` that decode nothing; any other is a decoder.
_NOT_A_DECODER: Final = frozenset({"dumps", "JSONDecodeError", "detect_encoding"})

#: Packages that decode JSON whatever is taken from them, beside ``json.*``.
_DECODER_PACKAGES: Final = frozenset({"_json", "pydantic", "pydantic_core"})

#: Methods that decode JSON: Starlette's ``Request.json``, pydantic's, ``JSONDecoder``'s.
_DECODER_METHODS: Final = frozenset({"json", "model_validate_json", "validate_json", "raw_decode"})

_STORE_ROWS: Final = (
    "columns only Core writes (its own json.dumps, or a migration refused past "
    "MAX_DOCUMENT_NESTING); no arm here grades a refusal, and routing costs ~5x per row"
)

#: ``(module, function)`` -> (reaches allowed there, why).
_ALLOWED: Final = {
    ("security/json_loading.py", "load_json"): (1, "the ceiling's own decode"),
    ("infrastructure/sqlite/store.py", "_revision_from_row"): (3, _STORE_ROWS),
    ("infrastructure/sqlite/store.py", "_edge_from_row"): (1, _STORE_ROWS),
    ("infrastructure/sqlite/store.py", "_specification_from_row"): (1, _STORE_ROWS),
}


def _decodes(node: ast.AST, aliases: frozenset[str]) -> bool:
    if isinstance(node, ast.ImportFrom) and node.module == "json":
        return bool({alias.name for alias in node.names} - _NOT_A_DECODER)
    if isinstance(node, ast.Import | ast.ImportFrom):
        modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
        return any(
            m and (m.startswith("json.") or m.split(".")[0] in _DECODER_PACKAGES) for m in modules
        )
    if isinstance(node, ast.Attribute):
        return node.attr in _DECODER_METHODS
    return isinstance(node, ast.Name) and node.id in aliases


def _decoder_reaches(node: ast.AST, aliases: frozenset[str], function: str) -> Iterator[str]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Attribute) and getattr(child.value, "id", None) in aliases:
            if child.attr not in _NOT_A_DECODER:
                yield function
            continue
        if _decodes(child, aliases):
            yield function
        named = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else None
        yield from _decoder_reaches(child, aliases, named or function)


def test_no_json_parse_in_src_bypasses_the_nesting_ceiling() -> None:
    """Every reach into a JSON decoder in ``src`` outside :data:`_ALLOWED`, keyed
    on: an import of ``json.*`` or :data:`_DECODER_PACKAGES`, or of a ``json``
    name outside :data:`_NOT_A_DECODER`; an attribute in :data:`_DECODER_METHODS`;
    and any use of a name ``import json`` bound, aliases included, but reading
    one of those names. Not seen, being outside that key: a module named by a
    string (``importlib``), and ``json`` re-bound by a from-import of another
    module's attribute (``from theurian.security.json_loading import json``).
    """
    root = pathlib.Path(theurian.__file__).parent
    found: dict[tuple[str, str], int] = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [n for n in ast.walk(tree) if isinstance(n, ast.Import)]
        aliases = frozenset(
            a.asname or "json" for n in imports for a in n.names if a.name.split(".")[0] == "json"
        )
        for function in _decoder_reaches(tree, aliases, "<module>"):
            key = (path.relative_to(root).as_posix(), function)
            found[key] = found.get(key, 0) + 1
    assert found == {key: count for key, (count, _) in _ALLOWED.items()}
