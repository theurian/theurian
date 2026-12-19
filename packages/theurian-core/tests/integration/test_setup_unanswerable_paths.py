"""A path the OS will not answer about is not an absent one (#1042 1d-4).

CPython 3.14's ``Path.is_file``/``is_dir``/``exists``/``is_symlink`` answer ``False`` for
every ``OSError`` (3.13 re-raised all but ``ENOENT``, ``ENOTDIR``, ``EBADF`` and ``ELOOP``),
so a refused ``stat`` read as ``MISSING``, the status setup acts on.
The env file adds the link, pipe and directory cases. A new file because
``test_setup_env_file.py`` is over 800 lines. Mode-based cases skip as root.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from setup_migrations import checked_by_the_loader, state_hash_from_the_loader

from theurian.application import setup_steps
from theurian.application.project_service import ProjectPaths, render_gitignore_block
from theurian.application.setup_context import SetupContext
from theurian.application.setup_service import SetupRequest, SetupService
from theurian.domain.errors import SecurityError
from theurian.domain.setup import SetupState, SetupStep, StepId, StepOutcome, StepStatus
from theurian.infrastructure.secrets.file_store import TOKEN_KEY, FileSecretStore
from theurian.security.env_file import contains_current_block, env_file_contents

sys.path.append(str(Path(__file__).parent))
from test_setup_partial_failure import _context

pytestmark = pytest.mark.integration

_CANNOT_BE_REFUSED_BY_A_MODE = sys.platform == "win32" or os.geteuid() == 0
_REAL_STAT, _REAL_LSTAT = os.stat, os.lstat
_USER_LINE = "export MY_OWN_VAR=keep-me\n"
_CURE_WORDS = ("ls -ld", "`theurian setup`")


def _ctx(base: Path, *, data_dir: Path | None = None, root: Path | None = None) -> SetupContext:
    """The shared context, with the real checker ``initial-index`` needs."""
    extra: dict[str, Any] = {}
    if data_dir is not None:
        extra = {"data_dir": data_dir, "secrets": FileSecretStore(data_dir)}
    return _context(base, project_root=root, check_migrations=checked_by_the_loader, **extra)


def _probe(context: SetupContext, step_id: StepId) -> SetupStep:
    step = next(s for s in setup_steps.STEPS if s.step_id is step_id)
    return SetupService(context, steps=(step,)).plan().steps[0]


def _private_data_dir(base: Path, *, token: bool = True) -> Path:
    data = base / "home" / ".theurian"
    (data / "auth").mkdir(parents=True, mode=0o700)
    data.chmod(0o700)
    (data / "auth").chmod(0o700)
    if token:
        (data / "auth" / TOKEN_KEY).write_text("t" * 64)
        (data / "auth" / TOKEN_KEY).chmod(0o600)
    return data


def _repository(base: Path) -> Path:
    root = base / "repo"
    for name in ("migrations", "knowledge", "state"):
        (root / ".theurian" / name).mkdir(parents=True)
    (root / ".gitignore").write_text(render_gitignore_block(), newline="")
    return root


def _lock(stack: ExitStack, path: Path) -> None:
    mode = _REAL_STAT(path).st_mode & 0o777
    path.chmod(0o000)
    stack.callback(path.chmod, mode)


def _fail_stat_of(monkeypatch: pytest.MonkeyPatch, target: Path, fail: str) -> None:
    """``EIO`` for exactly ``target``: ``stat`` (following) only, ``both``, or ``lstat`` only."""
    wanted = os.fspath(target)

    def eio() -> OSError:
        return OSError(errno.EIO, "Input/output error (injected)", wanted)

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        follow = kwargs.get("follow_symlinks", True)
        if os.fspath(path) == wanted and (fail == "both" or follow == (fail == "stat")):
            raise eio()
        return _REAL_STAT(path, *args, **kwargs)

    def fake_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path) == wanted and fail != "stat":
            raise eio()
        return _REAL_LSTAT(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "lstat", fake_lstat)


def _plant(
    step_id: StepId, fault: str, base: Path, stack: ExitStack, monkeypatch: pytest.MonkeyPatch
) -> SetupContext:
    """``loop`` self-links an ancestor (the leaf itself for ``project-layout``).

    ``unsearchable`` is chmod 000 on the parent.
    """
    root, home, data = _repository(base), base / "home", _private_data_dir(base)
    state_hash = state_hash_from_the_loader(root)
    assert state_hash is not None
    database = ProjectPaths.of(root).database_for(state_hash)
    database.write_bytes(b"")
    state, auth = database.parent, data / "auth"
    # step: (dir to lock, EIO path, path to self-link, file to move away)
    plan = {
        StepId.DATA_DIRECTORY: (home, data, home / "loop", None),
        StepId.ENV_REFERENCE: (data, data / "env", home / "loop", None),
        StepId.TOKEN: (auth, auth / TOKEN_KEY, auth, auth / TOKEN_KEY),
        StepId.TOKEN_STORAGE: (auth, auth / TOKEN_KEY, auth, auth / TOKEN_KEY),
        StepId.PROJECT_LAYOUT: (root / ".theurian", state, state, database),
        StepId.GITIGNORE: (root, root / ".gitignore", base / "loop", None),
        StepId.INITIAL_INDEX: (state, database, state, database),
    }
    lock, subject, loop, inside = plan[step_id]
    context = _ctx(base, root=root)
    if fault == "unsearchable":
        _lock(stack, lock)
    elif fault == "eio":
        _fail_stat_of(monkeypatch, subject, "both")
    else:
        if inside is not None:
            inside.unlink()
            loop.rmdir()
        loop.symlink_to(loop)
        if loop == home / "loop":
            context = _ctx(base, data_dir=loop / ".theurian", root=root)
        elif loop == base / "loop":
            context = _ctx(base, root=loop / "repo")
    return context


@pytest.mark.parametrize("fault", ("loop", "unsearchable", "eio"))
@pytest.mark.parametrize(
    "step_name",
    (  # noqa: SIM905
        "data-directory token token-storage env-reference project-layout gitignore initial-index"
    ).split(),
)
def test_a_setup_path_the_os_will_not_stat_is_not_reported_absent(
    step_name: str, fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MISSING is the status setup acts on."""
    step_id = StepId(step_name)
    if fault == "unsearchable" and _CANNOT_BE_REFUSED_BY_A_MODE:
        pytest.skip("chmod denies nothing to root")
    with ExitStack() as stack:
        context = _plant(step_id, fault, tmp_path, stack, monkeypatch)

        got = _probe(context, step_id)

    assert got.status is StepStatus.CONFLICTING, f"{step_id.value}/{fault}: {got.summary!r}"
    assert got.summary == f"Could not check {step_id.value}."


