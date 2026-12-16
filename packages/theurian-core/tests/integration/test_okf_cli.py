"""``theurian okf import``, invoked in-process (ADR-0037).

The adapter's own tests: that the option surface reaches the service, that a
refusal arrives as JSON with a remedy rather than a traceback, and that the
JSON payload names what a caller needs -- the drafted proposal ids, the
per-kind refusal counts, and each refusal's kind, key and literal string. The
service's own acceptance criteria are ``test_okf_import.py``'s.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from theurian.cli.main import app

pytestmark = pytest.mark.integration

runner = CliRunner()

EXIT_INVALID_INPUT = 2

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0

_VANILLA_CONCEPT = """---
type: decision
title: A vanilla concept
status: stable
---

Body prose with no theurian_* keys at all.
"""

_BUNDLE_OPTIONS: tuple[str, ...] = (
    "--owner",
    "platform-team",
    "--author",
    "dana@example.com",
    "--agent-id",
    "claude-code",
    "--task-id",
    "task-okf",
    "--model",
    "claude-opus-5",
    "--reasoning",
    "Importing a bundle a teammate shared.",
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "demo"
    root.mkdir()
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(args, cwd=root, check=True, capture_output=True)  # noqa: S603

    monkeypatch.setenv("THEURIAN_DATA_DIR", str(tmp_path / "datadir"))
    monkeypatch.chdir(root)
    _invoke("init")
    yield root


def _invoke(*args: str) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    stream = result.stdout if result.exit_code == 0 else (result.stderr or result.stdout)
    return result.exit_code, json.loads(stream) if stream.strip() else {}


def _write(bundle: Path, relative: str, text: str) -> None:
    target = bundle / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def test_okf_import_reports_the_drafted_proposal_and_the_counts(project: Path) -> None:
    bundle = project.parent / "bundle"
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)

    assert code == 0, payload
    assert payload["conceptsAdmitted"] == 1
    assert payload["refusalsByKind"] == {}
    assert payload["refusals"] == []
    assert len(payload["proposalIds"]) == 1


def test_okf_import_reports_a_refusal_by_kind_key_and_literal_never_a_resolved_path(
    project: Path,
) -> None:
    bundle = project.parent / "bundle"
    _write(
        bundle,
        "bad.md",
        "---\n"
        "type: decision\n"
        "title: Bad body file\n"
        "status: stable\n"
        "theurian_content_type: application/json\n"
        "theurian_body_file: ../../../../etc/passwd\n"
        "---\n\nbody\n",
    )
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)

    assert code == 0, payload
    assert payload["conceptsAdmitted"] == 1
    assert payload["refusalsByKind"] == {"reference": 1}
    [refusal] = payload["refusals"]
    assert refusal == {
        "kind": "reference",
        "key": "theurian_body_file",
        "literal": "../../../../etc/passwd",
    }
    dumped = json.dumps(payload)
    assert str(project) not in dumped
    # `bundle` sits beside `project`, not under it (`project.parent / "bundle"`):
    # sweeping only `project` never exercised the bundle's own resolved prefix.
    assert str(bundle.resolve()) not in dumped


def test_okf_import_text_output_renders_each_refusal_as_its_own_line(project: Path) -> None:
    """`_emit`'s text renderer prints an untouched list entry with `str()`,
    which would read as a Python dict repr for a refusal; the command formats
    each one into a line first.
    """
    bundle = project.parent / "bundle"
    _write(
        bundle,
        "bad.md",
        "---\n"
        "type: decision\n"
        "title: Bad body file\n"
        "status: stable\n"
        "theurian_content_type: application/json\n"
        "theurian_body_file: ../../../../etc/passwd\n"
        "---\n\nbody\n",
    )
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)

    result = runner.invoke(
        app, ["okf", "import", str(bundle), *_BUNDLE_OPTIONS], catch_exceptions=False
    )

    assert result.exit_code == 0, result.stdout
    assert "  - reference theurian_body_file: ../../../../etc/passwd" in result.stdout
    assert "{'kind'" not in result.stdout


def test_okf_import_over_a_directory_shaped_concept_still_emits_json_not_a_traceback(
    project: Path,
) -> None:
    """Review-Finding: security HIGH -- seven read-failure shapes previously
    aborted the whole bundle with a Rich traceback, an empty stdout under
    `--json`. A directory named `*.md` is one of them; this pins the fix at
    the CLI's own `--json` boundary, not only at the service layer
    `test_okf_import.py`'s battery already covers.
    """
    bundle = project.parent / "bundle"
    (bundle / "a-directory.md").mkdir(parents=True)
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)

    assert code == 0, payload
    assert payload["conceptsAdmitted"] == 1
    assert payload["refusalsByKind"] == {"concept": 1}
    dumped = json.dumps(payload)
    assert str(project) not in dumped
    assert str(bundle.resolve()) not in dumped


def test_okf_import_refusals_by_kind_counts_each_kind_separately(project: Path) -> None:
    """Review-Finding: code-review MEDIUM -- ImportRefusal.key spans four
    undiscriminated namespaces and the payload count conflates them. One run
    producing three distinct kinds proves the counts do not collapse into
    each other -- the single-kind test above cannot tell a fixed aggregator
    from one that always reports a single bucket.
    """
    bundle = project.parent / "bundle"
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)
    _write(bundle, "malformed.md", "---\ntitle: Missing type and status\n---\n\nbody\n")
    _write(
        bundle,
        "bad-body.md",
        "---\n"
        "type: decision\n"
        "title: Bad body file\n"
        "status: stable\n"
        "theurian_content_type: application/json\n"
        "theurian_body_file: ../../../../etc/passwd\n"
        "---\n\nbody\n",
    )
    _write(
        bundle,
        "bad-relation.md",
        "---\n"
        "type: decision\n"
        "title: Bad relation\n"
        "status: stable\n"
        "theurian_relations:\n"
        "  - type: made_up_relation_type\n"
        "    target: other.concept\n"
        "---\n\nbody\n",
    )

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)

    assert code == 0, payload
    assert payload["refusalsByKind"] == {"concept": 1, "reference": 1, "relations": 1}
    assert sum(payload["refusalsByKind"].values()) == len(payload["refusals"])


def test_okf_import_item_filter_admits_only_the_named_concept(project: Path) -> None:
    bundle = project.parent / "bundle"
    _write(bundle, "vanilla.md", _VANILLA_CONCEPT)
    _write(
        bundle,
        "other.md",
        "---\ntype: decision\ntitle: Another concept\nstatus: stable\n---\n\nbody\n",
    )

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS, "--item", "vanilla")

    assert code == 0, payload
    assert payload["conceptsAdmitted"] == 1


def test_okf_import_over_the_operation_cap_refuses_with_a_remedy_naming_item(
    project: Path,
) -> None:
    bundle = project.parent / "bundle"
    for index in range(126):
        _write(
            bundle,
            f"concept-{index}.md",
            f"---\ntype: decision\ntitle: Concept {index}\nstatus: stable\n---\n\nbody\n",
        )

    code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)

    assert code == EXIT_INVALID_INPUT
    assert "--item" in payload["remedy"]


def test_the_import_service_is_handed_the_draft_only_facade_and_not_the_service(
    project: Path,
) -> None:
    """The OKF import is the second surface carrying ADR-0032 decision 8's promise.

    ``OkfImportService(drafts=service)  # type: ignore[arg-type]`` left this file
    and ``test_okf_commands.py`` green at 6c3c2827 (23 passed, those two files); mypy, without
    the ignore, caught it. RED driver: that mutant.
    """
    from theurian.application.proposal_service import ProposalService
    from theurian.cli.context import resolve_context
    from theurian.cli.okf_commands import _service

    drafts: Any = _service(resolve_context(project))._drafts

    assert type(drafts).__name__ == "DraftOnlyProposals"
    assert not isinstance(drafts, ProposalService)
    assert not hasattr(drafts, "accept")
    assert not hasattr(drafts, "_commit")


#: Per shape: the bundle path under ``project.parent``, the errno its ``stat``
#: meets, and the exception type the refusal names. ``eacces`` sits under a
#: directory at ``0o000``.
_UNANSWERABLE_BUNDLES = {
    "eacces": ("locked/bundle", errno.EACCES, "PermissionError"),
    "enametoolong": ("x" * 300, errno.ENAMETOOLONG, "OSError"),
    "self-loop": ("bundle", errno.ELOOP, "OSError"),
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
        "enametoolong",
        pytest.param(
            "self-loop",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="symlinks need privileges on Windows"
            ),
        ),
    ],
)
def test_okf_import_of_a_path_the_os_will_not_answer_for_names_the_errno(
    project: Path, shape: str
) -> None:
    """#1042: "is not a directory" was false of a path the OS would not answer for.

    3.14's ``Path.is_dir()`` answered ``False`` for ``EACCES`` and
    ``ENAMETOOLONG``, so the import said so and told the caller to pass a
    directory; 3.13's raised past the CLI's handlers as a traceback. A self-loop
    link got the "not a directory" sentence on both.
    """
    relative, refusal, kind = _UNANSWERABLE_BUNDLES[shape]
    bundle = project.parent / relative
    locked = project.parent / "locked"
    if shape == "self-loop":
        bundle.symlink_to(bundle.name)
    if shape == "eacces":
        locked.mkdir()
        locked.chmod(0)
    try:
        with pytest.raises(OSError) as refused:
            bundle.stat()
        assert refused.value.errno == refusal, "the plant carries its shape"
        code, payload = _invoke("okf", "import", str(bundle), *_BUNDLE_OPTIONS)
    finally:
        if shape == "eacces":
            locked.chmod(0o755)

    assert code == EXIT_INVALID_INPUT, payload
    assert payload["error"] == f"{bundle} could not be examined ({kind})."
    assert f"ls -ld {bundle}" in payload["remedy"]
    assert "theurian okf import" in payload["remedy"]
