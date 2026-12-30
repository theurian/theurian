"""ADR-0041's rule, held from both sides (Compliance item 10; #272).

A *prose* pin goes RED when the record drifts; a *fact* pin goes RED when the
constant, ``KnowledgeStatus`` or the MCP and daemon source moves.

**Reach.** Each key, beside the claim it holds:

- *Prose* is two sentences of *Context* and decision 1's rule sentence, matched on
  the collapsed text of their section, and decision 1's table, parsed.
- *No MCP or daemon path replays a set* is decision 3's key,
  :data:`_REPLAY_KEY`, over the lines of the ``.py`` files under ``mcp/`` and
  ``daemon/``. A replay reached through another module's function, an alias or
  reflection is outside it.

Decision 1's list of test node ids is not held.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import pytest
from adr_0037_support import collapsed
from adr_0039_support import ADR_DIR, SRC, _section, _table

from theurian.domain.enums import TERMINAL_STATUSES, KnowledgeStatus

pytestmark = pytest.mark.unit

ADR: Final = ADR_DIR / "0041-the-status-transition-graph-enforced-at-apply.md"
_DECISION_1: Final = "### 1. The graph: no move out of `rejected`"

# --- Prose -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("heading", "sentence"),
    [
        ("### What the engine does", "`KnowledgeStatus` has six members"),
        ("### What the engine does", "The engine is the only writer of an item's status."),
        (
            _DECISION_1,
            "An item's status never moves out of `rejected`. Every other move is legal, "
            "every self-transition included.",
        ),
    ],
    ids=["six-members", "only-writer", "the-rule"],
)
def test_the_adr_still_states(heading: str, sentence: str) -> None:
    assert collapsed(sentence) in collapsed("\n".join(_section(heading, ADR)))


# --- Facts -------------------------------------------------------------------


def test_rejected_is_the_one_terminal_status() -> None:
    assert frozenset({KnowledgeStatus.REJECTED}) == TERMINAL_STATUSES


def test_decision_1s_table_has_one_row_per_status_and_only_the_terminal_one_is_closed() -> None:
    """A new status with no row would be legal to leave without anyone having decided it."""
    header, *rows = _table(_section(_DECISION_1, ADR))

    assert header == ("From", "May move to")
    assert sorted(rows) == sorted(
        (f"`{status}`", f"`{status}` only" if status in TERMINAL_STATUSES else "any status")
        for status in KnowledgeStatus
    )


_REPLAY_KEY: Final = re.compile(r"\b(apply_migration_set|rehearse_migration_set|MigrationEngine)\b")


def _replay_sites(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{number}"
        for path in sorted(root.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _REPLAY_KEY.search(line)
    ]


@pytest.mark.parametrize("package", ["mcp", "daemon"])
def test_no_mcp_or_daemon_module_names_the_replay_pipeline(package: str) -> None:
    """A replay reachable over MCP would make the refusal, which names the item and
    its status, an oracle for a withheld item (decision 3)."""
    assert list((SRC / package).rglob("*.py")), f"the key scans nothing under {package}/"

    assert _replay_sites(SRC / package) == []


def test_the_replay_key_finds_a_planted_call(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = MigrationEngine(...)\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("x = MigrationEngineError\n", encoding="utf-8")

    assert _replay_sites(tmp_path) == ["a.py:1"]