@pytest.mark.parametrize("step_id", [StepId.TOKEN, StepId.TOKEN_STORAGE, StepId.GITIGNORE])
def test_an_lstat_failure_never_reads_through_a_planted_link(
    step_id: StepId, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ``lstat`` read as "not a link": ``satisfied`` about the target's bytes."""
    if step_id is StepId.GITIGNORE:
        root = _repository(tmp_path)
        link, target = root / ".gitignore", tmp_path / "elsewhere-gitignore"
        target.write_text(render_gitignore_block(), newline="")
        link.unlink()
        context = _ctx(tmp_path, root=root)
    else:
        link, target = _private_data_dir(tmp_path, token=False) / "auth" / TOKEN_KEY, tmp_path / "x"
        target.write_text("a" * 64)
        target.chmod(0o600)
        context = _ctx(tmp_path)
    link.symlink_to(target)
    _fail_stat_of(monkeypatch, link, "lstat")

    got = _probe(context, step_id)

    assert got.status is StepStatus.CONFLICTING, f"{step_id.value}: {got.summary!r}"
    assert got.summary == f"Could not check {step_id.value}."


def test_apply_env_reference_keeps_the_users_lines_when_only_the_following_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured at b33aa611: on 3.14 the file became the block alone (``O_TRUNC``).

    On 3.13 the apply raised.
    """
    _private_data_dir(tmp_path)
    context = _ctx(tmp_path)
    context.env_file.write_text(_USER_LINE)
    _fail_stat_of(monkeypatch, context.env_file, "stat")

    setup_steps.apply_env_reference(context)

    written = context.env_file.read_text()
    assert contains_current_block(written, context.data_dir), (
        "the apply returned and wrote its block"
    )
    assert _USER_LINE in written, "a line outside the block is not the apply's"


def test_apply_env_reference_raises_and_leaves_the_file_when_lstat_and_stat_both_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_data_dir(tmp_path)
    context = _ctx(tmp_path)
    context.env_file.write_text(_USER_LINE)
    _fail_stat_of(monkeypatch, context.env_file, "both")

    with pytest.raises(OSError):
        setup_steps.apply_env_reference(context)

    assert context.env_file.read_bytes() == _USER_LINE.encode()


def _assert_refused_by_the_probe(probed: SetupStep, path: Path, described: str) -> None:
    assert probed.status is StepStatus.CONFLICTING, probed.summary
    assert probed.summary == f"{path} is {described}, not the env file Theurian writes."
    assert all(word in (probed.detail or "") for word in _CURE_WORDS), probed.detail


def _state_of(path: Path) -> object:
    """What a target holds: bytes, a listing, a link's text, or its absence."""
    try:
        mode = _REAL_LSTAT(path).st_mode
    except FileNotFoundError:
        return "absent"
    if stat.S_ISLNK(mode):
        return str(path.readlink())
    if stat.S_ISFIFO(mode):
        return "fifo"
    return sorted(p.name for p in path.iterdir()) if stat.S_ISDIR(mode) else path.read_bytes()


_LINK_SHAPES = (  # noqa: SIM905
    "to-the-current-block to-a-user-file dangling to-a-fifo to-a-directory "
    "self-referential into-an-unsearchable-directory"
).split()


def _the_env_link(shape: str, base: Path, data: Path) -> tuple[Path, Path]:
    """Plant ``shape`` at ``<data_dir>/env``; return the link and the target that must not move."""
    outside, link = base / "outside", data / "env"
    outside.mkdir()
    target = outside / "env"
    if shape == "into-an-unsearchable-directory":
        (outside / "hidden").mkdir()
        target = outside / "hidden" / "env"
    if shape == "to-the-current-block":
        target.write_text(env_file_contents(data))
    elif shape in ("to-a-user-file", "into-an-unsearchable-directory"):
        target.write_text(_USER_LINE)
    elif shape == "to-a-fifo":
        os.mkfifo(target)
    elif shape == "to-a-directory":
        target.mkdir()
    elif shape == "self-referential":
        target = link
    link.symlink_to(target)
    return link, target


@pytest.mark.parametrize("shape", _LINK_SHAPES)
def test_a_link_at_the_env_file_is_refused_by_the_probe_and_the_apply(
    shape: str, tmp_path: Path
) -> None:
    """The probe once read through the link; both sides now refuse it with the cure."""
    if shape == "into-an-unsearchable-directory" and _CANNOT_BE_REFUSED_BY_A_MODE:
        pytest.skip("chmod denies nothing to root")
    data = _private_data_dir(tmp_path)
    context = _ctx(tmp_path)
    with ExitStack() as stack:
        link, target = _the_env_link(shape, tmp_path, data)
        before, link_before = _state_of(target), _REAL_LSTAT(link)
        if shape == "into-an-unsearchable-directory":
            _lock(stack, target.parent)

        _assert_refused_by_the_probe(_probe(context, StepId.ENV_REFERENCE), link, "a symbolic link")
        with pytest.raises(SecurityError) as applied:
            setup_steps.apply_env_reference(context)

    assert "is a symbolic link" in str(applied.value)
    assert all(word in str(applied.value) for word in _CURE_WORDS), str(applied.value)
    assert _state_of(target) == before, "the link's target is exactly what it was"
    after = _REAL_LSTAT(link)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        link_before.st_ino,
        link_before.st_size,
        link_before.st_mtime_ns,
    ), "and the link itself did not move"


