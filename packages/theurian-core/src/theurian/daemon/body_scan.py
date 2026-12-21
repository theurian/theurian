"""Refuse an MCP request body from its raw bytes, before the SDK parses it.

The SDK parses the whole body (``pydantic_core.from_json``, or ``json.loads`` on
the 2026-07-28 path) before the request reaches this daemon's MCP middleware,
building every object it describes, while ``mcp/validation.py``'s
``_unbounded`` counts only ``params.arguments``, and only afterwards (#1256,
#1257).
"""

from __future__ import annotations

import re
from typing import Final

from theurian.mcp.validation import (
    MAX_ENVELOPE_STRING_BYTES,
    MAX_PARAMS_NESTING,
    MAX_PARAMS_NODES,
)

#: The tokens the scan acts on: a string, or one of ``{ } [ ] ,``. Possessive,
#: because the textbook ``"[^"\\]*(?:\\.[^"\\]*)*"`` keeps an ``sre`` backtrack
#: frame per escape. An unterminated string matches to the end of the body
#: instead of failing, because a failed attempt from each ``"`` of ``"\"\"\"…``
#: makes the scan quadratic. Each cost is measured, and bounded, in one test:
#: ``test_the_scan_allocates_under_a_mebibyte_over_an_escape_dense_leaf`` in
#: ``test_request_memory_model.py``, and
#: ``test_an_unterminated_string_is_scanned_in_well_under_a_second`` in
#: ``test_body_scan.py``.
_TOKEN: Final = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)|[{}\[\],]', re.DOTALL)
_QUOTE: Final = ord('"')
_COMMA: Final = ord(",")
_BRACE: Final = ord("{")

#: Tokens the envelope outside ``params.arguments`` may spend: the most measured
#: is 54, a 2026-07-28 ``tools/call`` from the SDK's own client with every
#: capability advertised and a trace context in ``_meta``; this is ~19x that.
_ENVELOPE_TOKENS: Final = 1024

#: Opens, commas and strings together never exceed ``2 * values - 1`` in a JSON
#: text, counting values as written -- each container or string is one value and
#: one token, and each comma separates two values -- so arguments within
#: ``MAX_PARAMS_NODES``, beside an envelope within ``_ENVELOPE_TOKENS``, stay
#: under this. Closes are not counted: each pops an open, and a close with
#: nothing open ends the scan.
MAX_BODY_TOKENS: Final = 2 * MAX_PARAMS_NODES + _ENVELOPE_TOKENS

#: ``params.arguments`` sits inside the root object and ``params``, so its level
#: ``MAX_PARAMS_NESTING`` is body depth ``MAX_PARAMS_NESTING + 2``. The
#: envelope's own depth measured 6.
MAX_BODY_DEPTH: Final = MAX_PARAMS_NESTING + 2

_REMEDY: Final = "Nothing was read and nothing was changed."

VALUES_REFUSAL: Final = (
    f"Request refused before parsing: the body holds more than {MAX_BODY_TOKENS} opening "
    f"braces and brackets, commas and strings. {_REMEDY} Send fewer values."
)
NESTING_REFUSAL: Final = (
    f"Request refused before parsing: the body nests more than {MAX_BODY_DEPTH} levels "
    f"deep. {_REMEDY} Send a shallower request."
)
STRING_REFUSAL: Final = (
    f"Request refused before parsing: a string longer than {MAX_ENVELOPE_STRING_BYTES} bytes "
    f"is outside params.arguments as spelled on the wire (an escaped spelling of either "
    f"name, or a body whose root is not an object, counts as outside). {_REMEDY} Shorten it."
)
#: A UTF-16 or UTF-32 JSON text holds a NUL byte and a UTF-8 one cannot, and
#: ``json.loads`` decodes both on the 2026-07-28 path (measured), so refusing a
#: NUL keeps the tokens this scans the ones the parser reads.
ENCODING_REFUSAL: Final = (
    f"Request refused before parsing: the body holds a NUL byte, so it is not UTF-8 "
    f"JSON. {_REMEDY} Send it as UTF-8."
)


def scan(body: bytes) -> str | None:
    """The refusal ``body`` earns before it is parsed, or ``None``.

    A token is inside ``params.arguments`` when the root object's open member is
    ``params`` and that object's open member is ``arguments``. Keys are compared
    as raw bytes, so an escaped spelling of either reads as outside: stricter,
    never looser.
    """
    if b"\x00" in body:
        return ENCODING_REFUSAL
    counted = 0
    # Per open container: whether it is an object, and its open member's key.
    is_object: list[bool] = []
    keys: list[bytes | None] = []
    expect_key = False
    for token in _TOKEN.finditer(body):
        start, end = token.span()
        byte = body[start]
        if byte in b"}]":
            if not keys:
                return None  # the parser stops here, so nothing after it is built
            is_object.pop()
            keys.pop()
            expect_key = False
            continue
        counted += 1
        if counted > MAX_BODY_TOKENS:
            return VALUES_REFUSAL
        if byte == _QUOTE:
            inside = (
                len(keys) >= (3 if expect_key else 2)
                and keys[0] == b"params"
                and keys[1] == b"arguments"
            )
            if not inside and end - start - 2 > MAX_ENVELOPE_STRING_BYTES:
                return STRING_REFUSAL
            if expect_key:
                short = end - start <= len(b'"arguments"')
                keys[-1] = body[start + 1 : end - 1] if short else None
                expect_key = False
        elif byte == _COMMA:
            expect_key = bool(is_object) and is_object[-1]
        else:
            is_object.append(byte == _BRACE)
            keys.append(None)
            if len(keys) > MAX_BODY_DEPTH:
                return NESTING_REFUSAL
            expect_key = byte == _BRACE
    return None
