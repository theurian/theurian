"""Ingestion against a real filesystem (FR-S1 .. FR-S6).

Two properties matter more than the happy path: one bad document must not take
down the run, and an unchanged document must not be reparsed.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
from typer.testing import CliRunner

from theurian.application.ingestion_service import (
    DIRECTORY_LINK_REASON,
    INGESTIBLE_SUBDIRECTORIES,
    IngestionRequest,
    IngestionService,
    manifest_from,
)
from theurian.cli.main import app
from theurian.domain.ingestion import IngestionReport
from theurian.domain.ports import SourceParser
from theurian.domain.values import MediaType
from theurian.infrastructure.filesystem.parsers.registry import (
    ParserRegistry,
    detect_media_type,
)
from theurian.infrastructure.review_evidence import EvidenceKind, record_path
from theurian.security.paths import MAX_SOURCE_FILE_BYTES

pytestmark = pytest.mark.integration

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0


class _Resolver:
    def __init__(self) -> None:
        self._registry = ParserRegistry()

    def detect(self, path: PurePosixPath, data: bytes) -> MediaType | None:
        return detect_media_type(path, data)

    def for_media_type(self, media_type: MediaType) -> SourceParser | None:
        return self._registry.for_media_type(media_type)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    for relative in ("knowledge/architecture", "knowledge/domain", "specifications", "generated"):
        (root / ".theurian" / relative).mkdir(parents=True)
    return root


def _ingest(root: Path, known: dict[str, str] | None = None) -> IngestionReport:
    return IngestionService(_Resolver()).ingest(
        IngestionRequest(
            project_root=root,
            knowledge_dir=root / ".theurian",
            known_hashes=known or {},
            commit_sha="a" * 40,
            repository="acme/demo",
        )
    )


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / ".theurian" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# -- The happy path --------------------------------------------------------


def test_every_supported_format_is_ingested(project: Path) -> None:
    _write(project, "knowledge/architecture/auth.md", "# Auth\n\nSigned tokens.\n")
    _write(project, "specifications/spec.yaml", "id: spec.x\ntitle: Spec X\n")
    _write(project, "specifications/data.json", '{"title": "Data"}')
    _write(project, "specifications/api.yaml", "openapi: 3.1.0\ninfo:\n  title: API\npaths: {}\n")

    report = _ingest(project)

    assert report.succeeded
    assert {d.parser_id for d in report.documents} == {"markdown", "yaml", "json", "openapi"}


def test_every_document_carries_an_anchor(project: Path) -> None:
    """FR-S3. A commit SHA plus a path pins an immutable object, so the anchor
    still resolves after the file is edited or moved."""
    _write(project, "knowledge/architecture/auth.md", "# Auth\n")

    document = _ingest(project).documents[0]
    anchor = document.anchors[0]

    assert anchor.commit_sha == "a" * 40
    assert anchor.repository == "acme/demo"
    assert anchor.file_path == ".theurian/knowledge/architecture/auth.md"
    assert anchor.is_git_anchored


def test_structured_documents_gain_a_projection(project: Path) -> None:
    _write(project, "specifications/spec.yaml", "outcomes:\n  failure:\n    code: NOPE\n")

    document = _ingest(project).documents[0]

    assert document.text_projection is not None
    assert "outcomes.failure.code: NOPE" in document.text_projection
    assert "NOPE" in document.searchable_text


# -- Failure isolation -----------------------------------------------------


def test_one_bad_document_does_not_stop_the_run(project: Path) -> None:
    """A malformed file among two hundred must not make the other 199
    unavailable."""
    _write(project, "knowledge/architecture/good.md", "# Good\n")
    _write(project, "specifications/broken.yaml", "key: [unclosed\n")
    _write(project, "specifications/fine.yaml", "id: ok\n")

    report = _ingest(project)

    assert len(report.documents) == 2
    assert len(report.failures) == 1
    assert report.failures[0].path.endswith("broken.yaml")
    assert not report.succeeded


def test_a_source_over_the_size_cap_is_a_failure_not_a_silent_drop(project: Path) -> None:
    """Dropping an oversized source at discovery published ``failed: 0`` at exit 0 with the
    document in neither ``documents`` nor ``failures`` (#1174). The file is real and over the
    cap: shrinking the cap by patch would pass a small file the old discovery filter kept."""
    _write(project, "knowledge/architecture/good.md", "# Good\n")
    oversized = _write(project, "knowledge/architecture/huge.md", "")
    with oversized.open("r+b") as handle:
        handle.truncate(MAX_SOURCE_FILE_BYTES + 1)

    report = _ingest(project)

    assert [f.path for f in report.failures] == [".theurian/knowledge/architecture/huge.md"]
    assert not report.succeeded


def test_completing_and_succeeding_are_different(project: Path) -> None:
    """A run that parses 199 of 200 completes and did not succeed, and a caller
    needs to tell those apart."""
    _write(project, "knowledge/architecture/good.md", "# Good\n")
    _write(project, "specifications/broken.yaml", "key: [unclosed\n")

    report = _ingest(project)

    assert report.total_discovered == 2
    assert not report.succeeded


#: Per shape: the source, the errno its ``stat`` meets, the failure reason's head.
#: ``eacces`` is a directory at ``0o444``, which the walk can list but not stat.
_UNSTATABLE_SOURCES = {
    "eacces": ("knowledge/sub/hidden.md", errno.EACCES, "unreadable: [Errno 13]"),
    "self-loop-link": ("knowledge/loop.md", errno.ELOOP, "Path traverses more than"),
}


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(
            "eacces",
            marks=pytest.mark.skipif(
                _CANNOT_BE_REFUSED_BY_A_MODE, reason="POSIX permission bits, and not as root"
            ),
        ),
        pytest.param(
            "self-loop-link",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="symlinks need privileges on Windows"
            ),
        ),
    ],
)
def test_a_source_the_os_will_not_stat_fails_only_its_own_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """#1042: a source the walk could not stat was left out of the report.

    3.14's ``Path.is_file()`` answered ``False`` for ``EACCES``, so ``ingest
    --json`` published ``succeeded: true`` at exit 0 with the source in neither
    ``documents`` nor ``failures``; 3.13's raised it as a traceback. A self-loop
    link was skipped silently on both, and now fails its document like any other
    unreadable source.
    """
    relative, refusal, reason = _UNSTATABLE_SOURCES[shape]
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True, capture_output=True)  # noqa: S607
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "datadir"))
    monkeypatch.chdir(root)
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--json"], catch_exceptions=False).exit_code == 0
    _write(root, "knowledge/readable.md", "# Readable\n")
    source = _write(root, relative, "# Hidden\n")
    if shape == "self-loop-link":
        source.unlink()
        source.symlink_to(source.name)
    else:
        source.parent.chmod(0o444)
    try:
        with pytest.raises(OSError) as refused:
            source.stat()
        assert refused.value.errno == refusal, "the plant carries its shape"
        result = runner.invoke(app, ["ingest", "--json"], catch_exceptions=False)
    finally:
        source.parent.chmod(0o755)

    report = json.loads(result.stdout)
    assert result.exit_code == 4, report
    assert report["succeeded"] is False
    assert [d["path"] for d in report["documents"]] == [".theurian/knowledge/readable.md"]
    [failure] = report["failures"]
    assert failure["path"] == f".theurian/{relative}"
    assert failure["reason"].startswith(reason), failure


@pytest.fixture
def cli_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, CliRunner]:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "datadir"))
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True, capture_output=True)  # noqa: S607
    monkeypatch.chdir(root)
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--json"], catch_exceptions=False).exit_code == 0
    _write(root, "knowledge/readable.md", "# Readable\n")
    _write(root, "specifications/spec.md", "# Spec\n")
    return root, runner


#: Per shape: the source root planted, the errno its ``stat`` meets, the sibling's document.
_UNSTATABLE_ROOTS = {
    "link-into-mode-000": ("knowledge", errno.EACCES, ".theurian/specifications/spec.md"),
    "self-loop-link": ("specifications", errno.ELOOP, ".theurian/knowledge/readable.md"),
}


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(
            "link-into-mode-000",
            marks=pytest.mark.skipif(
                _CANNOT_BE_REFUSED_BY_A_MODE or sys.platform == "win32",
                reason="POSIX permission bits and symlinks, and not as root",
            ),
        ),
        pytest.param(
            "self-loop-link",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="symlinks need privileges on Windows"
            ),
        ),
    ],
)
def test_a_source_root_the_os_will_not_stat_fails_the_run_and_spares_its_sibling(
    cli_project: tuple[Path, CliRunner], shape: str
) -> None:
    """#1042: a source root the OS will not stat must fail the run under its own name.

    At 39425e32, with ``.theurian/knowledge`` a link into a mode-000 directory, ``ingest
    --json`` raised ``PermissionError`` on 3.13 and published ``succeeded: true`` at exit 0 on
    3.14; a self-loop link at ``.theurian/specifications`` exited 0 on both.
    """
    root, runner = cli_project
    subdirectory, refusal, sibling = _UNSTATABLE_ROOTS[shape]
    planted = root / ".theurian" / subdirectory
    locked = root / "locked"
    locked.mkdir()
    planted.rename(locked / "inner")
    if shape == "self-loop-link":
        planted.symlink_to(planted.name)
    else:
        planted.symlink_to("../locked/inner")
        locked.chmod(0o000)
    try:
        with pytest.raises(OSError) as refused:
            planted.stat()
        assert refused.value.errno == refusal, "the plant carries its shape"
        result = runner.invoke(app, ["ingest", "--json"], catch_exceptions=False)
    finally:
        locked.chmod(0o755)

    report = json.loads(result.stdout)
    assert result.exit_code == 4, report
    assert (report["succeeded"], report["failed"]) == (False, 1), report
    [failure] = report["failures"]
    assert failure["path"] == f".theurian/{subdirectory}"
    assert failure["reason"].startswith(f"unreadable: [Errno {refusal}]"), failure
    assert [d["path"] for d in report["documents"]] == [sibling]


_ABSENT_ROOT_STDOUT = """\
{
  "documents": [
    {
      "contentType": "text/markdown",
      "parser": "markdown",
      "path": ".theurian/knowledge/readable.md",
      "structured": true,
      "title": "Readable"
    }
  ],
  "failed": 0,
  "failures": [],
  "ingested": 1,
  "skipped": 0,
  "skippedSources": [],
  "succeeded": true,
  "unchanged": 0,
  "warnings": []
}
"""


def test_an_absent_source_root_is_still_skipped_silently(
    cli_project: tuple[Path, CliRunner],
) -> None:
    """The control beside the refusals above: a project without ``.theurian/specifications``
    must not fail every ingest. GREEN at 39425e32 on 3.13 and 3.14."""
    root, runner = cli_project
    absent = root / ".theurian" / "specifications"
    absent.rename(root / "set-aside")
    with pytest.raises(FileNotFoundError):
        absent.stat()

    result = runner.invoke(app, ["ingest", "--json"], catch_exceptions=False)

    assert (result.exit_code, result.stdout) == (0, _ABSENT_ROOT_STDOUT)


def test_invalid_utf8_fails_only_its_own_document(project: Path) -> None:
    (project / ".theurian/knowledge/architecture/bad.md").write_bytes(b"\xff\xfe not utf8")
    _write(project, "knowledge/architecture/good.md", "# Good\n")

    report = _ingest(project)

    assert len(report.documents) == 1
    assert len(report.failures) == 1


# -- Incremental ingestion -------------------------------------------------


def test_unchanged_documents_are_not_reparsed(project: Path) -> None:
    _write(project, "knowledge/architecture/auth.md", "# Auth\n")
    first = _ingest(project)
    manifest = manifest_from(first, {})

    second = _ingest(project, manifest)

    assert second.documents == []
    assert len(second.unchanged) == 1


def test_a_document_with_front_matter_stays_unchanged(project: Path) -> None:
    """The regression that made every Markdown file with front matter reparse
    forever: the manifest stored the body hash while the early exit compared the
    source hash, and for such a file those differ.
    """
    _write(
        project,
        "knowledge/architecture/auth.md",
        "---\nreviewers: [a]\n---\n\n# Auth\n\nBody.\n",
    )

    first = _ingest(project)
    manifest = manifest_from(first, {})
    second = _ingest(project, manifest)
    third = _ingest(project, manifest_from(second, manifest))

    assert len(second.unchanged) == 1, "front matter must not defeat the early exit"
    assert len(third.unchanged) == 1, "and must stay stable across further runs"


def test_the_manifest_carries_unchanged_entries_forward(project: Path) -> None:
    """Unchanged files are never reparsed, so they are absent from `documents`.
    Dropping them from the manifest would make every second run a full reparse.
    """
    _write(project, "knowledge/architecture/a.md", "# A\n")
    _write(project, "knowledge/architecture/b.md", "# B\n")

    first = manifest_from(_ingest(project), {})
    second_report = _ingest(project, first)
    second = manifest_from(second_report, first)

    assert len(second) == 2
    assert second == first


def test_an_edited_document_is_reparsed(project: Path) -> None:
    path = _write(project, "knowledge/architecture/auth.md", "# Auth\n")
    manifest = manifest_from(_ingest(project), {})

    path.write_text("# Auth\n\nNow with more content.\n", encoding="utf-8")
    report = _ingest(project, manifest)

    assert len(report.documents) == 1
    assert report.unchanged == []


# -- What is and is not ingested -------------------------------------------


def test_derived_directories_are_not_ingested(project: Path) -> None:
    """Ingesting `generated/` would feed Theurian's own output back into itself
    as though it were a source (ADR-0004)."""
    _write(project, "generated/reviews/pr-431.md", "# Generated\n")
    _write(project, "knowledge/architecture/real.md", "# Real\n")

    report = _ingest(project)

    assert [d.path for d in report.documents] == [".theurian/knowledge/architecture/real.md"]


def test_the_walk_reaches_exactly_two_subdirectories_of_the_theurian_root() -> None:
    """The membership `.theurian/review/` is outside, pinned rather than argued.

    ADR-0030 slice 2 lands review evidence at `.theurian/review/`, a **sibling**
    of the two directories below. Nothing about that placement stops a later
    change adding a third member to this tuple, and adding one is how review
    evidence would start reaching the knowledge index -- a corpus the review
    ingestion's own gate screened for a different purpose, arriving on a serving
    surface slice 2 does not own. The equality is what makes that a deliberate
    two-file diff.

    What a third member has to answer, stated here because this is where the
    diff lands: whether the directory holds *sources* a project authored, and
    whether everything under it has already passed whatever gate the surface
    that serves it requires. `review/` fails the first (Theurian writes it) and
    slice 2 does not answer the second (its serving slice is 3).
    """
    assert INGESTIBLE_SUBDIRECTORIES == ("knowledge", "specifications"), (
        "the ingestion walk's subdirectory list moved. If a member was added, say "
        "in the same commit what serves it and which gate cleared it; "
        "`.theurian/review/` in particular is written by `theurian review ingest` "
        "and is served by nothing in this slice."
    )


def test_a_landed_review_evidence_file_is_not_discovered(project: Path) -> None:
    """The cross-tool claim, driven from the walk that would carry it.

    The plant is built through the evidence store's own layout function rather
    than spelled here, so it sits exactly where `theurian review ingest` writes
    -- a hashed repository directory, a kind directory, a leaf -- and the test
    follows the layout if it moves.

    The knowledge document beside it is the positive control: without it, a walk
    that discovered nothing at all would pass.
    """
    relative = record_path(
        provider="github",
        identity="acme/order-service",
        kind=EvidenceKind.PULL_REQUEST,
        provider_id="1",
    )
    _write(project, f"review/{relative}", '{"formatVersion": 1}\n')
    _write(project, "knowledge/architecture/real.md", "# Real\n")

    report = _ingest(project)

    assert [d.path for d in report.documents] == [".theurian/knowledge/architecture/real.md"]
    assert report.total_discovered == 1, (
        f"the walk discovered {report.total_discovered} files where one document "
        f"was planted under an ingestible subdirectory"
    )
    assert "review" not in " ".join(
        [*(s.path for s in report.skipped), *(f.path for f in report.failures)]
    )


def test_unknown_formats_are_skipped_not_failed(project: Path) -> None:
    """A `.txt` note is not a parse failure; nothing claims it."""
    _write(project, "knowledge/architecture/notes.txt", "plain text")

    report = _ingest(project)

    [skipped] = report.skipped
    assert skipped.path == ".theurian/knowledge/architecture/notes.txt"
    assert skipped.reason == "unrecognised media type"
    assert report.succeeded


def test_hidden_files_are_ignored(project: Path) -> None:
    _write(project, "knowledge/architecture/.gitkeep", "")
    assert _ingest(project).total_discovered == 0


def test_an_empty_project_ingests_nothing(project: Path) -> None:
    report = _ingest(project)
    assert report.succeeded
    assert report.total_discovered == 0


def test_discovery_order_is_stable(project: Path) -> None:
    """A failure must report the same first offender on every run rather than
    whichever the filesystem happened to yield first."""
    for name in ("c", "a", "b"):
        _write(project, f"knowledge/domain/{name}.md", f"# {name}\n")

    first = [d.path for d in _ingest(project).documents]
    second = [d.path for d in _ingest(project).documents]

    assert first == second == sorted(first)


# -- Security --------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_escaping_the_project_fails_only_itself(project: Path) -> None:
    """SEC-7, T-5, through the ingestion walk."""
    _write(project, "knowledge/architecture/good.md", "# Good\n")
    (project / ".theurian/knowledge/architecture/leak.md").symlink_to("/etc/passwd")

    report = _ingest(project)

    assert len(report.documents) == 1
    assert any("escapes the permitted root" in f.reason for f in report.failures)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_that_leaves_the_project_and_returns_is_not_ingested(project: Path) -> None:
    """The third call site of the route check (#288, round 1 R1-A).

    ``ingest`` reads through ``read_source_file`` like the loader and the accept
    path, so the class reaches it too -- and here the consequence is that the
    document is parsed into the ingestion report, not merely validated. The link
    resolves to a real in-project file, so every check keyed on the destination
    passes it; the route is what refuses it.

    The plain neighbour is the control: one document is still ingested, so this
    pins a containment rule rather than a walk that fails everything it meets.
    """
    _write(project, "knowledge/architecture/good.md", "# Good\n")
    knowledge = project / ".theurian" / "knowledge"
    outside = project.parent / "outside-ingest"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "back.md").symlink_to(knowledge / "architecture" / "good.md")
    (knowledge / "architecture" / "gate.md").symlink_to(outside / "back.md")

    report = _ingest(project)

    assert [document.path for document in report.documents] == [
        ".theurian/knowledge/architecture/good.md"
    ], "the plain neighbour is still ingested; only the route through outside is refused"
    assert any(
        "link pointing outside the project" in failure.reason for failure in report.failures
    ), (
        "and it says why: the link's absolute target names no spelling of this project, "
        "which is a truer sentence than 'escapes the permitted root' for a route that "
        "comes back inside"
    )


def _plant_the_three_link_shapes(project: Path) -> None:
    """A file link, a directory link and a real subdirectory, all inside the project."""
    architecture = project / ".theurian/knowledge/architecture"
    _write(project, "knowledge/architecture/a.md", "# A\n")
    elsewhere = project / "docs-elsewhere"
    elsewhere.mkdir()
    (elsewhere / "linked.md").write_text("# Linked\n", encoding="utf-8")
    (architecture / "alias.md").symlink_to(elsewhere / "linked.md")
    (architecture / "viadir").symlink_to(elsewhere, target_is_directory=True)
    _write(project, "knowledge/architecture/sub/real.md", "# Real\n")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_directory_link_under_a_source_root_is_disclosed_not_dropped(project: Path) -> None:
    """#1306. ``rglob`` does not descend into a directory link and ``_is_candidate`` drops
    the link itself, so the run published ``succeeded: true`` with documents silently
    missing. The link must reach ``skipped`` with a reason, and stay no failure.

    The file link and the real subdirectory are the controls: both are still ingested
    and neither is skipped, so this pins one disclosure and not a walk that skips links.
    """
    _plant_the_three_link_shapes(project)

    report = _ingest(project)

    prefix = ".theurian/knowledge/architecture"
    assert sorted(d.path for d in report.documents) == [
        f"{prefix}/a.md",
        f"{prefix}/alias.md",
        f"{prefix}/sub/real.md",
    ]
    assert report.failures == [] and report.succeeded
    [skipped] = report.skipped
    assert skipped.path == f"{prefix}/viadir"
    assert "directory link" in skipped.reason


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_dot_named_directory_link_is_disclosed_while_a_real_dot_directory_is_walked(
    project: Path,
) -> None:
    """#1306 round 1: ``_discover``'s dot-name rule ran before the directory-link check,
    so ``.archive -> <dir>`` still dropped its documents with ``skipped == []``.

    The real ``.drafts/`` directory is the control: ``rglob`` descends into it today,
    and that walk must not change.
    """
    domain = project / ".theurian/knowledge/domain"
    elsewhere = project / "docs-elsewhere"
    elsewhere.mkdir()
    (elsewhere / "linked.md").write_text("# Linked\n", encoding="utf-8")
    (domain / ".archive").symlink_to(elsewhere, target_is_directory=True)
    _write(project, "knowledge/domain/.drafts/real.md", "# Real\n")

    report = _ingest(project)

    prefix = ".theurian/knowledge/domain"
    assert [d.path for d in report.documents] == [f"{prefix}/.drafts/real.md"]
    assert report.failures == [] and report.succeeded
    [skipped] = report.skipped
    assert skipped.path == f"{prefix}/.archive"
    assert skipped.reason == DIRECTORY_LINK_REASON


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_ingest_json_lists_a_skipped_directory_link_with_its_reason(
    cli_project: tuple[Path, CliRunner],
) -> None:
    """#1306: ``skipped`` stays a count for existing readers; ``skippedSources`` names
    each skipped source and why."""
    root, runner = cli_project
    elsewhere = root / "docs-elsewhere"
    elsewhere.mkdir()
    (elsewhere / "linked.md").write_text("# Linked\n", encoding="utf-8")
    (root / ".theurian/knowledge/viadir").symlink_to(elsewhere, target_is_directory=True)

    result = runner.invoke(app, ["ingest", "--json"], catch_exceptions=False)

    payload = json.loads(result.stdout)
    assert (result.exit_code, payload["succeeded"], payload["skipped"]) == (0, True, 1)
    [entry] = payload["skippedSources"]
    assert entry["path"] == ".theurian/knowledge/viadir"
    assert "directory link" in entry["reason"]


def test_warnings_reach_the_report(project: Path) -> None:
    """ADR-0019: a governed key in front matter must be visible to the user."""
    _write(
        project,
        "knowledge/architecture/auth.md",
        "---\nstatus: approved\n---\n\n# Auth\n",
    )

    report = _ingest(project)

    assert {w.code for w in report.warnings} == {"front-matter-governed-field"}


def test_front_matter_status_never_reaches_the_document(project: Path) -> None:
    _write(
        project,
        "knowledge/architecture/auth.md",
        "---\nstatus: approved\n---\n\n# Auth\n\nBody.\n",
    )

    document = _ingest(project).documents[0]

    assert "approved" not in document.body
    assert document.structured is not None
    assert document.structured["frontMatter"]["status"] == "approved"  # type: ignore[index]