@pytest.mark.parametrize(
    ("plant", "described"),
    [
        pytest.param(os.mkfifo, "a named pipe (FIFO)", id="fifo"),
        pytest.param(Path.mkdir, "a directory", id="directory"),
    ],
)
def test_a_pipe_or_directory_at_the_env_file_is_named_not_reported_absent(
    plant: Any, described: str, tmp_path: Path
) -> None:
    """Measured: the apply said ``Errno 6 Device not configured`` and ``Is a directory: <fd>``."""
    _private_data_dir(tmp_path)
    context = _ctx(tmp_path)
    plant(context.env_file)

    _assert_refused_by_the_probe(_probe(context, StepId.ENV_REFERENCE), context.env_file, described)
    with pytest.raises(SecurityError) as applied:
        setup_steps.apply_env_reference(context)

    message = str(applied.value)
    assert f"is {described}" in message
    assert all(word in message for word in _CURE_WORDS), message
    assert "Device not configured" not in message
    assert "Errno" not in message


def test_approving_conflicts_does_not_write_through_a_link_at_the_env_file(tmp_path: Path) -> None:
    """WatchDog 2026-12-19: the approve path's env arm, no write through a link."""
    data = _private_data_dir(tmp_path, token=False)
    context = _ctx(tmp_path)
    link, target = _the_env_link("to-a-user-file", tmp_path, data)
    before, link_before = _state_of(target), _REAL_LSTAT(link)

    report = SetupService(context).run(SetupRequest(approve_conflicts=True))

    env, token = report.step(StepId.ENV_REFERENCE), report.step(StepId.TOKEN)
    assert report.state is SetupState.DEGRADED
    assert env is not None and env.status is StepStatus.CONFLICTING
    assert env.outcome is StepOutcome.UNCHANGED
    assert token is not None and token.outcome is StepOutcome.CHANGED, "the other steps applied"
    assert _state_of(target) == before
    assert _REAL_LSTAT(link) == link_before
