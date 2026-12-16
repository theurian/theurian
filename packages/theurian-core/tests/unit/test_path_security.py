"""Path containment and input limits (SEC-7, SEC-8, T-4, T-5).

Migration files come from a repository, and a repository can be written by
anyone. These are the tests that decide whether a crafted `contentFile` can read
``~/.ssh/id_ed25519``.
"""

from __future__ import annotations

import ast
import errno
import os
import pathlib
import socket
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Final, NamedTuple

import pytest
from hang_guard import CAN_INTERRUPT_A_HANG, fails_rather_than_hanging

from theurian.domain.errors import (
    InputTooLargeError,
    IrregularSourceFileError,
    PathDepthExceededError,
    PathEscapeError,
    SecurityError,
)
from theurian.security import paths as paths_module
from theurian.security.paths import (
    MAX_PATH_DEPTH,
    MAX_SOURCE_FILE_BYTES,
    MAX_SYMLINK_HOPS,
    _anchors,
    assert_no_symlink_escape,
    ensure_private_mode,
    is_world_accessible,
    read_source_file,
    resolve_within_root,
    unbounded_shape,
)

#: A FIFO is the shape that blocks, and interrupting the block is what lets a
#: missing guard fail rather than stall the suite (``hang_guard``). Both halves
#: are POSIX, so they are one skip condition rather than two.
_CAN_MAKE_A_BLOCKING_FILE = hasattr(os, "mkfifo") and CAN_INTERRUPT_A_HANG


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    """A project root with a file inside and a secret alongside but outside."""
    root = tmp_path / "repo"
    (root / ".theurian" / "knowledge").mkdir(parents=True)
    (root / ".theurian" / "knowledge" / "auth.md").write_text("# Auth policy\n")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "id_ed25519").write_text("PRIVATE KEY MATERIAL")
    return root


# -- Normal operation ------------------------------------------------------


def test_relative_path_inside_root_resolves(project_root: Path) -> None:
    resolved = resolve_within_root(project_root, ".theurian/knowledge/auth.md")
    assert resolved.read_text() == "# Auth policy\n"


def test_not_yet_existing_path_resolves(project_root: Path) -> None:
    """Migrations reference files that a later operation will create."""
    resolved = resolve_within_root(project_root, ".theurian/knowledge/new.md")
    assert resolved.parent.exists()
    assert not resolved.exists()


def test_dot_dot_that_stays_inside_is_allowed(project_root: Path) -> None:
    """`contentFile` is written relative to the migration file, so a leading
    `..` is the normal case rather than an attack."""
    resolved = resolve_within_root(project_root, ".theurian/migrations/../knowledge/auth.md")
    assert resolved == (project_root / ".theurian/knowledge/auth.md").resolve()


# -- T-4: traversal --------------------------------------------------------


@pytest.mark.parametrize(
    "attack",
    [
        "../outside/id_ed25519",
        "../../etc/passwd",
        ".theurian/../../outside/id_ed25519",
        ".theurian/knowledge/../../../outside/id_ed25519",
        "./../../outside/id_ed25519",
    ],
)
def test_traversal_above_root_is_refused(project_root: Path, attack: str) -> None:
    with pytest.raises(PathEscapeError):
        resolve_within_root(project_root, attack)


@pytest.mark.parametrize("attack", ["/etc/passwd", "/var/root/.ssh/id_rsa"])
def test_absolute_paths_are_refused(project_root: Path, attack: str) -> None:
    with pytest.raises(PathEscapeError):
        resolve_within_root(project_root, attack)


def test_excessive_depth_is_refused(project_root: Path) -> None:
    with pytest.raises(PathEscapeError):
        resolve_within_root(project_root, "/".join(["a"] * 40))


#: The marker every attack string below carries. Distinctive enough that its
#: presence anywhere in a refusal is unambiguous, and it is the same name the
#: fixture's out-of-tree secret uses.
_ECHO_MARKER = "id_ed25519"

_NEEDS_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks need privileges on Windows"
)


def _link_that_leaves_the_root(project_root: Path) -> None:
    """The fixture the symlink-shaped attacks below need."""
    link = project_root / ".theurian" / "knowledge" / f"{_ECHO_MARKER}.md"
    if not link.is_symlink():
        link.symlink_to(project_root.parent / "outside" / _ECHO_MARKER)


#: The leaf the chain below reaches, carrying `_ECHO_MARKER` because the echo
#: sweep needs the marker in the *requested* string. A distinct name from
#: `_link_that_leaves_the_root`'s: that entry is a link pointing outside, and
#: reusing it would let `resolve_within_root` refuse first and pass the test
#: without the walk ever running.
_CHAIN_LEAF = f"auth-{_ECHO_MARKER}.md"


def _chain_that_leaves_the_root_and_comes_back(project_root: Path) -> str:
    """Issue #288's chain, and the relative path that requests its leaf.

    ``knowledge/hop`` leaves the root; ``outside/back`` lands back inside it. The
    request therefore *resolves* to a file in ``knowledge/`` -- which is why
    ``resolve_within_root`` allows it and why the escape has to be caught by
    walking the components the caller named.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / _CHAIN_LEAF).write_text("# Auth policy\n")

    outside = project_root.parent / "outside"
    hop = knowledge / "hop"
    if not hop.is_symlink():
        hop.symlink_to(outside, target_is_directory=True)
    back = outside / "back"
    if not back.is_symlink():
        back.symlink_to(knowledge, target_is_directory=True)

    return f".theurian/knowledge/hop/back/{_CHAIN_LEAF}"


def _read_through_the_chain_that_comes_back(project_root: Path) -> object:
    """The in-loop refusal, driven through ``read_source_file``.

    Driven through the real caller rather than by calling the guard directly:
    the guard was reachable in isolation for its whole first life and dead at
    every call site, so a driver that skips the caller proves the wrong thing.
    """
    return read_source_file(project_root, _chain_that_leaves_the_root_and_comes_back(project_root))


def _folded_chain_that_leaves_the_root(project_root: Path) -> str:
    """The same traversal as above, folded into a **single** component.

    ``hop2``'s own target is ``outside/back``, so one component's chain leaves
    the root and returns. A walk that expands a component with ``resolve()``
    cannot see it: resolution reports only where the chain ended, which is
    inside. This is round 1's R1-A, mechanism (i).
    """
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / _CHAIN_LEAF).write_text("# Auth policy\n")

    outside = project_root.parent / "outside"
    back = outside / "back"
    if not back.is_symlink():
        back.symlink_to(knowledge, target_is_directory=True)
    folded = knowledge / "hop2"
    if not folded.is_symlink():
        folded.symlink_to(back, target_is_directory=True)

    return f".theurian/knowledge/hop2/{_CHAIN_LEAF}"


def _read_through_a_folded_chain(project_root: Path) -> object:
    return read_source_file(project_root, _folded_chain_that_leaves_the_root(project_root))


def _read_through_an_unanchored_absolute_target(project_root: Path) -> object:
    """A link whose absolute target names no known spelling of root or base.

    The target has to come back **inside** the root, or ``resolve_within_root``
    refuses on the destination first and the admission arm is never reached --
    measured on the first version of this driver, which pointed straight at the
    out-of-tree secret and never exercised the branch it exists to drive.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    outside = project_root.parent / "outside"
    returning = outside / "back"
    if not returning.is_symlink():
        returning.symlink_to(knowledge, target_is_directory=True)
    link = knowledge / f"unanchored-{_ECHO_MARKER}.md"
    if not link.is_symlink():
        link.symlink_to(f"{returning}/auth.md")
    return read_source_file(project_root, f".theurian/knowledge/unanchored-{_ECHO_MARKER}.md")


