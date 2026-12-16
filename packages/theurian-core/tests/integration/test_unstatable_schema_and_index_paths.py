"""The schema location and the index build over a path the OS will not answer for (#1042).

CPython 3.14's ``Path.exists()`` answers ``False`` for every ``OSError``, so both
sites read an unreadable or over-long path as absent; both now ask
:mod:`theurian.security.existence`, which raises every errno but
``ENOENT``/``ENOTDIR``. A self-loop link answered ``False`` on 3.13 too, so its
cases are behaviour changes on both interpreters.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from theurian.application.index_builder import IndexBuilder, IndexRequest
from theurian.cli import context
from theurian.cli.main import app
from theurian.domain.enums import Sensitivity
from theurian.infrastructure.sqlite.index_store import SqliteIndexStore
from theurian.infrastructure.sqlite.store import SqliteCanonicalStore
from theurian.security.project_config import SecretScanPolicy

pytestmark = pytest.mark.integration

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0

_REFUSALS = {"eacces": errno.EACCES, "enametoolong": errno.ENAMETOOLONG, "self-loop": errno.ELOOP}

SHAPES = pytest.mark.parametrize(
    "shape",
    [
        pytest.param(
            "eacces",
            marks=pytest.mark.skipif(
                _CANNOT_BE_REFUSED_BY_A_MODE, reason="POSIX permission bits, and not as root"
            ),
        ),
        "enametoolong",
        pytest.param(
            "self-loop",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="symlinks need privileges on Windows"
            ),
        ),
    ],
)


@contextmanager
def _unanswerable(shape: str, under: Path, relative: str) -> Iterator[Path]:
    """A path ending in ``relative`` under ``under``, whose ``stat`` fails with ``shape``'s errno.

    ``eacces`` locks the path's parent at ``0o000``, ``enametoolong`` puts a
    300-byte component above ``relative``, and ``self-loop`` makes the path a
    link to itself. The errno is asserted before the path is handed over, so a
    plant that stopped carrying its shape fails here rather than passing for
    another reason.
    """
    under.mkdir(parents=True, exist_ok=True)
    path = under / ("x" * 300 if shape == "enametoolong" else "") / relative
    if shape != "enametoolong":
        path.parent.mkdir(parents=True)
    if shape == "self-loop":
        path.symlink_to(path.name)
    if shape == "eacces":
        path.parent.chmod(0)
    try:
        with pytest.raises(OSError) as refused:
            path.stat()
        assert refused.value.errno == _REFUSALS[shape], "the plant carries its shape"
        yield path
    finally:
        if shape == "eacces":
            path.parent.chmod(0o755)


@SHAPES
def test_a_schema_location_the_os_will_not_answer_for_is_unreadable_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """``migrate validate`` said "Cannot locate the published JSON Schemas", a
    reinstall cure, of a candidate it could not stat: on 3.14 for ``EACCES`` and
    ``ENAMETOOLONG``, and on both interpreters for a self-loop link.

    The packaged candidate is relocated into ``tmp_path`` through the module's
    ``__file__``, which is what ``schema_root`` derives both candidates from,
    so nothing in the installed tree is touched.
    """
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True, capture_output=True)  # noqa: S607
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "datadir"))
    monkeypatch.chdir(root)
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--json"], catch_exceptions=False).exit_code == 0
    relative = "packages/theurian-core/src/theurian/schemas/migrations/migration.schema.json"

    with _unanswerable(shape, tmp_path.resolve() / "install", relative) as candidate:
        monkeypatch.setattr(context, "__file__", str(candidate.parents[2] / "cli" / "context.py"))
        result = runner.invoke(app, ["migrate", "validate", "--json"], catch_exceptions=False)

    assert result.exit_code == 1, result.stdout
    error = json.loads(result.stderr)["error"]
    assert error == f"{str(candidate)!r} could not be read: {os.strerror(_REFUSALS[shape])}"


@SHAPES
def test_a_build_whose_path_the_os_will_not_answer_for_touches_nothing_there(
    tmp_path: Path, shape: str
) -> None:
    """``preexisting`` licenses the failed build's ``unlink``: a ``False`` for a
    path the OS would not answer for sent the build into ``create`` on 3.14, and
    for a self-loop link on both interpreters the cleanup then deleted a link
    this build never created.
    """
    opened: list[Path] = []

    def index_factory(path: Path) -> SqliteIndexStore:
        opened.append(path)
        return SqliteIndexStore(path)

    builder = IndexBuilder(store_factory=SqliteCanonicalStore, index_factory=index_factory)

    with (
        _unanswerable(shape, tmp_path, "state/index.sqlite") as index_path,
        pytest.raises(OSError) as raised,
    ):
        builder.build(
            IndexRequest(
                database=tmp_path / "canonical.sqlite",
                index_path=index_path,
                project_id="demo",
                state_hash="test-state",
                index_build_id="01K1DXBBBB01234567890ABCDE",
                visible_sensitivities=frozenset(Sensitivity),
                secret_scan=SecretScanPolicy.BLOCK,
            )
        )

    assert raised.value.errno == _REFUSALS[shape]
    assert opened == [], "the probe refused before any index was created"
    if shape == "self-loop":
        assert index_path.is_symlink(), "and the link this build did not create is still there"
