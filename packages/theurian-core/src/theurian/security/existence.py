"""Existence predicates that answer "not there" only when the OS said so (#1042).

CPython 3.14's ``Path.exists``/``is_file``/``is_dir``/``is_symlink`` delegate to
``os.path`` and answer ``False`` for every ``OSError``; 3.13 re-raised all but
``ENOENT``, ``ENOTDIR``, ``EBADF`` and ``ELOOP``. A caller whose ``except
OSError`` arm was written for that raise turned an unreadable or over-long path
into "absent" on 3.14 -- a ``project list`` of zero, a skipped FR-K5 check.

Here only ``ENOENT`` and ``ENOTDIR`` mean absent, and every other ``OSError``
propagates with its errno and filename. **``ELOOP`` raises, deliberately unlike
3.13** (WatchDog ruling, 2026-12-08): a symbolic-link loop is not an absence, the
stance :class:`~theurian.domain.errors.MigrationsDirectoryUnreadableError` case 4
records for the migrations directory. An embedded NUL answers ``False``, as
``pathlib`` does on 3.13 and 3.14.

Standard library only: ``application`` imports this module, and an import back
into it would be a cycle.
"""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import os
    from pathlib import Path


def _stat(path: Path, *, follow_symlinks: bool) -> os.stat_result | None:
    try:
        return path.stat(follow_symlinks=follow_symlinks)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None


def exists(path: Path, *, follow_symlinks: bool = True) -> bool:
    return _stat(path, follow_symlinks=follow_symlinks) is not None


def is_file(path: Path) -> bool:
    result = _stat(path, follow_symlinks=True)
    return result is not None and stat.S_ISREG(result.st_mode)


def is_dir(path: Path) -> bool:
    result = _stat(path, follow_symlinks=True)
    return result is not None and stat.S_ISDIR(result.st_mode)


def is_symlink(path: Path) -> bool:
    result = _stat(path, follow_symlinks=False)
    return result is not None and stat.S_ISLNK(result.st_mode)