def _read_through_more_links_than_the_budget(project_root: Path) -> object:
    """A chain longer than :data:`MAX_SYMLINK_HOPS`, every link inside the root.

    Nothing here escapes, so this drives the budget and only the budget: what
    would otherwise happen is an unbounded walk over an input the caller chose.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / _CHAIN_LEAF).write_text("# Auth policy\n")

    target = knowledge / _CHAIN_LEAF
    for index in range(MAX_SYMLINK_HOPS + 1):
        link = knowledge / f"chain{index}-{_ECHO_MARKER}.md"
        if not link.is_symlink():
            link.symlink_to(target)
        target = link

    return read_source_file(project_root, f".theurian/knowledge/{target.name}")


def _read_a_fifo_named_like_the_secret(project_root: Path) -> object:
    """The one refusal that fires *after* containment has been proved.

    Its caller string is written unnormalized on purpose: every branch above
    refuses before the path is resolved, so what a raise site holds is the
    caller's own text -- `.theurian/knowledge/../knowledge/...`, not the
    resolved form -- and echoing it hands back both the marker and the traversal
    the caller wrote.

    The filename is *not* `_link_that_leaves_the_root`'s: that entry is a
    symlink pointing outside, so reusing the name would refuse this call as an
    escape and pass this test without ever reaching the branch it exists to
    drive (measured, on the first attempt at this fixture).
    """
    relative = f".theurian/knowledge/../knowledge/pipe-{_ECHO_MARKER}.md"
    fifo = project_root / ".theurian" / "knowledge" / f"pipe-{_ECHO_MARKER}.md"
    if not fifo.exists():
        os.mkfifo(fifo)
    with fails_rather_than_hanging(5, waiting_for="read_source_file on a FIFO"):
        return read_source_file(project_root, relative)


def _read_a_file_past_the_size_cap(project_root: Path) -> object:
    """The size branch, driven without writing 8 MiB.

    ``truncate`` sets ``st_size`` without allocating content, and ``st_size`` is
    exactly what the cap reads -- so this refusal fires, as it does in
    production, before a byte is read. Its filename avoids
    `_link_that_leaves_the_root`'s for the reason recorded above, and here the
    collision would have been worse than a false pass: opening that name for
    writing follows the link and truncates the out-of-tree secret itself.
    """
    big = project_root / ".theurian" / "knowledge" / f"big-{_ECHO_MARKER}.md"
    with big.open("wb") as handle:
        handle.truncate(MAX_SOURCE_FILE_BYTES + 1)
    return read_source_file(project_root, f".theurian/knowledge/big-{_ECHO_MARKER}.md")


#: One entry per *reachable* raise site in ``security/paths.py``, each driven
#: with a path carrying `_ECHO_MARKER`. The module raises in ten places, across
#: four functions:
#:
#: * ``resolve_within_root`` -- three: absolute, past the depth cap, resolves
#:   outside.
#: * ``assert_no_symlink_escape`` -- two: the walk left the root having been
#:   inside it, and the walk ended outside a root it never entered. The second is
#:   driven directly, because it needs a ``base`` outside the ``root``, which is
#:   ``_destination_of``'s shape and not ``read_source_file``'s.
#: * ``_expand`` -- two: more links than :data:`MAX_SYMLINK_HOPS`, and a link the
#:   walk could not read.
#: * ``read_source_file`` -- three: the irregular-shape refusal and the size cap
#:   twice. These fire *after* containment holds, and so are the ones whose
#:   caller string is still unnormalized when they raise.
#:
#: The population is every raise site in the module, not the escape family:
#: keying it on which *error type* carries a path would have let a branch join
#: the module by carrying one, which is exactly how the FIFO refusal (#215)
#: entered echoing its caller's path while this list still read as complete.
#:
#: Two raise sites are deliberately absent, and this list is not a claim to cover
#: them. Both are races a single-threaded driver cannot arrange:
#: ``read_source_file``'s post-read size re-check needs the file to grow between
#: the ``stat`` and the ``read``, and ``_expand``'s unreadable-link branch needs
#: the link to stop being readable between the ``is_symlink`` that saw it and the
#: ``readlink`` that reads it. Each is pinned by its own test instead, named in
#: its row.
#:
#: **The walk's own branches were absent here twice, for two different wrong
#: reasons, and both are worth keeping written down.** First, on the reasoning
#: that the loop walked ``target.resolve().relative_to(root)`` -- correct, and it
#: described a guard that could never fire, because issue #288 had left the
#: function dead at both call sites. Then, once it walked the requested
#: components, on the assumption that one driver stood for the class: round 1
#: measured five of six spellings of the same traversal still passing, because
#: each component was resolved whole and the ``..`` arm was not checked at all.
#: The ids below now separate the shapes that separate the mechanisms.
#:
#: **The enumeration above is a claim about the shipped module, and it is checked
#: rather than maintained**: :data:`_RAISE_SITES` restates it as data, and the
#: two tests below hold it against ``paths.py``'s own ``raise`` statements and
#: against this list's ids. Editing either without the other goes red.
_ECHO_ATTACKS = [
    pytest.param(
        lambda root: read_source_file(root, f"../outside/{_ECHO_MARKER}"),
        id="dotdot-climbs-above-the-root",
    ),
    pytest.param(
        lambda root: read_source_file(root, f"/etc/{_ECHO_MARKER}"),
        id="absolute-path",
    ),
    pytest.param(
        lambda root: read_source_file(root, "/".join(["deep"] * 40) + f"/{_ECHO_MARKER}"),
        id="past-the-depth-limit",
    ),
    pytest.param(
        lambda root: read_source_file(root, f".theurian/knowledge/{_ECHO_MARKER}.md"),
        id="symlink-target-leaves-the-root",
        marks=_NEEDS_SYMLINKS,
    ),
    pytest.param(
        lambda root: assert_no_symlink_escape(
            root, base=root, requested=f"../outside/{_ECHO_MARKER}"
        ),
        id="a-dotdot-that-climbs-out-after-entering",
    ),
    pytest.param(
        lambda root: assert_no_symlink_escape(
            root / ".theurian" / "knowledge",
            base=root / ".theurian" / "migrations",
            requested=f"{_ECHO_MARKER}.md",
        ),
        id="a-walk-from-an-outside-base-that-never-enters",
    ),
    pytest.param(
        _read_through_the_chain_that_comes_back,
        id="an-intermediate-link-leaves-the-root",
        marks=_NEEDS_SYMLINKS,
    ),
    pytest.param(
        _read_through_a_folded_chain,
        id="a-single-component-whose-own-chain-leaves",
        marks=_NEEDS_SYMLINKS,
    ),
    pytest.param(
        _read_through_more_links_than_the_budget,
        id="a-chain-past-the-hop-budget",
        marks=_NEEDS_SYMLINKS,
    ),
    pytest.param(
        _read_through_an_unanchored_absolute_target,
        id="an-unanchored-absolute-link-target",
        marks=_NEEDS_SYMLINKS,
    ),
    pytest.param(
        _read_a_fifo_named_like_the_secret,
        id="a-file-whose-size-bounds-nothing",
        marks=pytest.mark.skipif(
            not _CAN_MAKE_A_BLOCKING_FILE, reason="needs os.mkfifo and an interruptible timer"
        ),
    ),
    pytest.param(_read_a_file_past_the_size_cap, id="past-the-size-cap"),
]


@pytest.mark.parametrize("attack", _ECHO_ATTACKS)
def test_no_reachable_refusal_branch_echoes_the_attacker_supplied_path(
    project_root: Path, attack: Callable[[Path], object]
) -> None:
    """Reflecting attacker-controlled text into a message is its own problem.

    Parametrized over every reachable raise site rather than one of them: a
    single-case version of this test let a change adding the offending path to
    the absolute-path and depth branches pass. The remedy is checked alongside
    the message (issue #233) -- it is the second half of the same user-facing
    payload, `_fail` prints both, so a remedy naming the path would defeat this
    guard while the message still passed it.

    Caught as `SecurityError` rather than `PathEscapeError`: the invariant is
    about the module's refusals, not about one family of them, and the branch
    that broke it (#215's irregular-shape refusal) was the first one here that
    is not an escape at all. What each branch publishes is pinned separately,
    below and in the per-shape tests further down.
    """
    _link_that_leaves_the_root(project_root)

    with pytest.raises(SecurityError) as exc:
        attack(project_root)

    assert _ECHO_MARKER not in str(exc.value)
    assert _ECHO_MARKER not in exc.value.remedy


# -- The echo population, read off the module rather than remembered ----------
#
# `_ECHO_ATTACKS`'s own comment says the population is "every raise site in the
# module", and that sentence was enforced by nothing: it is a claim about the
# shipped source, kept in a list a reader has to re-derive by hand. The FIFO
# refusal (#215) entered this module echoing its caller's path while the list
# still read as complete, which is what a count in prose always eventually does.
#
# So the list is checked against the module. The scan reads names, exactly as
# `tests/unit/test_gate_call_sites.py` does: a refusal raised through a helper,
# or a `raise` built by a factory, would not be seen. It is a floor on the
# review a new raise site gets, not a proof that one cannot slip past.

#: The shipped module the sweep above is a claim about, resolved through the
#: imported package so the file scanned is the file the suite ran.
_PATHS_SOURCE: Final = pathlib.Path(paths_module.__file__)


class _RaiseSite(NamedTuple):
    """One ``raise`` statement in ``security/paths.py``, and what reaches it.

    ``role`` distinguishes the two pairs that share a ``(function, error)`` key
    -- ``resolve_within_root`` raises :class:`PathEscapeError` twice and
    ``read_source_file`` raises :class:`InputTooLargeError` twice -- so the table
    stays readable without keying on a line number, which the next edit rots.
    """

    function: str
    error: str
    role: str
    driven_by: tuple[str, ...]
    unreachable_because: str


#: Every ``raise`` in ``security/paths.py``, each tied to the ``_ECHO_ATTACKS``
#: ids that drive it or given the reason no driver can.
#:
#: Two ids point at one site on purpose: a ``..`` that climbs out and a symlink
#: whose target leaves the root are different attacks that meet the same
#: ``is_relative_to`` refusal, because ``resolve()`` has already followed the
#: link by then.
_RAISE_SITES: Final = (
    _RaiseSite(
        function="resolve_within_root",
        error="PathEscapeError",
        role="the candidate is absolute",
        driven_by=("absolute-path",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="resolve_within_root",
        error="PathDepthExceededError",
        role="the candidate nests past MAX_PATH_DEPTH",
        driven_by=("past-the-depth-limit",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="resolve_within_root",
        error="PathEscapeError",
        role="the resolved candidate is not under the root",
        driven_by=("dotdot-climbs-above-the-root", "symlink-target-leaves-the-root"),
        unreachable_because="",
    ),
    _RaiseSite(
        function="assert_no_symlink_escape",
        error="PathEscapeError",
        role="the walk stepped outside the root after having been inside it",
        driven_by=(
            "an-intermediate-link-leaves-the-root",
            "a-single-component-whose-own-chain-leaves",
            "a-dotdot-that-climbs-out-after-entering",
        ),
        unreachable_because="",
    ),
    _RaiseSite(
        function="assert_no_symlink_escape",
        error="PathEscapeError",
        role="the walk never entered the root and ended outside it",
        driven_by=("a-walk-from-an-outside-base-that-never-enters",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="_expand",
        error="SymlinkBudgetExceededError",
        role="the chain is longer than MAX_SYMLINK_HOPS",
        driven_by=("a-chain-past-the-hop-budget",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="_expand",
        error="UnanchoredLinkTargetError",
        role="an absolute link target is anchored at no known spelling of root or base",
        driven_by=("an-unanchored-absolute-link-target",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="_expand",
        error="UnreadableLinkError",
        role="a link the walk met could not be read",
        driven_by=(),
        unreachable_because=(
            "it needs the link to stop being readable between the `is_symlink` that "
            "saw it and the `readlink` that reads it, and both calls need the same "
            "one permission on the same one directory, so no single-threaded driver "
            "can separate them; its behaviour is pinned instead by "
            "test_a_link_that_cannot_be_read_is_refused_rather_than_stepped_over, "
            "which substitutes the failure at Path.readlink"
        ),
    ),
    _RaiseSite(
        function="read_source_file",
        error="IrregularSourceFileError",
        role="the file's size bounds nothing",
        driven_by=("a-file-whose-size-bounds-nothing",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="read_source_file",
        error="InputTooLargeError",
        role="st_size is already past the cap",
        driven_by=("past-the-size-cap",),
        unreachable_because="",
    ),
    _RaiseSite(
        function="read_source_file",
        error="InputTooLargeError",
        role="the file grew between the stat and the read",
        driven_by=(),
        unreachable_because=(
            "it needs the file to grow between the stat and the read, which no "
            "single-threaded driver can arrange -- and it raises the same error, from "
            "the same two constants, as the pre-read cap above it"
        ),
    ),
)


def _scoped(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[ast.AST, tuple[str, ...]]]:
    """Yield ``(node, enclosing defs)`` for every node under ``node``."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield from _scoped(child, (*scope, child.name))
        else:
            yield child, scope
            yield from _scoped(child, scope)


def _raised_name(node: ast.Raise) -> str:
    """The name of the type a ``raise`` constructs, or a label for what it is not.

    A bare ``raise`` re-raises whatever is in flight and constructs nothing, so
    it is not a refusal this module publishes; it gets its own label rather than
    being silently skipped, which would let one enter unremarked.
    """
    raised = node.exc
    if raised is None:
        return "<bare re-raise>"
    if isinstance(raised, ast.Call):
        raised = raised.func
    if isinstance(raised, ast.Name):
        return raised.id
    if isinstance(raised, ast.Attribute):
        return raised.attr
    return "<not a name>"


def _raise_sites_in(source: pathlib.Path) -> Counter[tuple[str, str]]:
    """Count the ``raise`` statements in ``source`` by ``(function, type name)``."""
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    return Counter(
        (".".join(scope) or "<module>", _raised_name(node))
        for node, scope in _scoped(tree, ())
        if isinstance(node, ast.Raise)
    )


def test_every_raise_in_the_path_module_is_one_this_file_accounts_for() -> None:
    """A new refusal must join :data:`_RAISE_SITES`, and so be triaged.

    Equality against the whole enumeration rather than a length, so it fails in
    both directions -- a raise added, and one deleted or retyped -- and names
    what it found. Landing a refusal here means deciding, in the table above,
    whether the sweep drives it or why nothing can; that decision is the review
    the FIFO refusal did not get.
    """
    found = _raise_sites_in(_PATHS_SOURCE)
    expected = Counter((site.function, site.error) for site in _RAISE_SITES)

    assert found == expected, (
        f"the raise statements in {_PATHS_SOURCE.name} no longer match the table in "
        f"this file.\n  found:    {sorted(found.items())}\n  expected: "
        f"{sorted(expected.items())}\n\n"
        f"A new one needs a `_RaiseSite` row, and that row needs either an "
        f"`_ECHO_ATTACKS` id that drives it -- proving it publishes no "
        f"attacker-supplied path -- or a stated reason no driver can reach it."
    )


def test_the_echo_sweep_drives_exactly_the_raise_sites_the_table_says_it_does() -> None:
    """The other direction: the table's ids must be the sweep's, both ways.

    Without this the table could name a driver that no longer exists, or the
    sweep could grow a case the table never claimed, and either leaves the
    enumeration asserting a coverage it does not have. Each excluded row also
    has to give a reason, because "not driven" with no argument is the state
    this whole check exists to end.
    """
    claimed = {name for site in _RAISE_SITES for name in site.driven_by}
    # `isinstance` rather than a `is not None` guard: `ParameterSet.id` is typed
    # as `str | _HiddenParam`, and the sentinel is not `None`.
    swept = {param.id for param in _ECHO_ATTACKS if isinstance(param.id, str)}

    assert claimed == swept, (
        f"the table claims {sorted(claimed)} and the sweep runs {sorted(swept)}"
    )
    for site in _RAISE_SITES:
        assert bool(site.driven_by) != bool(site.unreachable_because), (
            f"{site.function} ({site.role}) must either be driven or say why it cannot be"
        )


#: What each reachable raise site publishes. Split per branch because the depth
#: refusal is *not* an escape: a path can nest past the limit without ever
#: leaving the root, and "Path escapes the permitted root" was false for it.
_ESCAPE_MESSAGE = "Path escapes the permitted root"
_ESCAPE_REMEDY = (
    "Keep the referenced path inside the permitted root: remove any `..` that "
    "climbs above the root, remove any absolute prefix, and check whatever it "
    "traverses for a symbolic link that leaves the root, then retry."
)
_DEPTH_MESSAGE = f"Path exceeds the permitted depth limit of {MAX_PATH_DEPTH} segments"
_BUDGET_MESSAGE = f"Path traverses more than {MAX_SYMLINK_HOPS} symbolic links"
_BUDGET_REMEDY = (
    f"This path is reached through more than {MAX_SYMLINK_HOPS} symbolic links, which "
    f"is more than this check will follow. Shorten the chain -- point the link at its "
    f"destination directly -- then retry."
)
_UNANCHORED_MESSAGE = "Path reached through a link pointing outside the project"
_UNANCHORED_REMEDY = (
    "A symbolic link on this path points at an absolute path that is not inside the "
    "project as this command addresses it. Repoint that link inside the project, "
    "spelling its target from the project directory this command was given, then retry."
)
_DEPTH_REMEDY = (
    f"This path nests more than {MAX_PATH_DEPTH} path segments below the permitted "
    f"root. Shorten it -- flatten the directories it nests through -- then retry."
)


@pytest.mark.parametrize(
    ("attack", "expected_message", "expected_remedy"),
    [
        pytest.param(
            lambda root: read_source_file(root, f"../outside/{_ECHO_MARKER}"),
            _ESCAPE_MESSAGE,
            _ESCAPE_REMEDY,
            id="dotdot-climbs-above-the-root",
        ),
        pytest.param(
            lambda root: read_source_file(root, f"/etc/{_ECHO_MARKER}"),
            _ESCAPE_MESSAGE,
            _ESCAPE_REMEDY,
            id="absolute-path",
        ),
        pytest.param(
            lambda root: read_source_file(root, f".theurian/knowledge/{_ECHO_MARKER}.md"),
            _ESCAPE_MESSAGE,
            _ESCAPE_REMEDY,
            id="symlink-target-leaves-the-root",
            marks=_NEEDS_SYMLINKS,
        ),
        pytest.param(
            lambda root: assert_no_symlink_escape(
                root, base=root, requested=f"../outside/{_ECHO_MARKER}"
            ),
            _ESCAPE_MESSAGE,
            _ESCAPE_REMEDY,
            id="assert-no-symlink-escape-walk-ends-outside",
        ),
        pytest.param(
            _read_through_the_chain_that_comes_back,
            _UNANCHORED_MESSAGE,
            _UNANCHORED_REMEDY,
            id="an-intermediate-link-leaves-the-root",
            marks=_NEEDS_SYMLINKS,
        ),
        pytest.param(
            _read_through_an_unanchored_absolute_target,
            _UNANCHORED_MESSAGE,
            _UNANCHORED_REMEDY,
            id="an-unanchored-absolute-link-target",
            marks=_NEEDS_SYMLINKS,
        ),
        pytest.param(
            _read_through_more_links_than_the_budget,
            _BUDGET_MESSAGE,
            _BUDGET_REMEDY,
            id="a-chain-past-the-hop-budget",
            marks=_NEEDS_SYMLINKS,
        ),
        pytest.param(
            lambda root: read_source_file(root, "/".join(["deep"] * 40) + f"/{_ECHO_MARKER}"),
            _DEPTH_MESSAGE,
            _DEPTH_REMEDY,
            id="past-the-depth-limit",
        ),
    ],
)
def test_each_reachable_refusal_branch_carries_a_remedy_that_names_no_path(
    project_root: Path,
    attack: Callable[[Path], object],
    expected_message: str,
    expected_remedy: str,
) -> None:
    """Issue #233: `PathEscapeError` set no ``.remedy`` at all, so the CLI's
    generic fallback -- "Run this inside an initialised Theurian project" --
    was printed to users who were already inside one.

    These call sites hold no name they may safely print (the test above is
    why), so the remedy names the rule rather than a path. It covers all four
    mechanisms rather than two, and stays root-agnostic: three raise sites in
    `application/proposal_service.py` protect `.theurian/knowledge` rather than
    the project root, so "keep it inside the project" was advice those callers
    had already followed. It must also not fall back to the absolute root the
    message used to carry -- no sibling refusal on this load path prints an
    absolute path.

    The depth branch is expected separately, and that split is the point: it
    used to publish "Path escapes the permitted root" for a path that never
    left the root, and an earlier commit on this branch pinned that false
    message as correct.
    """
    _link_that_leaves_the_root(project_root)

    with pytest.raises(PathEscapeError) as exc:
        attack(project_root)

    assert exc.value.entry is None, "this call site has no name it may safely print"
    assert str(exc.value) == expected_message
    assert exc.value.remedy == expected_remedy
    assert str(project_root) not in str(exc.value)
    assert str(project_root) not in exc.value.remedy


def test_a_path_that_is_merely_too_deep_is_not_reported_as_an_escape(
    project_root: Path,
) -> None:
    """The depth refusal keeps its own type, so a caller can tell the two apart
    without parsing prose -- and a path nested past the limit while staying
    lexically inside the root is exactly the case the shared message libelled.
    """
    inside_but_deep = "/".join(["deep"] * 40) + "/note.md"

    with pytest.raises(PathDepthExceededError) as exc:
        resolve_within_root(project_root, inside_but_deep)

    assert exc.value.limit == MAX_PATH_DEPTH
    assert "escapes" not in str(exc.value), "this path never left the root"
    assert isinstance(exc.value, PathEscapeError), (
        "every existing `except PathEscapeError` and exit-code route must still catch it"
    )


# -- T-5: symlink escape ---------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlink_pointing_outside_root_is_refused(project_root: Path) -> None:
    """The check that string prefix matching cannot make.

    `.theurian/knowledge/leak.md` is *lexically* inside the root. Only resolving
    the symlink first reveals that it is not.
    """
    link = project_root / ".theurian" / "knowledge" / "leak.md"
    link.symlink_to(project_root.parent / "outside" / "id_ed25519")

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, ".theurian/knowledge/leak.md")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinked_directory_pointing_outside_root_is_refused(project_root: Path) -> None:
    """An intermediate component is just as dangerous as the final one."""
    link_dir = project_root / ".theurian" / "escape"
    link_dir.symlink_to(project_root.parent / "outside", target_is_directory=True)

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, ".theurian/escape/id_ed25519")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlink_staying_inside_root_is_allowed(project_root: Path) -> None:
    """Containment, not a blanket ban on symlinks."""
    link = project_root / ".theurian" / "knowledge" / "alias.md"
    link.symlink_to(project_root / ".theurian" / "knowledge" / "auth.md")
    assert read_source_file(project_root, ".theurian/knowledge/alias.md") == b"# Auth policy\n"


