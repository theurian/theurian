"""The errno-graded existence probe, driven against the real filesystem (#1042, AC-P).

CPython 3.14's pathlib predicates answer ``False`` for every ``OSError``, and the
callers converted to this probe have an ``except OSError`` arm that is their
refusal: an unreadable registry read as empty (``project list`` at ``count:
0``), a skipped FR-K5 check. Only ``ENOENT`` and ``ENOTDIR`` may mean "not
there"; every other errno must reach the caller with its errno and filename.
"""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from theurian.security.existence import exists, is_dir, is_file, is_symlink

pytestmark = pytest.mark.unit

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0

_ALL: list[Callable[[Path], bool]] = [exists, is_file, is_dir, is_symlink]
_FOLLOWING: list[Callable[[Path], bool]] = [exists, is_file, is_dir]

every_predicate = pytest.mark.parametrize("predicate", _ALL, ids=[p.__name__ for p in _ALL])
following_predicates = pytest.mark.parametrize(
    "predicate", _FOLLOWING, ids=[p.__name__ for p in _FOLLOWING]
)


@pytest.fixture
def under_an_unreadable_directory(tmp_path: Path) -> Iterator[Path]:
    parent = tmp_path / "locked"
    parent.mkdir()
    (parent / "child").write_text("x", encoding="utf-8")
    parent.chmod(0o000)
    try:
        yield parent / "child"
    finally:
        parent.chmod(0o700)


@pytest.fixture
def loop(tmp_path: Path) -> Path:
    link = tmp_path / "loop"
    link.symlink_to("loop")
    return link


@pytest.fixture
def dangling(tmp_path: Path) -> Path:
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "absent")
    return link


@pytest.mark.skipif(_CANNOT_BE_REFUSED_BY_A_MODE, reason="POSIX permission bits, and not as root")
@every_predicate
def test_a_path_under_an_unreadable_directory_raises_eacces_naming_the_path(
    predicate: Callable[[Path], bool], under_an_unreadable_directory: Path
) -> None:
    with pytest.raises(PermissionError) as raised:
        predicate(under_an_unreadable_directory)

    assert raised.value.errno == errno.EACCES
    assert raised.value.filename == str(under_an_unreadable_directory)


@every_predicate
def test_a_component_past_name_max_raises_enametoolong(
    predicate: Callable[[Path], bool], tmp_path: Path
) -> None:
    too_long = tmp_path / ("a" * 300)

    with pytest.raises(OSError) as raised:
        predicate(too_long)

    assert raised.value.errno == errno.ENAMETOOLONG
    assert raised.value.filename == str(too_long)


@following_predicates
def test_a_symbolic_link_loop_raises_eloop_rather_than_answering_absent(
    predicate: Callable[[Path], bool], loop: Path
) -> None:
    """Deliberately unlike CPython 3.13, which answered ``False`` (WatchDog, 2026-12-08)."""
    with pytest.raises(OSError) as raised:
        predicate(loop)

    assert raised.value.errno == errno.ELOOP


def test_a_symbolic_link_loop_is_still_a_symbolic_link(loop: Path) -> None:
    assert is_symlink(loop) is True
    assert exists(loop, follow_symlinks=False) is True


@following_predicates
def test_a_dangling_link_is_not_there_when_followed(
    predicate: Callable[[Path], bool], dangling: Path
) -> None:
    assert predicate(dangling) is False


def test_a_dangling_link_is_there_when_not_followed(dangling: Path) -> None:
    assert is_symlink(dangling) is True
    assert exists(dangling, follow_symlinks=False) is True


@every_predicate
def test_a_missing_path_answers_false(predicate: Callable[[Path], bool], tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    with pytest.raises(FileNotFoundError):
        missing.stat()

    assert predicate(missing) is False


@every_predicate
def test_a_path_through_a_regular_file_answers_false(
    predicate: Callable[[Path], bool], tmp_path: Path
) -> None:
    (tmp_path / "file").write_text("x", encoding="utf-8")
    through_a_file = tmp_path / "file" / "child"
    with pytest.raises(NotADirectoryError):
        through_a_file.stat()

    assert predicate(through_a_file) is False


@every_predicate
def test_an_embedded_nul_answers_false_as_pathlib_does(
    predicate: Callable[[Path], bool], tmp_path: Path
) -> None:
    assert predicate(tmp_path / "a\0b") is False


def test_a_regular_file_is_a_file_and_nothing_else(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_text("x", encoding="utf-8")

    assert [predicate(file) for predicate in _ALL] == [True, True, False, False]


def test_a_directory_is_a_directory_and_nothing_else(tmp_path: Path) -> None:
    assert [predicate(tmp_path) for predicate in _ALL] == [True, False, True, False]


def test_a_link_to_a_file_is_followed_to_the_file(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "file")

    assert [predicate(link) for predicate in _ALL] == [True, True, False, True]
