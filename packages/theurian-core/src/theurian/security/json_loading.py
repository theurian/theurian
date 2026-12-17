"""JSON parsing behind a fixed nesting ceiling (SEC-8, T-6, #1042).

``json.loads`` recurses once per level of nesting, and the depth at which it
gives up belongs to the interpreter and its stack rather than to Core: measured
2026-12-16 at a Core entry point, ``JsonParser`` refused a 20,000-level
document on CPython 3.13 and accepted it on 3.14. :func:`load_json` counts the
nesting first and refuses past :data:`MAX_JSON_NESTING`, so the answer is
Core's on every interpreter. The parses in ``src`` that do not come through
here are allowlisted, each with its reason and under the key it states, by
``test_json_loading.py::test_no_json_parse_in_src_bypasses_the_nesting_ceiling``.
"""

from __future__ import annotations

import json
import re
from typing import Any, Final

#: How deeply a JSON document may nest; one level deeper is refused before the
#: decoder sees it. The decoder's own limit, measured 2026-12-16 on macOS arm64
#: as the smallest nesting ``json.loads`` refused: 9,999 on CPython 3.13.18;
#: 57,838 on 3.14.10's main thread and 465,619 under ``ulimit -s 65520``. In a
#: 128 KiB thread, 3.13 parsed 750 levels and died of SIGBUS at 1,000 rather
#: than raising.
MAX_JSON_NESTING: Final = 256

#: A JSON string, escapes included, or one structural bracket. An unterminated
#: string runs to the end of the text instead of failing to match. Without the
#: ``\\?\Z`` arm the scan restarts at every later quote, and
#: ``load_json('\\"' * 32_000)`` took 12.6 s against 1.1 ms with it (3.13.18,
#: 2026-12-17).
_TOKEN: Final = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?\Z)|[\[\]{}]', re.DOTALL)
_DEPTH_CHANGE: Final = {"[": 1, "{": 1, "]": -1, "}": -1}


class JsonNestingError(json.JSONDecodeError):
    """A document nested past :data:`MAX_JSON_NESTING`.

    A ``JSONDecodeError`` so that every arm grading a malformed document grades
    this one as well; ``pos`` is the bracket that went one level too deep.
    """


def load_json(document: str | bytes) -> Any:
    """``json.loads(document)``, refused before the decoder recurses too deep.

    Bytes are scanned as the text ``json.loads`` would decode them to.

    Raises:
        JsonNestingError: If the document nests past :data:`MAX_JSON_NESTING`.
        json.JSONDecodeError: Where ``json.loads`` raises it.
        UnicodeDecodeError: Where ``json.loads`` raises it.
    """
    text = (
        document
        if isinstance(document, str)
        else document.decode(json.detect_encoding(document), "surrogatepass")
    )
    depth = 0
    for token in _TOKEN.finditer(text):
        depth += _DEPTH_CHANGE.get(token[0], 0)
        if depth > MAX_JSON_NESTING:
            msg = f"more than {MAX_JSON_NESTING} levels of nesting"
            raise JsonNestingError(msg, text, token.start())
    return json.loads(document)