@_NEEDS_SYMLINKS
def test_an_intermediate_link_that_leaves_the_root_is_refused_though_it_returns(
    project_root: Path,
) -> None:
    """Issue #288: the escape every containment check above is blind to.

    ``hop`` leaves the root and ``back`` comes home, so the request *resolves*
    to a file that really is inside ``knowledge/`` -- the assertion below says
    so before the read is attempted. Every check keyed on the resolved
    destination therefore passes it, and the guard that exists for exactly this
    shape passed it too, because it was walking the resolved path: measured at
    ``0a52479`` as 60 bytes returned, not refused.

    Read is refused, not merely reported: the harm is that which files are
    readable would otherwise depend on symlink topology rather than on the
    directory tree.
    """
    relative = _chain_that_leaves_the_root_and_comes_back(project_root)

    destination = (project_root / relative).resolve()
    assert destination.is_relative_to(project_root.resolve()), (
        "the fixture must resolve back INSIDE the root, or it is testing the plain "
        "escape that resolve_within_root already refuses"
    )
    assert destination.read_bytes() == b"# Auth policy\n", "the leaf is a real, readable file"

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, relative)


@_NEEDS_SYMLINKS
def test_a_link_chain_that_never_leaves_the_root_is_still_read(project_root: Path) -> None:
    """The other half of #288's claim, and the reason it is a *containment* rule.

    Two hops, neither leaving: the guard is exactly as narrow as it says it is,
    so a repository that organises ``knowledge/`` with in-project links keeps
    working. Without this, ``test_..._is_refused_though_it_returns`` above is
    equally satisfied by a guard that banned every intermediate link -- which is
    ``ProposalService._reject_symlink_in_chain``'s stance, deliberately not this
    one's.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / "real").mkdir()
    (knowledge / "real" / "auth.md").write_text("# Auth policy\n")
    (knowledge / "first").symlink_to(knowledge / "second", target_is_directory=True)
    (knowledge / "second").symlink_to(knowledge / "real", target_is_directory=True)

    assert read_source_file(project_root, ".theurian/knowledge/first/auth.md") == b"# Auth policy\n"


@_NEEDS_SYMLINKS
def test_a_component_whose_own_chain_leaves_the_root_is_refused(project_root: Path) -> None:
    """Round 1, R1-A mechanism (i): the escape folded inside one component.

    ``hop2 -> outside/back -> knowledge``. There is no intermediate *component*
    to inspect at all -- the whole traversal is inside one link's chain -- so a
    walk that expands a component with ``resolve()`` sees only where the chain
    ended, which is inside the root. Measured at ``dcd11dcd``: 54 bytes
    returned. It is the same in-and-out route as the test above, spelled so that
    per-component checking alone cannot see it.
    """
    relative = _folded_chain_that_leaves_the_root(project_root)

    destination = (project_root / relative).resolve()
    assert destination.is_relative_to(project_root.resolve()), (
        "the fixture must resolve back INSIDE the root, or it tests the plain escape"
    )

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, relative)


@_NEEDS_SYMLINKS
def test_a_dotdot_that_climbs_out_of_the_root_is_refused_even_if_a_link_returns(
    project_root: Path,
) -> None:
    """Round 1, R1-A mechanism (ii): the escape spelled in plain text.

    No intermediate link is needed to *leave* -- ``..`` does it, in a string the
    author writes -- and one link brings the path home. The walk used to move
    its position on ``..`` without checking anything, so this was the cheapest
    spelling of the whole class and the one needing no link outside the root at
    all. Driven through the guard rather than ``read_source_file`` because
    ``resolve_within_root`` refuses this shape first: what is pinned here is that
    the *route* check catches it independently, which is what makes it hold at
    ``_destination_of``, where the base legitimately starts outside.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    outside = project_root.parent / "outside"
    (outside / "back").symlink_to(knowledge, target_is_directory=True)

    requested = f"../outside/back/{_CHAIN_LEAF}"
    with pytest.raises(PathEscapeError):
        assert_no_symlink_escape(project_root, base=project_root, requested=requested)


