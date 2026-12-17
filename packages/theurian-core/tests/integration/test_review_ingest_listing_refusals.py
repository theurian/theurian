"""``review ingest`` over a review directory it cannot list or read (#1042 1d-3, #1176).

CHANGELOG: ``review ingest`` reads the same ``.theurian/review`` listing before it
fetches anything, and exits 1 with the message and cure ``review build`` gives for
the same input. At 0.6.0 it went on to the fetch.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

import pytest
from typer.testing import CliRunner

from theurian.application.project_service import ProjectPaths
from theurian.cli import review_commands
from theurian.cli.main import app
from theurian.domain.identifiers import ProjectId
from theurian.domain.knowledge import SourceAnchor
from theurian.domain.review import ReviewEvent, ReviewParticipant
from theurian.infrastructure.review_evidence import (
    EvidenceRecord,
    IngestionRun,
    ReviewEvidenceStore,
)

pytestmark = pytest.mark.integration

runner = CliRunner()

REPOSITORY: Final = "acme/order-service"


class _NeverCalledProvider:
    """Fails the test on any use of the provider other than constructing it."""

    def __getattr__(self, name: str) -> Any:
        pytest.fail(f"the provider was used before the listing refused: {name}")


def _record(number: int) -> EvidenceRecord:
    url = f"https://github.com/{REPOSITORY}/pull/{number}"
    event = ReviewEvent(
        project_id=ProjectId("demo"),
        provider="github",
        repository=REPOSITORY,
        number=number,
        title=f"PR {number}",
        body="body",
        author=ReviewParticipant(provider="github", external_id="U", display_name="R"),
        created_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
        url=url,
        head_commit="b" * 40,
        base_commit="c" * 40,
        head_ref_name="x",
        labels=(),
    )
    return EvidenceRecord(
        provider="github",
        repository=REPOSITORY,
        anchor=SourceAnchor(provider="github", source_uri=url, repository=REPOSITORY),
        payload=event,
    )


def _loop_at_the_root(review: Path) -> str:
    review.rename(review.with_name("aside-review"))
    review.symlink_to("review")
    return repr(".theurian/review")


def _loop_on_level(level: int) -> Callable[[Path], str]:
    def plant(review: Path) -> str:
        parts = PurePosixPath(_record(1).relative_path).parts[: level - 1]
        loop = PurePosixPath(*parts, "loop.json" if level == 3 else "loop")
        (review / loop).symlink_to(loop.name)
        return repr(f".theurian/review/{loop}")

    return plant


def _escaping_record(review: Path) -> str:
    leaf = PurePosixPath(_record(1).relative_path).parent / "a-out.json"
    outside = review.parents[2] / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (review / leaf).symlink_to(outside)
    return repr(f".theurian/review/{leaf}")


def _root_is_a_file(review: Path) -> str:
    review.rename(review.with_name("aside-review"))
    review.write_text("not a directory", encoding="utf-8")
    return "`.theurian/review`"


@pytest.mark.parametrize(
    "plant",
    [
        _loop_at_the_root,
        _loop_on_level(1),
        _loop_on_level(2),
        _loop_on_level(3),
        _escaping_record,
        _root_is_a_file,
    ],
    ids=[
        "looping-review-root",
        "looping-link-on-level-1",
        "looping-link-on-level-2",
        "looping-record-on-level-3",
        "escaping-record-on-level-3",
        "review-root-is-a-file",
    ],
)
def test_ingest_refuses_an_unlistable_review_directory_as_build_does_without_fetching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plant: Callable[[Path], str],
) -> None:
    """The CHANGELOG's claim: same exit, message and cure as ``build``; no fetch.

    RED against 39425e32's source on 3.13 and 3.14: the provider's
    ``list_pull_requests`` was reached for the first two inputs. At 28caca29
    ``looping-record-on-level-3`` refused naming no path, with the chain cure, and
    at 071f4ef1 ``escaping-record-on-level-3`` refused naming no path.
    """
    root = tmp_path / "demo"
    root.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],  # noqa: S607
        cwd=root,
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    )
    (root / ".theurian").mkdir()
    (root / ".theurian" / "config.yaml").write_text(
        "apiVersion: theurian.dev/v1\nproviders:\n  review:\n    repositories:\n"
        f"      - {REPOSITORY}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "datadir"))
    monkeypatch.chdir(root)
    review = ProjectPaths.of(root).review
    ReviewEvidenceStore(review).write(
        [_record(n) for n in (1, 2, 3)],
        run=IngestionRun("01K1AAAAAA01234567890ABCDE", datetime(2026, 9, 11, 9, 0, tzinfo=UTC)),
    )
    before = sorted((str(p.relative_to(review)), p.stat().st_size) for p in review.rglob("*.json"))
    monkeypatch.setattr(
        review_commands, "GitHubReviewProvider", lambda **_kwargs: _NeverCalledProvider()
    )
    named = plant(review)

    built = runner.invoke(app, ["review", "build", "--json"], catch_exceptions=False)
    ingested = runner.invoke(
        app, ["review", "ingest", REPOSITORY, "--json"], catch_exceptions=False
    )

    assert built.exit_code == 1
    assert ingested.exit_code == 1
    assert ingested.stdout.strip() == ""
    expected = json.loads(built.stderr)
    assert set(expected) == {"error", "remedy"}
    assert json.loads(ingested.stderr) == expected
    assert named in expected["error"], expected["error"]
    assert "Shorten the chain" not in expected["remedy"]
    # Unplanted view of the evidence: the plant is a link, or the directory moved
    # aside, so read the files where they live.
    real = review if review.is_dir() else review.with_name("aside-review")
    assert (
        sorted(
            (str(p.relative_to(real)), p.stat().st_size)
            for p in real.rglob("*.json")
            if not p.is_symlink()
        )
        == before
    )


@pytest.mark.parametrize(
    ("command", "phrases"),
    [
        (
            "ingest",
            (
                "cannot be read or written or sits behind a link this command will not follow",
                "something other than a directory stands at `.theurian/review`",
                "4 when `.theurian/`, its `migrations/`, `review/`, `state/` or `runtime/` "
                "directory, the write lock in `runtime/`, or `.theurian/config.yaml` could "
                "not be proved",
            ),
        ),
        (
            "build",
            (
                "a record this build cannot store, or that sits behind a link it will not "
                "follow (the message names the file)",
                "something other than a directory standing at .theurian/review",
                "a search store file there that resolves outside .theurian/state/",
                "4 when .theurian/, its migrations/, review/, state/ or runtime/ directory, "
                "or the write lock in runtime/, could not be proved",
            ),
        ),
    ],
    ids=["ingest", "build"],
)
def test_the_help_names_the_exit_one_refusals_and_only_the_paths_that_exit_four(
    command: str, phrases: tuple[str, ...]
) -> None:
    """#1176: both helps omitted two exit-1 refusals and over-claimed exit 4.

    Each exit-1 list omitted a record behind a link it will not follow and a review
    root that is not a directory. Each exit-4 sentence claimed every path under
    ``.theurian/``, while a record link that leaves the tree, and build's store
    file, exit 1.
    """
    result = runner.invoke(app, ["review", command, "--help"], catch_exceptions=False)

    assert result.exit_code == 0
    collapsed = " ".join(result.stdout.split())
    for phrase in phrases:
        assert phrase in collapsed, f"`review {command} --help` does not say {phrase!r}"
