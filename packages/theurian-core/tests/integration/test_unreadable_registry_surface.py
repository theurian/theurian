"""What every surface says about a registry entry it cannot read (ADR-0002, SEC-13).

``ProjectRegistry.load`` skips an entry that names no root path rather than
refusing the whole file, so one hand-edited line no longer stops every project
on the machine. The price is that the skipped id has to be *reported*, by every
surface, with the one remedy that actually works -- and the remedies here are
opposites. An unregistered id needs ``theurian project register``; an id whose
entry cannot be parsed needs ``theurian project unregister`` first, because
``register`` refuses the id while that entry holds it. A single message for both
sends half its readers into a loop.

These tests are about the *message and the field*, not about retrieval, so they
build a registry file directly instead of a project: ``project.list`` reads that
file and nothing else, and ``_resolve`` fails before it opens any database. The
registry lives under ``THEURIAN_DATA_DIR`` in ``tmp_path``, with ``HOME``
redirected and the working directory moved out of this checkout, because the CLI
half of the cross-surface test runs the real command.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final, NamedTuple

import pytest
from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
from tool_result import structured_payload
from typer.testing import CliRunner

from theurian.application.project_service import ProjectRegistry
from theurian.cli.main import app
from theurian.daemon.runner import build_server

pytestmark = pytest.mark.integration

runner = CliRunner()

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0

#: The one registration that loads. Present so that "not registered" has a real
#: id to name, and so `Registered:` is never empty -- an empty list would make
#: "the unreadable ids are not folded into it" unfalsifiable.
READABLE_ID: Final = "demo"

#: Two ids whose entries name no root path, in the two shapes a hand edit
#: leaves: a missing key and an empty string. Keyed so that file order and
#: sorted order differ, because both the error message and `project.list` sort
#: them -- a user retypes these into `unregister`, and JSON-file order would
#: read differently on two machines holding the same registry.
BROKEN_IDS: Final = ("alpha-empty-root", "zeta-no-root-key")

REGISTRY_WITH_BROKEN_ENTRIES: Final[dict[str, Any]] = {
    "zeta-no-root-key": {"defaultBranch": "main"},
    READABLE_ID: {"rootPath": "/somewhere/team-one/api"},
    "alpha-empty-root": {"rootPath": ""},
}

#: Every project-scoped tool resolves through ``_resolve``, so each has to carry
#: the same distinction. Only `knowledge.search` was ever asserted on.
PROJECT_SCOPED_TOOLS: Final[dict[str, dict[str, Any]]] = {
    "knowledge.search": {"query": "signed token"},
    "knowledge.get": {"itemId": "architecture.auth-policy"},
    "knowledge.status": {},
}


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine whose registry is under ``tmp_path`` and nowhere else."""
    directory = tmp_path / "datadir"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(directory))
    monkeypatch.chdir(tmp_path)
    return directory


def _write_registry(data_dir: Path, contents: dict[str, Any] | str) -> ProjectRegistry:
    """Put ``contents`` in the registry file, valid JSON or not."""
    registry = ProjectRegistry.default(data_dir)
    registry.path.parent.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        contents if isinstance(contents, str) else json.dumps(contents), encoding="utf-8"
    )
    return registry