@_NEEDS_SYMLINKS
def test_the_position_after_a_link_is_where_it_pointed_not_where_it_sat(
    project_root: Path,
) -> None:
    """``..`` after a link means the *target's* parent, and nothing else held it.

    ``selflink -> .`` then ``..`` climbs out of the root, which is exactly what
    the kernel does: ``os.path.realpath`` puts this request outside. A walk that
    kept the link's own parent as its position would compute a different -- and
    in-root -- answer, so the two disagree on precisely this shape.

    Driven against the guard directly, and that is the point rather than a
    shortcut: ``resolve_within_root`` refuses this request first at every
    production call site, which is what let a mutation dropping the position
    update survive the whole suite (round 1, M-2). A test routed through
    ``read_source_file`` would pass with the position tracking deleted.
    """
    (project_root / "sibling.md").write_text("OUTSIDE THE ROOT\n")
    (project_root / "selflink").symlink_to(".")

    requested = "selflink/../sibling.md"
    assert not Path(os.path.realpath(project_root / requested)).is_relative_to(
        project_root.resolve()
    ), "the kernel puts this outside the root; the walk must agree"

    with pytest.raises(PathEscapeError):
        assert_no_symlink_escape(project_root, base=project_root, requested=requested)


@_NEEDS_SYMLINKS
def test_a_link_chain_inside_the_budget_is_still_read(project_root: Path) -> None:
    """The budget's narrowness control: a long-but-legal chain still resolves.

    Without this, the refusal above is equally satisfied by a walk that refuses
    every chain, and :data:`MAX_SYMLINK_HOPS` could drift down to 1 unnoticed.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    target = knowledge / "auth.md"
    for index in range(MAX_SYMLINK_HOPS - 1):
        link = knowledge / f"hop{index}.md"
        link.symlink_to(target)
        target = link

    assert read_source_file(project_root, f".theurian/knowledge/{target.name}") == (
        b"# Auth policy\n"
    )


@_NEEDS_SYMLINKS
def test_which_directory_the_walk_starts_from_changes_the_verdict(project_root: Path) -> None:
    """``base`` is load-bearing, and until this nothing in the suite said so.

    ``_destination_of`` passes ``base=migrations`` with ``root=knowledge``, and a
    mutation swapping it for ``base=knowledge`` survived the whole suite (round
    1, M-4): every ``contentFile`` the product generates opens with
    ``../knowledge/``, and the two directories are siblings, so for those inputs
    the swap was invisible.

    It is not invisible to the walk that ships now, because the containment latch
    reads ``base``: starting *inside* the root means the first ``..`` already
    leaves it. Both directions are pinned, since a check that only ever refuses
    would satisfy one of them by accident.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    migrations = project_root / ".theurian" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    generated = f"../knowledge/{_CHAIN_LEAF}"

    assert_no_symlink_escape(knowledge, base=migrations, requested=generated)

    with pytest.raises(PathEscapeError):
        assert_no_symlink_escape(knowledge, base=knowledge, requested=generated)


