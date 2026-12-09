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


def _proc(repo: Path | str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(TOOL), str(repo)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(cwd.parent)},
    )


def _run(repo: Path) -> list[str]:
    done = _proc(repo, repo)
    assert done.returncode == 0, done.stdout + done.stderr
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
    body = "it is not yet released and unreleased core and shipped Core\n"
    repo = _tree(
        tmp_path,
        {
            "tools/release_state.py": body,
            "tests/unit/tools/test_release_state.py": body,
            "notes.txt": body,
        },
    )
    out = _run(repo)
    for key in ("key1", "key2", "key3"):
        assert any(ln.startswith(f"{key}\tnotes.txt:") for ln in out), key
    assert not any("release_state.py" in ln for ln in out)


def test_non_root_prints_stderr_and_exits_2(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {"sub/x.txt": "x\n"})
    for target in (repo / "sub", tmp_path / "missing"):
        done = _proc(target, repo)
        assert done.returncode == 2
        assert done.stdout == ""
        assert "not a git work-tree root" in done.stderr


def test_help_and_no_argument_print_docstring_and_exit_0(tmp_path: Path) -> None:
    for argv in (["--help"], ["-h"], []):
        done = subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, str(TOOL), *argv], capture_output=True, text=True, check=False
        )
        assert done.returncode == 0
        assert "exits 1" in done.stdout
        assert not done.stdout.startswith("key")


def test_missing_pyproject_is_its_own_line_and_exits_1(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {}, tag="core-v9.9.8")
    _git(repo, "rm", "-q", "packages/theurian-core/pyproject.toml")
    done = _proc(repo, repo)
    assert done.returncode == 1
    lines = done.stdout.splitlines()
    assert any(ln.startswith("key2\t(could not run: pyproject.toml") for ln in lines)
    assert SKIP not in lines


def test_missing_core_changelog_is_a_visible_line_and_exits_1(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {}, tag="core-v9.9.8")
    _git(repo, "rm", "-q", CORE)
    done = _proc(repo, repo)
    assert done.returncode == 1
    assert f"key4\t(could not run: {CORE}: FileNotFoundError)" in done.stdout.splitlines()


def test_changelog_without_dated_section_is_not_a_failure(tmp_path: Path) -> None:
    repo = _tree(tmp_path, {CORE: "# Changelog\n\n## [Unreleased]\n"}, tag="core-v9.9.8")
    assert f"key4\t({CORE}: no section to read)" in _run(repo)


def test_newest_dev_heading_is_the_dated_section(tmp_path: Path) -> None:
    changelog = (
        "# Changelog\n\n## [Unreleased]\n\n"
        f"## [9.9.9.dev1] - 2026-01-02\n\n- {PLANTED}\n\n"
        "## [9.9.8] - 2025-12-01\n\n- plain\n"
    )
    repo = _tree(tmp_path, {CORE: changelog}, tag="core-v9.9.8")
    assert any(ln.startswith("key4\t") and PLANTED in ln for ln in _run(repo))
