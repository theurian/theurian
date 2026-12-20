"""The stored-token bodies that are blank once stripped, shared by the daemon
and the setup probe so the two routes are held to one list (#1169).

The 40-character members are longer than ``MIN_TOKEN_LENGTH``, so only a
Unicode-aware ``.strip()`` before the length check refuses them; U+3000 is
whitespace to ``str.strip`` that an ASCII-only strip would keep.
"""

from __future__ import annotations

BLANK_TOKEN_BODIES = ["", "\n", "   ", " \n", " " * 40, "\u3000" * 40]