# -- The closure argument, as a table over REACHED-BY kinds -------------------
#
# "Every position the walk stands on is judged under an anchor-appropriate
# latch, and a route we cannot judge is refused -- no walked position is ever
# unjudged, no unjudgeable route is ever walked."
#
# Three shapes of this guard each failed because the table under it enumerated
# *spellings*: the one fixture #288 was written against, then the six of round
# one, then an eighth nobody had spelled. A spelling list can always be extended
# by one; the way a position is *reached* cannot, because the walk has exactly
# four moves. So the rows below are the four moves and the three admission
# outcomes an absolute target can have -- and the residual is a row rather than
# a footnote, because a residual nobody drives is indistinguishable from a bug.


def _plant(project_root: Path) -> tuple[Path, Path]:
    """``(knowledge, outside)`` with the leaf every row below reaches."""
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / _CHAIN_LEAF).write_text("# Auth policy\n")
    outside = project_root.parent / "outside"
    outside.mkdir(exist_ok=True)
    return knowledge, outside


@_NEEDS_SYMLINKS
def test_a_root_anchored_absolute_target_is_walked_armed(project_root: Path) -> None:
    """Reached by an absolute-target hop, anchored at a root spelling.

    Armed from the anchor, so the tail may not leave: the same link with a tail
    that steps out through ``escape`` is refused, while the one that stays is
    read. Both arms, because an armed latch that refused everything would
    satisfy the first alone.
    """
    knowledge, outside = _plant(project_root)
    (knowledge / "escape").symlink_to(outside, target_is_directory=True)
    (knowledge / "stays.md").symlink_to(f"{knowledge}/{_CHAIN_LEAF}")
    (knowledge / "leaves.md").symlink_to(f"{knowledge}/escape/../{_CHAIN_LEAF}")

    assert read_source_file(project_root, ".theurian/knowledge/stays.md") == b"# Auth policy\n"

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, ".theurian/knowledge/leaves.md")


