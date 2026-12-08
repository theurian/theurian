"""``tools/release_state.py`` against a throwaway git tree (#1118)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TOOL = Path(__file__).resolve().parents[3] / "tools" / "release_state.py"
PLANTED = "no released Core collected edges"
CORE = "packages/theurian-core/CHANGELOG.md"
PLUGIN = "plugins/claude-code/CHANGELOG.md"
SKIP = "key2\t(no core-v* tag: version-literal sub-keys skipped)"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv in a throwaway repository
        [  # noqa: S607 - git resolved via PATH
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(repo.parent)},
    )


def _tree(tmp_path: Path, files: dict[str, str], *, tag: str | None = None) -> Path:
    repo = tmp_path / "repo"
    base = {
        "packages/theurian-core/pyproject.toml": '[project]\nversion = "9.9.9"\n',
        CORE: "# Changelog\n\n## [Unreleased]\n\n## [9.9.8] - 2025-12-01\n\n- plain\n",
        PLUGIN: "# Changelog\n\n## [Unreleased]\n\n- plain\n",
    }
    for rel, text in {**base, **files}.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "x")
    if tag:
        _git(repo, "tag", tag)
    return repo


def _run(repo: Path) -> list[str]:
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(TOOL), str(repo)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(repo.parent)},
    )
    return done.stdout.splitlines()


def _released_changelog(body: str, heading: str = "## [9.9.9] - 2026-01-01") -> str:
    return f"# Changelog\n\n## [Unreleased]\n\n{heading}\n\n{body}\n"


def test_planted_line_reported_under_key3_and_key4(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {CORE: _released_changelog(f"- {PLANTED}")}, tag="core-v9.9.8")
    out = _run(repo)
    assert any(ln.startswith("key3\t") and PLANTED in ln for ln in out)
    assert any(ln.startswith("key4\t") and PLANTED in ln for ln in out)


def test_wrapped_phrase_reported_under_key2(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {"notes.txt": "x\nit is not yet\n   released here\n"})
    assert any(
        ln.startswith("key2\tnotes.txt:2: ") and "not yet released" in ln for ln in _run(repo)
    )


def test_derived_literal_reported_with_tag(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {"notes.txt": "released 9.9.8 only\n"}, tag="core-v9.9.8")
    out = _run(repo)
    assert any(ln.startswith("key2\tnotes.txt:1: ") for ln in out)
    assert SKIP not in out


def test_no_tag_prints_exactly_one_skip_line(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {"notes.txt": "released 9.9.8 only\n"})
    out = _run(repo)
    assert out.count(SKIP) == 1
    assert not any(ln.startswith("key2\tnotes.txt") for ln in out)


def test_planted_line_under_unreleased_not_reported_under_key4(tmp_path: Path) -> None:
    changelog = (
        f"# Changelog\n\n## [Unreleased]\n\n- {PLANTED}\n\n## [9.9.8] - 2025-12-01\n\n- plain\n"
    )
    repo = _tree(tmp_path, {CORE: changelog}, tag="core-v9.9.8")
    assert not any(ln.startswith("key4\t") and PLANTED in ln for ln in _run(repo))


def test_own_files_skipped_by_path_other_paths_reported(tmp_path: Path) -> None:
    body = "it is not yet released and unreleased core\n"
    repo = _tree(
        tmp_path,
        {
            "tools/release_state.py": body,
            "tests/unit/tools/test_release_state.py": body,
            "notes.txt": body,
        },
    )
    out = _run(repo)
    assert any(ln.startswith(("key1\tnotes.txt:", "key2\tnotes.txt:")) for ln in out)
    assert not any("release_state.py" in ln for ln in out)