async def _call(registry: ProjectRegistry, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await build_server(registry).call_tool(tool, arguments)
    return structured_payload(result)


async def _failing(registry: ProjectRegistry, tool: str, **arguments: Any) -> str:
    """The text a client actually sees when a tool refuses.

    Through the SDK's re-raise, not off the exception this module raised: the
    SDK rebuilds the error as ``ToolError(f"Error executing tool {name}: {e}")``,
    which keeps ``str(exc)`` and drops every other attribute. Asserting on the
    ``ProjectError`` directly would pass while the client got a dead end.
    """
    with pytest.raises(SdkToolError) as raised:
        await _call(registry, tool, **arguments)
    return str(raised.value)


def _cli(*args: str) -> dict[str, Any]:
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


# -- The two branches of `_resolve` ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(PROJECT_SCOPED_TOOLS))
async def test_an_id_whose_entry_is_unreadable_is_sent_to_unregister(
    data_dir: Path, tool: str
) -> None:
    """The remedy loop this branch exists to break.

    ``theurian project register`` refuses an id while a broken entry holds it,
    so a message telling this caller to run it sends them round in a circle:
    register, be told the id is already in use, read the same advice again. The
    escape is ``unregister`` first, and it has to name the id -- a remedy the
    reader cannot type is not a remedy.

    Asserted on every project-scoped tool because all three go through
    ``_resolve``, and only ``knowledge.search`` had ever been asserted on.
    """
    registry = _write_registry(data_dir, REGISTRY_WITH_BROKEN_ENTRIES)

    message = await _failing(registry, tool, projectId=BROKEN_IDS[0], **PROJECT_SCOPED_TOOLS[tool])

    assert f"theurian project unregister {BROKEN_IDS[0]}" in message
    assert "Run `theurian project register`" not in message, (
        "the command that cannot succeed while this entry exists must not be the instruction"
    )
    assert "is not registered" not in message, "an unreadable entry is present, not missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(PROJECT_SCOPED_TOOLS))
async def test_an_unknown_id_is_sent_to_register_with_the_unreadable_set_named_apart(
    data_dir: Path, tool: str
) -> None:
    """The opposite branch, and the reason the two lists stay separate.

    ``Registered:`` is built from ``load()``, which skips what it cannot parse,
    and a caller reads it as the whole of what this daemon serves. Folding the
    skipped ids into it would give them the ``register`` remedy that cannot
    work; omitting them entirely would leave a user comparing this message
    against their own registry file with a project missing from both the answer
    and the explanation. So they are named beside it, with their own command.
    """
    registry = _write_registry(data_dir, REGISTRY_WITH_BROKEN_ENTRIES)

    message = await _failing(registry, tool, projectId="typo", **PROJECT_SCOPED_TOOLS[tool])

    assert "Run `theurian project register`" in message
    assert f"Registered: {READABLE_ID}." in message, (
        "the unreadable ids must not be listed as projects this daemon serves"
    )
    assert (
        f"Present but unreadable, and served by nothing until removed with "
        f"`theurian project unregister <id>`: {', '.join(BROKEN_IDS)}."
    ) in message, "the skipped ids are named, in a stable order, with their own command"


# -- The remedy the SDK drops ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("project.list", {}),
        ("knowledge.search", {"projectId": READABLE_ID, "query": "signed token"}),
    ],
    ids=["registry-snapshot", "resolve"],
)
async def test_a_registry_that_is_not_json_reaches_the_client_with_its_cure(
    data_dir: Path, tool: str, arguments: dict[str, Any]
) -> None:
    """``ProjectError`` carries its remedy on an attribute the wire has no room for.

    The SDK re-raises anything escaping a tool as
    ``ToolError(f"Error executing tool {name}: {e}")`` -- ``str(exc)`` survives
    and ``exc.remedy`` does not. A registry file that is not JSON therefore
    reached every agent as an error naming no way out, while
    ``theurian project list`` printed the cure for the same byte of the same
    file. The message is the only field there is, so the remedy is folded into
    it, and that folding is what regresses silently without this test.

    Both call sites are covered: ``project.list`` reads the file through
    ``_registry_snapshot`` and every project-scoped tool through ``_resolve``,
    and each catches ``ProjectError`` separately.
    """
    registry = _write_registry(data_dir, "{not json at all")

    message = await _failing(registry, tool, **arguments)

    assert "cannot be read as JSON" in message, "the failure itself still has to be stated"
    assert "re-register each project with `theurian project register`" in message, (
        "the remedy is on a separate attribute and is dropped unless it is folded in"
    )


# -- One registry, one answer ------------------------------------------------


@pytest.mark.asyncio
async def test_the_daemon_and_the_cli_report_the_same_unreadable_set(data_dir: Path) -> None:
    """Two surfaces read the same file with the same two methods, so they must agree.

    This is the cross-surface half of the closure argument for unreadable
    entries: the ids are published, deliberately, by everything that can publish
    them, because an id is not another project's content (SEC-13) and a remedy
    naming an id no surface prints is untypable. An agent that asked the daemon
    and a user who ran the CLI comparing notes on the same machine must not get
    different answers -- and a change to one surface is exactly how they would.

    The expected value is spelled out rather than only compared, because two
    surfaces that both regressed to ``[]`` would agree perfectly.
    """
    registry = _write_registry(data_dir, REGISTRY_WITH_BROKEN_ENTRIES)

    served = await _call(registry, "project.list")
    listed = _cli("project", "list")

    assert served["unreadable"] == list(BROKEN_IDS)
    assert listed["unreadable"] == list(BROKEN_IDS)