@_NEEDS_SYMLINKS
def test_a_base_anchored_absolute_target_is_permissive_until_it_enters(
    project_root: Path,
) -> None:
    """Reached by an absolute-target hop, anchored at a base spelling.

    ``base`` may sit outside ``root`` -- that is ``_destination_of`` -- so a
    target anchored there is judged the way that approach is: permissive until
    it first steps inside, total afterwards. The second arm is the same base
    anchor with a tail that enters and then leaves again.
    """
    knowledge, outside = _plant(project_root)
    migrations = project_root / ".theurian" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    (migrations / "arrives").symlink_to(f"{migrations}/../knowledge/{_CHAIN_LEAF}")
    (knowledge / "out").symlink_to(outside, target_is_directory=True)
    (migrations / "departs").symlink_to(f"{migrations}/../knowledge/out/{_CHAIN_LEAF}")

    assert_no_symlink_escape(knowledge, base=migrations, requested="arrives")

    with pytest.raises(PathEscapeError):
        assert_no_symlink_escape(knowledge, base=migrations, requested="departs")


@_NEEDS_SYMLINKS
def test_an_unanchored_absolute_target_is_refused_even_though_it_returns(
    project_root: Path,
) -> None:
    """Reached by an absolute-target hop anchored nowhere: refused outright.

    The route would come back inside -- the assertion below says the destination
    is in-root -- and it is still refused, because there is no anchor under which
    its prefix could be judged. Walking it under a fresh permissive approach
    instead is the shape that was measured forgiving every absolute-target
    escape, taking the seven-spelling matrix down to three of seven.
    """
    knowledge, outside = _plant(project_root)
    (outside / "back").symlink_to(knowledge, target_is_directory=True)
    (knowledge / "detour.md").symlink_to(f"{outside}/back/{_CHAIN_LEAF}")

    destination = (knowledge / "detour.md").resolve()
    assert destination.is_relative_to(project_root.resolve()), (
        "the fixture must return INSIDE the root, or it is not testing admission"
    )

    with pytest.raises(PathEscapeError):
        read_source_file(project_root, ".theurian/knowledge/detour.md")


@_NEEDS_SYMLINKS
def test_a_third_alias_of_the_root_is_refused_and_that_is_the_recorded_residual(
    tmp_path: Path,
) -> None:
    """The residual this design accepts, driven so it cannot drift unnoticed.

    An absolute target spelled through an alias of the root that the walk was
    *not* given -- neither the spelling passed nor the one it resolves to -- is
    refused although its route never leaves. Reaching it takes a committed
    symlink naming a path specific to one machine, and it fails **closed**: a
    refusal carrying a remedy, not a read.

    The control is the same link with the root passed under that spelling, which
    is the ordinary case (a checkout reached through a symlinked path): the
    anchor set is derived from the arguments, so the alias joins it and the read
    succeeds. That pairing is the whole argument for the residual being a
    trade rather than a defect.
    """
    real = (tmp_path / "real").resolve()
    knowledge = real / "project" / ".theurian" / "knowledge"
    knowledge.mkdir(parents=True)
    (knowledge / "auth.md").write_text("# Auth policy\n")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    (knowledge / "aliased.md").symlink_to(f"{alias}/project/.theurian/knowledge/auth.md")

    requested = ".theurian/knowledge/aliased.md"
    assert (knowledge / "aliased.md").resolve() == (knowledge / "auth.md").resolve(), (
        "both spellings must name one file, or this is not an alias test"
    )

    with pytest.raises(PathEscapeError):
        read_source_file(real / "project", requested)

    assert read_source_file(alias / "project", requested) == b"# Auth policy\n"


def test_the_anchor_set_follows_the_arguments_it_is_derived_from() -> None:
    """The anchor set is derived, so a fifth spelling joins it -- never the escape.

    A hand-written list would put every spelling it forgot into the *escape*
    space, which is the direction that fails open. This asserts the derivation
    directly: change the spelling of an argument and the set changes with it.
    """
    root, base = Path("/srv/project"), Path("/srv/project/.theurian/migrations")
    spellings = [anchor for anchor, _position, _armed in _anchors(root, base)]

    assert root in spellings and base in spellings, "both arguments contribute their own spelling"

    moved = [anchor for anchor, _position, _armed in _anchors(Path("/mnt/alias"), base)]
    assert Path("/mnt/alias") in moved, "a differently spelled root joins the set"
    assert root not in moved, "and the spelling it replaced leaves it"

    armed = {anchor: state for anchor, _position, state in _anchors(root, base)}
    assert armed[root] is True, "a root spelling is walked armed"
    assert armed[base] is False, "a base spelling is walked permissive-until-entry"


