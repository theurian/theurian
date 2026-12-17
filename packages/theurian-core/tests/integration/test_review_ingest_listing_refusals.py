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
from fakes import CannedReviewProvider
from migration_fixtures import body_pin
from typer.testing import CliRunner

from theurian.application.project_service import REVIEW_SEARCH_STORE_ID, ProjectPaths
from theurian.cli import review_commands
from theurian.cli.context import resolve_context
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


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project carrying three records, with the process standing in it."""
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
    ReviewEvidenceStore(ProjectPaths.of(root).review).write(
        [_record(n) for n in (1, 2, 3)],
        run=IngestionRun("01K1AAAAAA01234567890ABCDE", datetime(2026, 9, 11, 9, 0, tzinfo=UTC)),
    )
    return root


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
    review = ProjectPaths.of(_project(tmp_path, monkeypatch)).review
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


_BODY: Final = "# Retry policy\n\nRetry three times.\n"
_MIGRATION: Final = "01K1AAAAAA01234567890ABCDE-retry-policy.yaml"


def _with_a_migration(root: Path) -> None:
    knowledge = root / ".theurian" / "knowledge"
    knowledge.mkdir()
    (knowledge / "retry-policy.md").write_text(_BODY, encoding="utf-8")
    (root / ".theurian" / "migrations").mkdir()
    (root / ".theurian" / "migrations" / _MIGRATION).write_text(
        f"""apiVersion: theurian.dev/v1
id: 01K1AAAAAA01234567890ABCDE
createdAt: 2026-08-02T10:00:00+09:00
author: engineer@example.com
operations:
  - op: createItem
    itemId: architecture.retry-policy
    kind: architecture
    namespace: backend
    owner: platform-team
  - op: upsertRevision
    itemId: architecture.retry-policy
    revisionId: 01K1AAAREV01234567890ABCDE
    contentFile: ../knowledge/retry-policy.md
    contentSha256: {body_pin(_BODY)}
    metadata:
      title: Retry policy
      contentType: text/markdown
      kind: architecture
      namespace: backend
      status: approved
      owner: platform-team
      trustLevel: reviewed
      sourceAnchors:
        - provider: git
          sourceUri: git://demo/retry-policy.md
""",
        encoding="utf-8",
    )


def _linked_out(root: Path, path: Path) -> None:
    """Leave a link at ``path`` to a name beside the working tree."""
    outside = root.parent / path.name
    if path.exists():
        path.rename(outside)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside)


def _migration_file_out(root: Path) -> str:
    _linked_out(root, root / ".theurian" / "migrations" / _MIGRATION)
    return _MIGRATION


def _state_database_out(root: Path) -> str:
    context = resolve_context(root)
    database = context.paths.database_for(context.state_hash)
    _linked_out(root, database)
    return database.name


def _body_edited(root: Path) -> str:
    (root / ".theurian" / "knowledge" / "retry-policy.md").write_text("edited\n", encoding="utf-8")
    return "but the migration pins"


def _record_out(root: Path) -> str:
    return _escaping_record(ProjectPaths.of(root).review)


def _store_file_out(root: Path) -> str:
    store = ProjectPaths.of(root).review_search_for(REVIEW_SEARCH_STORE_ID)
    _linked_out(root, store)
    return repr(store.name)


@pytest.mark.parametrize("command", ["build", "ingest"])
@pytest.mark.parametrize(
    ("plant", "code"),
    [
        (_migration_file_out, 4),
        (_state_database_out, 4),
        (_body_edited, 4),
        (_record_out, 1),
        (_store_file_out, 1),
    ],
    ids=[
        "migration-file-out-exits-4",
        "state-database-out-exits-4",
        "content-sha256-mismatch-exits-4",
        "record-out-exits-1",
        "search-store-file-out-exits-1",
    ],
)
def test_the_exit_four_sentence_holds_on_each_side_of_its_carve_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    plant: Callable[[Path], str],
    code: int,
) -> None:
    """The first three exit 4, and 9b1158d9's exit-4 sentences named none of them.

    The last two sit in the current sentence's carve-out: an entry below
    ``.theurian/review/`` and the search store file exit 1. Ingest lands nothing
    and so reaches the rebuild.
    """
    root = _project(tmp_path, monkeypatch)
    _with_a_migration(root)
    monkeypatch.setattr(
        review_commands, "GitHubReviewProvider", lambda **_kwargs: CannedReviewProvider(())
    )
    named = plant(root)

    argv = ["review", "build"] if command == "build" else ["review", "ingest", REPOSITORY]
    result = runner.invoke(app, [*argv, "--json"], catch_exceptions=False)

    assert result.exit_code == code, result.stderr
    assert named in json.loads(result.stderr)["error"]


@pytest.mark.parametrize(
    ("command", "phrases"),
    [
        (
            "ingest",
            (
                "cannot be read or written or sits behind a link this command will not follow",
                "something other than a directory stands at `.theurian/review`",
                "4 when a migration under `.theurian/migrations/` does not load, or its "
                "content file no longer matches the `contentSha256` it pins; an applied "
                "migration was since edited or removed",
                "or a path under `.theurian/`, other than an entry below `.theurian/review/` "
                "or the search store file in `.theurian/state/`, could not be proved",
            ),
        ),
        (
            "build",
            (
                "a record this build cannot store, or that sits behind a link it will not "
                "follow (the message names the file)",
                "something other than a directory standing at .theurian/review",
                "a search store file there that resolves outside .theurian/state/",
                "4 when a migration under .theurian/migrations/ does not load, or its "
                "content file no longer matches the contentSha256 it pins; an applied "
                "migration was since edited or removed",
                "or a path under .theurian/, other than an entry below .theurian/review/ "
                "or the search store file in .theurian/state/, could not be proved",
            ),
        ),
    ],
    ids=["ingest", "build"],
)
def test_the_help_names_the_exit_one_refusals_and_the_exit_four_causes(
    command: str, phrases: tuple[str, ...]
) -> None:
    """#1176: both helps omitted two exit-1 refusals, and misstated exit 4.

    Each exit-1 list omitted a record behind a link it will not follow and a review
    root that is not a directory. At 28caca29 each exit-4 sentence claimed every
    path under ``.theurian/``; at 9b1158d9 it listed paths and no migration cause.
    """
    result = runner.invoke(app, ["review", command, "--help"], catch_exceptions=False)

    assert result.exit_code == 0
    collapsed = " ".join(result.stdout.split())
    for phrase in phrases:
        assert phrase in collapsed, f"`review {command} --help` does not say {phrase!r}"