# -- A registry the operating system will not answer for (#1042) ------------
#
# CPython 3.14's `Path.exists()` answers `False` for every `OSError`, so before
# `ProjectRegistry._raw_entries` asked `theurian.security.existence` these read
# as an empty registry: `project register` crashed writing into it, `project
# list` published `count: 0` at exit 0, and `knowledge.search` said "not
# registered" (measured on 3.14 at d162aead). A link loop read the same way on
# 3.13 too, whose `Path.exists()` swallowed `ELOOP`, and `register` then wrote a
# fresh registry over the link.


class Unanswerable(NamedTuple):
    directory: Path
    refusal: int


@pytest.fixture(
    params=[
        "over-long",
        pytest.param(
            "parent-unreadable",
            marks=pytest.mark.skipif(
                _CANNOT_BE_REFUSED_BY_A_MODE, reason="POSIX permission bits, and not as root"
            ),
        ),
        "link-loop",
    ]
)
def unanswerable(
    request: pytest.FixtureRequest, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Unanswerable]:
    """``THEURIAN_DATA_DIR`` whose registry stat raises the plant's ``refusal``."""
    locked = None
    if request.param == "over-long":
        directory, refusal = data_dir.parent / ("x" * 300), errno.ENAMETOOLONG
    elif request.param == "link-loop":
        directory, refusal = data_dir, errno.ELOOP
        directory.mkdir()
        (directory / "projects.json").symlink_to("projects.json")
    else:
        locked = data_dir.parent / "locked"
        locked.mkdir()
        directory, refusal = locked / "datadir", errno.EACCES
    monkeypatch.setenv("THEURIAN_DATA_DIR", str(directory))
    if locked is not None:
        locked.chmod(0o000)
    try:
        with pytest.raises(OSError) as raised:
            (directory / "projects.json").stat()
        assert raised.value.errno == refusal, "the plant does not refuse the stat it is for"
        yield Unanswerable(directory, refusal)
    finally:
        if locked is not None:
            locked.chmod(0o700)


def _refused(*args: str) -> dict[str, Any]:
    """Exit 1, a clean stdout, and one JSON document on stderr.

    ``catch_exceptions=False`` makes an escaping exception -- the traceback the
    real CLI would print -- fail the test instead of resting on
    ``result.exception``.
    """
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert result.exit_code == 1, result.stdout + (result.stderr or "")
    assert result.stdout == "", f"a refusal published a payload: {result.stdout}"
    envelope: dict[str, Any] = json.loads(result.stderr or "")
    return envelope


def test_project_register_refuses_a_registry_the_os_will_not_answer_for(
    unanswerable: Unanswerable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repository, check=True)  # noqa: S607
    monkeypatch.chdir(repository)

    envelope = _refused("project", "register")

    assert "projects.json" in envelope["error"]
    assert os.strerror(unanswerable.refusal) in envelope["error"]
    assert envelope.get("remedy"), "the refusal carries no cure"


def test_project_list_refuses_rather_than_counting_zero(unanswerable: Unanswerable) -> None:
    envelope = _refused("project", "list")

    assert "projects.json" in envelope["error"]
    assert os.strerror(unanswerable.refusal) in envelope["error"]
    assert envelope.get("remedy"), "the refusal carries no cure"


@pytest.mark.asyncio
async def test_search_over_a_registry_the_os_will_not_answer_for_does_not_say_not_registered(
    unanswerable: Unanswerable,
) -> None:
    registry = ProjectRegistry.default(unanswerable.directory)

    message = await _failing(
        registry, "knowledge.search", projectId=READABLE_ID, query="signed token"
    )

    assert "is not registered" not in message, "a registry nobody could read is not empty"
    assert "projects.json cannot be opened" in message
    assert os.strerror(unanswerable.refusal) in message