@_NEEDS_SYMLINKS
def test_the_two_boundaries_disagree_about_an_in_project_detour(project_root: Path) -> None:
    """The accept path is narrower than the read path, and the CHANGELOG says so.

    ``migrate validate`` and ``ingest`` bound a route by the **project root**;
    ``propose accept`` bounds it by ``.theurian/knowledge/``, because that is
    where a body may legitimately land -- confining a write to the project root
    instead would allow a hand-authored ``../../.git/hooks/pre-commit``. So an
    in-project chain that steps out of ``knowledge/`` and returns is allowed by
    the first and refused by the second, though it never leaves the project.

    Pinned because it is a compatibility statement now published in the
    changelog, and because "a chain that never leaves the project is still
    followed" -- true of the read path -- is false of the accept path. Round 1
    (R1-B) found that sentence unqualified and the break undisclosed.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    migrations = project_root / ".theurian" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    shared = project_root / ".theurian" / "shared"
    shared.mkdir()
    (shared / "home").symlink_to(knowledge, target_is_directory=True)
    (knowledge / "detour").symlink_to(shared, target_is_directory=True)

    requested = f"../knowledge/detour/home/{_CHAIN_LEAF}"
    (knowledge / _CHAIN_LEAF).write_text("# Auth policy\n")
    assert (migrations / requested).resolve().is_relative_to(project_root.resolve()), (
        "the detour must stay inside the project, or it is not this test's subject"
    )

    assert_no_symlink_escape(project_root, base=migrations, requested=requested)

    with pytest.raises(PathEscapeError):
        assert_no_symlink_escape(knowledge, base=migrations, requested=requested)


@_NEEDS_SYMLINKS
def test_a_link_that_cannot_be_read_is_refused_rather_than_stepped_over(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one raise site the echo sweep cannot reach, pinned where it can be.

    ``is_symlink()`` and ``readlink()`` need the same one permission on the same
    one directory, so nothing single-threaded can make the first succeed and the
    second fail -- the failure is a race, and the substitution below is how it is
    put under test at all. What matters is the *direction*: a component this
    function cannot read is a component it cannot prove contained, so it refuses
    instead of stepping over it, and the refusal is graded rather than a raw
    ``OSError`` escaping into a ``--json`` payload.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    (knowledge / "alias.md").symlink_to(knowledge / "auth.md")

    def _unreadable(self: Path) -> Path:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "readlink", _unreadable)

    with pytest.raises(PathEscapeError) as caught:
        read_source_file(project_root, ".theurian/knowledge/alias.md")

    assert "alias" not in str(caught.value), "the caller's own string stays unechoed"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinked_root_is_not_a_false_rejection(tmp_path: Path) -> None:
    """A symlinked project root must still work.

    Real cases: `/tmp` is a symlink to `/private/tmp` on macOS, and many people
    keep their repositories under a symlinked home directory. Resolving only the
    candidate and not the root would reject every read for those users.
    """
    real_root = tmp_path / "real"
    (real_root / ".theurian").mkdir(parents=True)
    (real_root / ".theurian" / "a.md").write_text("content")

    linked_root = tmp_path / "linked"
    linked_root.symlink_to(real_root, target_is_directory=True)

    assert read_source_file(linked_root, ".theurian/a.md") == b"content"


# -- SEC-8: input limits ---------------------------------------------------


def test_oversized_file_is_refused(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("theurian.security.paths.MAX_SOURCE_FILE_BYTES", 16)
    big = project_root / ".theurian" / "knowledge" / "big.md"
    big.write_text("x" * 64)

    with pytest.raises(InputTooLargeError) as exc:
        read_source_file(project_root, ".theurian/knowledge/big.md")
    assert exc.value.limit == 16
    assert exc.value.observed == 64


def test_an_oversized_source_is_refused_before_its_bytes_are_read(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``st_size`` check is the only bound that keeps an oversized source out of
    memory (SEC-8, T-6): the post-read re-check raises the same error, so only a
    read that must not happen tells the two apart."""
    big = project_root / ".theurian" / "knowledge" / "big.md"
    with big.open("wb") as handle:
        handle.truncate(MAX_SOURCE_FILE_BYTES + 1)

    def _read(self: Path) -> bytes:
        raise AssertionError("an oversized source was read")

    monkeypatch.setattr(pathlib.Path, "read_bytes", _read)

    with pytest.raises(InputTooLargeError) as exc:
        read_source_file(project_root, ".theurian/knowledge/big.md")
    assert exc.value.observed == MAX_SOURCE_FILE_BYTES + 1


@pytest.mark.parametrize(
    "limit_name",
    [
        "source file size",
        "YAML document size",
        "projected text size",
        "projected node count",
        "JSON document size",
    ],
    ids=[
        "source-file",
        "yaml-document",
        "projected-text",
        "projected-nodes",
        "json-document",
    ],
)
def test_input_too_large_error_carries_its_own_actionable_remedy(limit_name: str) -> None:
    """Issue #287: ``InputTooLargeError.__init__`` never set ``self.remedy``, so
    every one of its raise sites -- five statements across four modules:
    ``security/paths.py`` (bytes, which raises it twice), ``security/yaml_loading.py``,
    ``normalization/projection.py`` (characters *and* nodes, from one statement),
    and ``parsers/structured.py`` -- left ``TheurianError.remedy``'s empty-string
    default in place. ``cli/commands.py::_context_remedy`` prefers a non-empty
    ``exc.remedy`` over a type-keyed default (checked first, not per type), so an
    empty one here sent an oversized input to a generic fallback that says nothing
    about the size problem at all.

    ``limit_name`` is parametrized over the **five** distinct strings the raise
    sites pass. Statements and strings are different populations and neither is
    inferable from the other, so both are counted rather than reasoned about::

        grep -rn "InputTooLargeError(" packages/theurian-core/src/theurian/

    Five statements (2026-08-24): two in ``security/paths.py`` sharing
    ``"source file size"``, one each in ``security/yaml_loading.py`` and
    ``parsers/structured.py``, and one in ``normalization/projection.py`` that
    re-raises ``_Exhausted.limit_name`` -- so *that* statement carries two
    strings, built at the two ``_Exhausted(...)`` sites in the same file
    (``"projected text size"`` in ``_Spend.emit``, ``"projected node count"`` in
    ``_Spend.visit``, issue #232). The node ceiling was added after this list was
    written and was the string it did not have; the grep above is what settles it
    next time.

    The *unit* varies between them -- bytes for a source file, characters for
    projected text, and now a bare count for projected nodes -- so this pins only
    the wording the remedy must share regardless of unit: that the input is too
    large, and that shrinking or splitting it is the fix. It does not pin a whole
    sentence, which would force one raise site's unit onto every other one.
    """
    error = InputTooLargeError(limit_name, 100, 200)

    assert error.remedy, f"InputTooLargeError({limit_name!r}, ...).remedy must not be empty"
    assert "too large" in error.remedy
    assert "shrink" in error.remedy or "split" in error.remedy, (
        "the remedy must tell the user how to fix it, not only that it failed"
    )


def test_default_size_limit_is_generous_but_bounded() -> None:
    assert 1024 * 1024 <= MAX_SOURCE_FILE_BYTES <= 64 * 1024 * 1024


