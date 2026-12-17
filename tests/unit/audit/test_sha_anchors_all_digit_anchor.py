"""An all-digit token is skipped as a number only when it names no commit (#1158).

About one seven-character short sha in 27 is all digits, (10/16)**7, and until
#1158 ``sha_anchors`` skipped every such token before any check, so an
unqualified anchor to a commit off ``main`` passed the audit whenever its short
sha carried no ``a``--``f``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import sha_anchors

pytestmark = pytest.mark.unit

#: A decimal quantity of the kind ``_DECIMAL_ONLY`` exists to skip.
_NOT_A_COMMIT = "4294967295"


def _git(repo: Path, *args: str, stdin: str = "") -> str:
    return subprocess.run(  # noqa: S603 - fixed argv in a throwaway repository
        ["git", "-C", str(repo), *args],  # noqa: S607 - git resolved via PATH
        input=stdin,
        text=True,
        check=True,
        capture_output=True,
        env={
            **sha_anchors._git_environment(),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(repo.parent),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_AUTHOR_DATE": "@0 +0000",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_COMMITTER_DATE": "@0 +0000",
        },
    ).stdout.strip()


def _all_digit_short_sha(repo: Path) -> str:
    """Write a parentless commit, off every branch, whose short sha is all digits."""
    tree = _git(repo, "hash-object", "-t", "tree", "-w", "--stdin")
    for attempt in range(1000):
        body = f"tree {tree}\nauthor t <t@e> 0 +0000\ncommitter t <t@e> 0 +0000\n\n{attempt}\n"
        if _git(repo, "hash-object", "-t", "commit", "--stdin", stdin=body)[:7].isdigit():
            return _git(repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body)[:7]
    raise AssertionError("no all-digit short sha in 1000 candidate commits")


def test_an_all_digit_anchor_to_a_commit_is_reported_and_a_bare_number_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    token = _all_digit_short_sha(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text(f"Measured at `{token}`.\n{_NOT_A_COMMIT} rows.\n")
    _git(repo, "add", "docs/note.md")
    _git(repo, "commit", "-q", "-m", "note")
    monkeypatch.setattr(sha_anchors, "repo_root", lambda: repo)
    # The real ledger's rows are all stale here, which alone exits 1.
    monkeypatch.setattr(sha_anchors, "CLASSIFIED", ())

    status = sha_anchors.main([])

    out = capsys.readouterr().out
    assert status == 1
    assert f"docs/note.md:1  {token}  [UNCLASSIFIED]" in out
    assert "docs/note.md:2" not in out
