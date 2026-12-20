"""The stored-token bodies that are blank once stripped, shared by the daemon
and the setup probe so the two routes are held to one list (#1169).

Both 40-character members exceed ``MIN_TOKEN_LENGTH``, so each catches a strip
mutant by length alone: 40 spaces catch a dropped ``.strip()``, and 40 x U+3000
catch an ASCII-only strip, which keeps U+3000.
"""

from __future__ import annotations

BLANK_TOKEN_BODIES = ["", "\n", "   ", " \n", " " * 40, "\u3000" * 40]