def test_missing_file_raises_file_not_found(project_root: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_source_file(project_root, ".theurian/knowledge/absent.md")


# -- SEC-8: a file whose size bounds nothing (issue #215) -------------------


@pytest.mark.skipif(
    not _CAN_MAKE_A_BLOCKING_FILE, reason="needs os.mkfifo and an interruptible timer"
)
def test_a_fifo_is_refused_before_it_is_opened(project_root: Path) -> None:
    """Issue #215: the size cap read ``st_size`` 0 and let the read through.

    A FIFO with no writer blocks in ``open()`` for as long as nobody writes to
    it, so the caller never returns at all -- reproduced against the real CLI as
    ``migrate validate --json`` hanging past an 8-second alarm with an empty
    stdout, and again in this suite by deleting the guard, where this test times
    out instead of passing.

    The timer is what makes this test able to fail rather than hang; the
    assertion is that it is never needed. ``stat`` answers from the directory
    entry without opening anything, which is why a refusal is reachable here at
    all.
    """
    fifo = project_root / ".theurian" / "knowledge" / "pipe.md"
    os.mkfifo(fifo)

    with (
        fails_rather_than_hanging(5, waiting_for="read_source_file on a FIFO"),
        pytest.raises(IrregularSourceFileError) as exc,
    ):
        read_source_file(project_root, ".theurian/knowledge/pipe.md")

    assert exc.value.shape == "a named pipe (FIFO)"
    assert str(exc.value) == "The referenced file is a named pipe (FIFO), not a regular file"
    assert exc.value.remedy == (
        "Replace it with a regular file, then retry. The size Theurian checks before it "
        "opens a file bounds nothing about what a read of a named pipe (FIFO) returns, so "
        "it is refused unread."
    )


def test_a_caller_that_holds_a_safe_name_attaches_it(project_root: Path) -> None:
    """The other half of the no-echo split: anonymous here, named by the caller.

    ``read_source_file`` refuses without a name because its argument is the
    author's, but a caller holding a name it has decided is safe to print -- the
    migration file ``iterdir()`` returned, in ``_parse_upsert`` -- re-raises with
    it attached, so the CLI payload still says which file to open. Pinned here
    rather than only at the CLI so the two halves cannot drift apart.
    """
    named = IrregularSourceFileError("a socket", referrer="01K1-add-auth-policy.yaml")

    assert str(named) == (
        "'01K1-add-auth-policy.yaml' names a file that is a socket, not a regular file"
    )
    assert named.remedy == (
        "Replace the file '01K1-add-auth-policy.yaml' names with a regular file, then "
        "retry. The size Theurian checks before it opens a file bounds nothing about what "
        "a read of a socket returns, so it is refused unread."
    )


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX sockets are POSIX here")
def test_a_socket_is_refused_with_its_own_shape(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second member: a socket also reports ``st_size`` 0.

    It does not hang -- ``open()`` on a socket fails at once, measured here as
    ``ENOTSUP`` ("Operation not supported on socket") and documented as
    ``ENXIO`` elsewhere -- so what the guard changes is *which* refusal
    arrives: a named shape and a remedy, rather than a bare ``OSError`` whose
    ``strerror`` describes an operation the reader never asked to perform.

    Bound from inside its own directory because ``sockaddr_un.sun_path`` holds
    barely a hundred bytes, and pytest's ``tmp_path`` alone spends most of them.
    """
    knowledge = project_root / ".theurian" / "knowledge"
    monkeypatch.chdir(knowledge)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind("sock.md")

        with pytest.raises(IrregularSourceFileError) as exc:
            read_source_file(project_root, ".theurian/knowledge/sock.md")

    assert exc.value.shape == "a socket"


def test_a_directory_keeps_the_refusal_that_names_it_a_directory(project_root: Path) -> None:
    """The guard's deliberate non-member, pinned so a widening cannot pass unseen.

    A directory cannot block and cannot stream: ``open()`` refuses it outright
    with ``EISDIR``, and ``domain/errors.py::_read_failure_remedy`` answers that
    errno with a remedy naming the fault exactly ("names a directory, not a
    file"). Folding directories into :class:`IrregularSourceFileError` would
    take that refusal away from the branch that says it best -- and silently,
    because both refusals are refusals.
    """
    with pytest.raises(IsADirectoryError) as exc:
        read_source_file(project_root, ".theurian/knowledge")

    assert exc.value.errno == errno.EISDIR


def test_a_regular_file_is_not_refused(project_root: Path) -> None:
    """The false-refusal side: the shape check must let ordinary content through."""
    assert read_source_file(project_root, ".theurian/knowledge/auth.md") == b"# Auth policy\n"


#: Every file type ``unbounded_shape`` distinguishes, keyed by ``st_mode``.
#:
#: The two exotic rows are written as literal mode bits rather than as ``stat``
#: constants. CPython's ``_stat`` takes those names from the platform's own
#: headers and defines them as ``0`` where the platform has none, so
#: ``stat.S_IFDOOR`` is ``0`` on this machine (measured 2026-08-24, macOS) --
#: a table built from it would collapse the door row into the mode-0 row and
#: quietly test one thing where it reads as testing three. The literals are the
#: values those types carry where they exist, and here they are simply modes
#: this build has no name for, which is the property under test either way.
#:
#: The named types keep their constants: those are the same everywhere POSIX,
#: and naming them is what makes the row readable.
_MODE_SHAPES: list[tuple[int, str | None, str]] = [
    (stat.S_IFREG, None, "regular-file"),
    (stat.S_IFDIR, None, "directory"),
    (stat.S_IFIFO, "a named pipe (FIFO)", "fifo"),
    (stat.S_IFSOCK, "a socket", "socket"),
    (stat.S_IFCHR, "a character device", "character-device"),
    (stat.S_IFBLK, "a block device", "block-device"),
    (0o150000, "a special file", "solaris-door"),
    (0o160000, "a special file", "whiteout-entry"),
    (0, "a special file", "a-type-with-no-constant-here"),
]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(mode, expected) for mode, expected, _ in _MODE_SHAPES],
    ids=[label for _, _, label in _MODE_SHAPES],
)
def test_the_shape_check_names_every_file_type_it_meets(mode: int, expected: str | None) -> None:
    """``unbounded_shape`` is a pure function of ``st_mode``, tested as one.

    Issue #215's guard is reachable through a real file for only two of these
    rows. A FIFO and a socket are makeable in a test, and both have one above.
    A character or block device is not: ``mknod`` needs root, and the ones that
    already exist -- ``/dev/zero``, ``/dev/null`` -- are outside every project
    root, so containment refuses them before the shape check is reached, by name
    or through a symlink alike. A door needs Solaris. So the branches naming the
    rest were carried by nothing at all: deleting the character-device branch,
    deleting the block-device branch, and turning the residual ``return "a
    special file"`` into ``return None`` each passed the whole suite.

    The residual row is the load-bearing one. ``read_source_file`` refuses on
    ``shape is not None``, so a residual that returns ``None`` does not merely
    lose a name: it lets a type this build has never met through to a read whose
    ``st_size`` bounded nothing, which is the entire fault #215 is about. The
    branch that keeps the check total must not survive its own deletion.

    ``S_IFLNK`` is deliberately not a row: ``read_source_file`` stats the
    *resolved* path, so a symlink's own mode never reaches this function --
    ``resolve_within_root`` and ``assert_no_symlink_escape`` answer that case
    first, and a row here would read as a claim that they do not.
    """
    assert unbounded_shape(mode) == expected


def test_permission_bits_do_not_change_the_shape() -> None:
    """The type bits are the whole question; the mode's low bits are not part of it.

    A guard written against the whole ``st_mode`` rather than ``S_IFMT`` of it
    would answer differently for the same file type at different permissions,
    which is a refusal that depends on something SEC-8 does not care about.
    """
    assert unbounded_shape(stat.S_IFIFO | 0o600) == "a named pipe (FIFO)"
    assert unbounded_shape(stat.S_IFREG | 0o777) is None


# -- SEC-4: credential file permissions ------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_world_accessible_detection(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.write_text("secret")
    os.chmod(private, 0o600)
    assert not is_world_accessible(private)

    exposed = tmp_path / "exposed"
    exposed.write_text("secret")
    os.chmod(exposed, 0o644)
    assert is_world_accessible(exposed)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_ensure_private_mode_reports_whether_it_changed_anything(tmp_path: Path) -> None:
    """Setup reports what it changed rather than fixing things silently (§34)."""
    token = tmp_path / "token"
    token.write_text("secret")
    os.chmod(token, 0o644)

    assert ensure_private_mode(token) is True
    assert (token.stat().st_mode & 0o777) == 0o600
    assert ensure_private_mode(token) is False
