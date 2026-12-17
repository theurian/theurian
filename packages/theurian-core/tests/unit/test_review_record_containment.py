"""A containment refusal of one review record names the record (#1176, ADR-0030 clause 9).

``EvidenceReader._read_one`` re-raised ``read_source_file``'s ``PathEscapeError``
whole, and every member of that family names no path. One case per member,
each asserting the member really fired, so the shared arm is driven by all five
rather than held by one.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

from theurian.domain.errors import (
    PathDepthExceededError,
    PathEscapeError,
    SymlinkBudgetExceededError,
    UnanchoredLinkTargetError,
    UnreadableLinkError,
)
from theurian.infrastructure.review_evidence import EvidenceReader, ReviewEvidenceError
from theurian.infrastructure.review_evidence.cures import (
    UNREADABLE_CURE,
    escaping_link_cure,
    looping_link_cure,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows"),
]

_KIND: Final = "sha256-abc/pull-request"


def _escaping(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    (root / _KIND / "a-out.json").symlink_to("../../../outside.json")
    return f"{_KIND}/a-out.json"


def _looping(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    (root / _KIND / "loop.json").symlink_to("loop.json")
    return f"{_KIND}/loop.json"


def _unanchored(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """An absolute target spelled through an alias of the root: it lands inside."""
    alias = root.parent / "alias"
    alias.symlink_to(root, target_is_directory=True)
    (root / _KIND / "target.txt").write_text("{}", encoding="utf-8")
    (root / _KIND / "a-alias.json").symlink_to(alias / _KIND / "target.txt")
    return f"{_KIND}/a-alias.json"


def _unreadable(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    (root / _KIND / "target.txt").write_text("{}", encoding="utf-8")
    (root / _KIND / "a-link.json").symlink_to("target.txt")

    def refused(self: Path) -> Path:
        raise PermissionError(str(self))

    monkeypatch.setattr(Path, "readlink", refused)
    return f"{_KIND}/a-link.json"


def _too_deep(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """No listed record is this deep: only ``record_at`` with such a key reaches it."""
    return "/".join(["d"] * 33) + ".json"


_MEMBERS: Final[dict[str, tuple[Callable[[Path, pytest.MonkeyPatch], str], type, object]]] = {
    "escape": (_escaping, PathEscapeError, escaping_link_cure),
    "symlink-budget": (_looping, SymlinkBudgetExceededError, looping_link_cure),
    "unanchored-target": (_unanchored, UnanchoredLinkTargetError, escaping_link_cure),
    "unreadable-link": (_unreadable, UnreadableLinkError, escaping_link_cure),
    "depth": (_too_deep, PathDepthExceededError, UNREADABLE_CURE),
}


@pytest.mark.parametrize("member", sorted(_MEMBERS))
def test_each_containment_refusal_of_a_record_names_it_under_its_cure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    plant, raised, cure = _MEMBERS[member]
    root = tmp_path / "review"
    (root / _KIND).mkdir(parents=True)
    relative = plant(root, monkeypatch)

    with pytest.raises(ReviewEvidenceError) as refused:
        EvidenceReader(root).record_at(relative)

    assert type(refused.value.__cause__) is raised, repr(refused.value.__cause__)
    assert repr(f".theurian/review/{relative}") in str(refused.value), str(refused.value)
    expected = cure(relative) if callable(cure) else cure
    assert refused.value.remedy == expected
    assert str(tmp_path) not in str(refused.value) + refused.value.remedy


def test_every_member_of_the_family_has_a_case() -> None:
    """A sixth ``PathEscapeError`` class reddens here until it has a case above."""
    family: set[type] = set()
    pending: list[type] = [PathEscapeError]
    while pending:
        member = pending.pop()
        family.add(member)
        pending.extend(member.__subclasses__())

    assert family == {raised for _, raised, _ in _MEMBERS.values()}
