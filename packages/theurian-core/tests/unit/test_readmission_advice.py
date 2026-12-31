"""The readmission advice does not offer ``restoreItem`` for a ``rejected`` item (ADR-0041).

The apply refuses that move, so an operator who follows such advice gets a
refused migration that no later one cures.

**Reach.** Three published texts, split into clauses at ``.``, ``:`` and ``;``:

- a ``rejected`` item is said not to be readmitted when one clause holds
  ``rejected`` with ``never``, ``no``, ``not``, ``nothing``, ``cannot`` or
  ``stays`` before it, or ``never``, ``not``, ``cannot`` or ``stays`` after it;
- the unqualified offer is ``readmit``/``bring`` followed at once by ``a`` or
  ``the`` ``item`` or ``retired item``. Another wording of the same offer is
  outside it.
"""

from __future__ import annotations

import re
from typing import Final

import pytest

from theurian.application.item_labels import ACCEPT_READMISSION_REMEDY, READMIT_REMEDY
from theurian.cli.propose_commands import propose_app

pytestmark = pytest.mark.unit

_ADVICE: Final = [
    pytest.param(READMIT_REMEDY, id="draft-refusal-remedy"),
    pytest.param(ACCEPT_READMISSION_REMEDY, id="accept-refusal-remedy"),
    pytest.param(str(propose_app.info.help), id="propose-help"),
]

_REJECTED_IS_REFUSED: Final = re.compile(
    r"\b(never|no|not|nothing|cannot|stays)\b[^.:;]*\brejected\b"
    r"|\brejected\b[^.:;]*\b(never|not|cannot|stays)\b"
)
_UNQUALIFIED_OFFER: Final = re.compile(
    r"\b(readmit|bring)\w* (a|the) (retired )?item\b", re.IGNORECASE
)


def _flat(text: str) -> str:
    return " ".join(text.replace("`", "").split())


@pytest.mark.parametrize("advice", _ADVICE)
def test_the_advice_names_what_restore_item_readmits_and_refuses_a_rejected_item(
    advice: str,
) -> None:
    text = _flat(advice)

    assert [word for word in ("restoreItem", "deprecated", "superseded") if word not in text] == []
    assert _REJECTED_IS_REFUSED.search(text), text


@pytest.mark.parametrize("advice", _ADVICE)
def test_the_advice_does_not_offer_to_readmit_a_retired_item_in_general(advice: str) -> None:
    """``rejected`` is one kind of retired item, and no operation readmits it."""
    assert _UNQUALIFIED_OFFER.search(_flat(advice)) is None, advice
