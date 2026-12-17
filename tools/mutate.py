"""Break the source on purpose and find out whether the suite notices.

A mutation harness answers exactly one question: *does anything, anywhere,
catch this change?* A mutation the suite still passes -- SURVIVED -- names a
property nothing in the repository holds. That is the outcome worth acting on,
so it is the outcome this tool is built to get right.

Usage
-----
One mutation, given inline::

    uv run python tools/mutate.py \\
        --file packages/theurian-core/src/theurian/infrastructure/sqlite/index_scan.py \\
        --old 'SCAN_TERMS: Final = 8' --new 'SCAN_TERMS: Final = 4' \\
        --label scan-terms-four

Multi-line anchors are easier to pass as files::

    uv run python tools/mutate.py --file <path> --old-file before.txt --new-file after.txt

A batch, across four isolated trees, writing results as they land::

    uv run python tools/mutate.py --spec mutations.json --workers 4 --json results.json

where ``mutations.json`` is a list of ``{"label", "file", "old", "new"}``
objects and ``file`` is repository-relative.

A mutation may carry several edits that land together, as ``{"label", "edits":
[{"file", "old", "new"}, ...]}``. Use it when the hypothesis needs more than one
change to be *stated at all* -- "does this guard still catch the defect once the
walker is weakened" is only asked by weakening the walker and reintroducing the
defect in the same tree, and split across two labels each is killed by the
other's absence and the question goes unanswered. Every edit is anchored,
digested and restored exactly like a single one, and a composite that fails
halfway unwinds what it landed rather than leaving a tree the next job borrows.

A prepared tree, which applies the mutation and then runs *nothing*, so you can::

    tree=$(uv run python tools/mutate.py --prepare-tree \\
        --file packages/theurian-core/src/theurian/domain/ranking.py \\
        --old 'reverse=True' --new 'reverse=False')
    sh "$tree/.mutate-run" packages/theurian-core/tests/unit/test_ranking.py -x
    echo "left in place: $(dirname "$tree")"

``--prepare-tree`` writes the tree's absolute path to stdout and every other
line to stderr, so ``$(...)`` captures the path and nothing else.

Exit status is ``0`` when every mutation was killed, ``1`` when at least one
survived or the suite hung under it (a hung suite cannot go RED for that
mutation, so it is reported as ``HUNG`` rather than folded into either
verdict), and ``2`` when the run itself cannot be trusted -- an anchor that did
not match, a restore that did not restore, an unreadable summary line, a
control run that was not green, or a mutation that reached the real checkout.

Which mode do you want
----------------------
**While writing a test: ``--prepare-tree``.** The question then is "does *this*
test catch *this* mutation", you will ask it ten times, and on the verdict path
each answer costs a full suite -- about 150 s. The tree is copied, synced and
mutated once; every iteration after that is one selected pytest run inside it,
at a few seconds each.

**Before believing a result: the verdict path** -- ``--file`` or ``--spec``
*without* ``--prepare-tree``. It runs the whole suite, and only the whole suite
answers the question a mutation harness exists to ask.

The two are not interchangeable, which is why the prepared tree reports no
verdict at all: it prints a path, never a KILLED or a SURVIVED. What you see
inside a prepared tree is a lead. Turn it into a verdict on the verdict path.

**Add ``--with-git`` to either mode when the question touches the population
`_lend_git_objects`'s own docstring measures and dates.** That population is
every test (or, for one module, the collection step itself) whose outcome
under a gitless copy differs from its outcome under a ``--with-git`` twin of
the same commit -- stated as a key and a command, not as a count, because the
count has been wrong every time it was stated as one: four (2026-08-31), five
(#679), seven (#788), each an honest hand-audit under a narrower key than the
one above. Read `_lend_git_objects`'s docstring for the current,
command-derived figure and what the population actually contains today.
Without the flag, the population's *skip*-type members run nothing and report
SURVIVED with no sign the harness missed the check; its *fail*-type members
and the one module that cannot even be collected instead turn the unmutated
control red, which correctly voids the batch, but only once someone reads
that flag rather than the KILLED verdicts it produced (see
`_lend_git_objects` for which is which). The cost of lending the objects is
per-tree, not per-batch, and the durable figure is
machine-independent -- ~104 KB of copied ``.git`` bytes (measured
2026-08-31). The working copy itself is not: ~13 MB on a clean checkout,
measured up to ~124 MB on a developer machine carrying other agents'
worktrees and local ``.theurian/`` knowledge that ``_COPY_IGNORE`` does not
filter (see ``_lend_git_objects``'s docstring for both readings). Not the
default because most mutations are nowhere near the corpus, and every
verdict-path run pays the ``--with-git`` cost on every tree it builds,
mutated or not.

Why it is built this way
------------------------
Each of the following cost this repository a wrong answer at least once. Only
``-x`` is about speed; the rest are about not reporting a result that is false.

**The whole suite runs, always -- on the verdict path.** There is deliberately
no ``--tests`` option, no way to narrow the selection of a run that produces a
KILLED or a SURVIVED. A narrowed run assumes the answer to the question being
asked. During Milestone 5, dropping the outer ``lower()`` from
``_matched_characters`` came back SURVIVED and no plausible narrowed selection
would have found that; a test was then written, and the same mutation is killed
today. Which tests catch a given mutation is exactly what is not known in
advance.

``--prepare-tree`` is not an exception to this. It hands back a mutated tree
and stops, so anything you run inside it is yours, unlabelled, and never
reported as a verdict by this tool.

**``--deselect NODEID`` is the one subtraction, and it is not a narrowing.**
Repeatable, and applied to every run in the batch *including the control*, for
a test this **machine** cannot pass -- one that binds a fixed port a resident
daemon already owns, one that wants a network. Such a test turns the control
``control-red``, which correctly voids every verdict in the batch, so the
alternative it is measured against is not a narrower run but no run at all:
PR #569's round lost every batch on this machine to the resident dogfood
daemon on 7419 before the option existed. It differs from ``--tests`` in both
directions that matter -- it can only take tests away, never choose the ones
that answer the question, and the ids it took are printed with the summary, so
a reader can tell a batch that stepped around a broken environment from one
that stepped around the test that would have caught the mutation.

**``-x`` by default -- and drop it more often than that sounds.**
``--no-fail-fast`` reads as being for when you want the complete failure list.
In practice it is what you want *whenever the question is which test catches a
mutation*, because fail-fast stops at whichever catcher comes first in
collection order and that is rarely the test you just wrote. Keep ``-x`` when
the question is *whether* anything catches it; drop it when the question is
*what* does.

*Position is not time.* Catchers sit at 15.5-32.1% of collection order, but the
early band is integration-heavy and slow, so the saving is not that fraction.
On the eight-mutation replay below, killed runs took 32.8 s to 93.1 s against a
130 s full walk -- a wide spread that depends entirely on where the catcher
lands. The useful consequence is that **a batch's wall clock has a floor of one
full-suite run**, because every survivor and the control walk everything. Adding
mutations that will be killed is nearly free; adding survivors is not.

**An isolated copy per worker, made with ``shutil.copytree``.** Do *not* reach
for ``git worktree add HEAD``. This checkout routinely carries untracked new
source files -- during Milestone 5 that was ``index_scan.py``, ``index_query.py``,
``visibility.py`` and ``index_builder.py`` -- and a worktree cut from ``HEAD``
lacks them, so every run inside it is garbage that looks like a result. The copy
also means the real checkout is never written to, which is what makes running
batches concurrently safe. ``.git`` is excluded from the copy for the same
"garbage that looks like a result" reason a worktree is refused -- see
``_COPY_IGNORE`` -- and ``--with-git`` (:func:`_lend_git_objects`) is the
opt-in way back in for the rules that need one, without reintroducing either
hazard: objects are borrowed read-only, and the copy still gets its own
``HEAD``/index/refs.

**``PYTHONDONTWRITEBYTECODE=1``, and ``__pycache__`` is cleared.** CPython
validates a cached ``.pyc`` against ``(source mtime in whole seconds, source
size)``. A constant mutation that keeps the source the same length and is
written back inside the same second is therefore *silently ignored*, and the
run reports a false SURVIVED. This happened during Milestone 5. Constant
mutations are the most exposed case, because a replacement digit usually has
the same width as the original.

**sha256 before and after.** Confirms the mutation reached the file and that
the restore put it back byte for byte. The limitation is worth stating: a
before/after hash *cannot* detect another process writing to the file during
the window, because the restored hash matches the hash this process took. Only
the isolated copy removes that hazard -- which is the second reason for it.

**The integrity check watches the mutation set, not the whole tree.** Before
and after, the harness digests exactly the paths this run intends to mutate *as
they exist in the real checkout*. Exit 2 means one of them moved, which is
either a mis-specified path that wrote to the live tree or a source file that
changed underneath a batch whose trees were copied at different moments. Both
make every verdict in the batch worthless, and nothing else does.

It used to diff the whole ``git status --porcelain`` output, and with several
agents working one checkout that fired on runs that were entirely sound: a
nine-mutation batch came back all KILLED with a GREEN control and still exited
2, because unrelated files had been edited while it ran. A signal that is wrong
in the common case is not read in the rare one. Everything that moved *outside*
the mutation set is still reported -- by name, so the line is worth reading --
but as a note, and it does not touch the exit code.

The narrowing is only sound because a mutation cannot reach a file the check is
not watching, so anchor paths that are absolute-outside-the-repository or
contain ``..`` are rejected before anything is copied: ``tree / "/etc/passwd"``
is ``/etc/passwd``.

**A control run.** One job in every batch applies no mutation at all and must
come back GREEN. If the tree is already RED, every KILLED verdict in the batch
is meaningless, and without the control that is invisible. It runs as an
ordinary job, so with two or more workers it costs almost no wall clock.

**``pytest-xdist``.** Recorded at #32 (2026-08-05):

    **No ``pytest-xdist``.** Evaluated and rejected; do not re-evaluate it from
    scratch. It is not a dependency, the e2e tests take real ports via
    ``_free_port()``, spawn subprocesses and shell out to ``lsof``, and
    ``test_mcp_tools.py``'s ``three_indexes`` fixture builds three real projects
    at module scope at roughly 2.9 s per corpus. If it is ever wanted it needs
    ``--dist=loadscope``, and it needs these isolated trees first.

#924 (the offline step) and #932 (the ``test`` job's ``--cov`` step), under #643,
supersede this for the two ``core.yml`` steps that pass ``-n 4``:
``pytest -n 4 -m 'not e2e'`` and, on ubuntu and macOS,
``pytest -n 4 -m "not e2e" --cov``. Measured locally,
the offline selection took 1479.27 s serial against 419.34 s at ``-n 4``
(https://github.com/theurian/theurian/issues/643#issuecomment-6140093192).
Against each reason:

- *Ports.* The ``_free_port()`` in the offline selection is integration
  ``test_daemon.py``'s; the e2e copies are outside ``-m 'not e2e'``. Over the 48
  test files that bind a port, name 7419/7420 or use a fixed path, serial and
  ``-n 4`` outcomes do not differ, and the offline job passed at ``-n 4`` on four
  ubuntu CI runs without ``--cov`` (run 38363120459's three attempts and run
  38368615621). The macOS and ``--cov`` evidence is #932's runs 38494012447 and
  38501477400: 12 ``Tests`` legs (6 ubuntu, 6 macOS) at ``-n 4 --cov``. Eleven
  had outcome counts equal to serial; the twelfth, job 115642594537, failed on a
  git auto-maintenance race in a test fixture, fixed in 4b5b7d54 (the repo-root
  ``conftest.py`` of #938 then closed the class by turning ``maintenance.auto``
  off suite-wide for inherited environments, except in a local push's bare
  remote). One xdist-only failure mode was recorded open here, a hypothesis
  seen once on the offline step (job 115649193719): process-wide
  ``tracemalloc`` peak tests may be charged for the worker's execnet thread.
  #943 reproduced it -- the receiver thread allocates about 40.6 B per index of
  each ``runtests`` message in the window -- and
  ``test_request_memory_model.py``'s chunked-transient arm, whose margin was
  under one message, now measures in a child interpreter (PR #947, closing
  #943). Under stock ``--dist load``, with no worker crash and no crash-item or
  rerun plugin, at most one refill and one ``shutdown`` land during one test
  call, and on 2026-10-14 the other in-process peak tests but one cleared that
  by margin. The one, ``test_purged_build_quantities.py``'s pin, is guarded
  under xdist only by min-of-5: #946 first recorded that guard as an unproven
  bound, then found it sufficient under the same scope and closed as not a
  defect.
- *Subprocesses and ``lsof``.* The same evidence covers subprocesses. The only
  ``lsof`` call is in e2e ``test_daemon_single_instance.py``, outside the step.
- *Module-scope fixtures.* Summed per-test time is unchanged: 1462.9 s serial,
  1442.9 s at ``-n 4``.
- *``--dist=loadscope``.* The workflow passes no ``--dist``, so the steps
  use the default ``load``.

The harness itself still does not pass ``-n`` (``mutate_run._suite_argv``); its
parallelism is ``--workers`` across copied trees.

The port hazard is the reason to keep ``--workers`` modest. ``_free_port()``
binds port 0, reads the number and closes the socket, so concurrent suites can
in principle be handed the same ephemeral port. Four workers has been exercised;
a much larger number has not.

**``uv run``, not ``.venv/bin/pytest``.** Measured at 1.088 s against 1.071 s
for the direct interpreter -- no effect worth the loss of ``--frozen``.

Measured
--------
Eight mutations replayed from Milestone 5's eighth review round -- seven that
the suite catches, one it does not -- on an Apple silicon laptop, 1407 tests:

===================================================  ==========
``--workers 1 --no-fail-fast --no-control``            1043.7 s
``--workers 4`` (the defaults, plus the control run)    253.4 s
===================================================  ==========

Same eight verdicts either way, and the faster run does strictly more work: it
adds the unmutated control. Building the four trees cost under a second each,
because the copy was 3.8 MB without ``.git`` and ``.venv`` at 1407 tests, and
``uv sync --frozen`` restores the virtualenv from cache in about 0.8 s. The
corpus and the suite have both grown since, and the figure is also
machine-dependent: re-measured 2026-08-31 at ~13 MB on a clean clone and on
this machine's own checkout, but as high as ~124 MB on a developer machine
carrying other agents' worktrees and local ``.theurian/`` knowledge that
``_COPY_IGNORE`` does not filter (see ``_lend_git_objects``'s docstring for
both readings and the one figure that does not move with either).

The two modes on one mutation -- ``3-scan-tiebreak-gone``, dropping the
``chunks.chunk_id`` tiebreak from the below-floor scan -- at 1431 tests:

=======================================================  =========
``--prepare-tree``, then three selected runs inside it       2.6 s
the verdict path, ``--workers 2`` (control plus mutation)  139.7 s
=======================================================  =========

The prepared tree cost 0.7 s and each selected run 0.6-1.1 s. They are not the
same measurement and the table is not an argument for the cheaper one: the
139.7 s bought the fact that nothing *else* in 1431 tests depends on that
tiebreak, and the 2.6 s bought none of it. It is an argument for not paying
139.7 s ten times over while still deciding what to assert.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Final

from mutate_checkout import _porcelain_entries, _report_checkout
from mutate_edits import (
    Applied,
    HarnessError,
    Mutation,
    _apply,
    _changed_targets,
    _digest_targets,
)
from mutate_run import Options, Outcome, _child_env, _run_one, _uv
from mutate_spec import _mutations_from

REPO_ROOT: Final = Path(__file__).resolve().parents[1]

# `.git` is excluded deliberately: the copy is not a repository, and the suite
# has been run without one -- unless `--with-git` lends one back; see
# `_lend_git_objects`, which gives the copy a `.git` of its own after this
# ignore pattern has already dropped whatever the source's copytree carried.
# `.venv` is excluded because `uv sync --frozen` rebuilds it from uv's cache in
# under a second, against several seconds to copy 149 MB -- and a copied venv
# keeps an editable `.pth` pointing back at the real checkout, which would
# make every mutation a silent no-op.
_COPY_IGNORE: Final = shutil.ignore_patterns(
    "__pycache__",
    ".git",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".coverage",
    "dist",
    "htmlcov",
    "node_modules",
)

_CONTROL_LABEL: Final = "__control__"

#: The floor under the per-run timeout, and the value every default was before
#: ``--workers`` entered the calculation. Kept as a floor rather than replaced,
#: so no worker count can ever shorten the bound this harness has always had.
_DEFAULT_TIMEOUT_SECONDS: Final = 1800

#: A green full walk, modelled as ``base + per_worker * workers`` seconds.
#:
#: Two measurements fix the line, both from PR #581's adversarial round on an
#: Apple silicon laptop at 5498 tests (2026-09-06, recorded on #566): ~1400 s at
#: ``--workers 2`` and ~1640 s at ``--workers 3``. What grows is contention
#: between concurrent suites sharing one machine, so the walk grows *with* the
#: worker count while a fixed timeout does not -- and at the default
#: ``--workers 4`` the line predicts 1880 s, past the 1800 s the timeout used
#: to be. That is what happened: every survivor reported HUNG and the control
#: reported at 1800 s with no failing test, which is a whole batch of findings
#: that were not findings. The extrapolation past three workers is a straight
#: line through two points and nothing more, which is what the headroom below
#: is for; re-measure and move these two numbers rather than reasoning about
#: them.
#:
#: **The two numbers are fully-contended walks, and a lighter batch measures
#: much faster** -- so a re-measurement that comes in low has not falsified
#: them. Same machine, 2026-09-06, at 5571 tests, on ``556035b3`` (pull request
#: #584): a solo ``pytest -q`` outside the harness took 542.9 s, and a two-job
#: batch under ``--workers 2`` -- one control plus one mutation, where the
#: mutation was killed at 271.5 s and left the control walking alone for the
#: rest -- took 750.4 s, both recorded at
#: https://github.com/theurian/theurian/pull/584#issuecomment-5556266602.
#: Neither is the case the timeout has to survive: that is the batch whose
#: workers are *all* still walking full suites, which is what the two anchors
#: above measured and what the default has to clear.
_WALK_BASE_SECONDS: Final = 920
_WALK_PER_WORKER_SECONDS: Final = 240

#: How much longer than a green walk a run may take before it is called hung.
#: A mutation legitimately makes the suite slower, and the timeout must not
#: convict it of hanging for that.
_TIMEOUT_HEADROOM: Final = 1.5


def _default_timeout(workers: int) -> int:
    """The per-run timeout when ``--timeout`` was not given.

    Never below :data:`_DEFAULT_TIMEOUT_SECONDS`, so this only ever grants more
    time than the harness used to. A timeout that is shorter than a green walk
    does not report "slow" -- it reports HUNG for every survivor and takes the
    control down with it, and both read exactly like real findings.

    ``workers`` is not clamped, and does not need to be. Nothing validates
    ``--workers``, so a zero or a negative reaches here -- and those are the
    *only* values a clamp would change, because for every ``workers >= 1`` the
    clamped and unclamped lines are the same expression. At ``workers <= 0`` the
    unclamped line is at most ``920 * 1.5 = 1380`` and falls further from there,
    so the 1800 s floor answers every one of them; the clamp would hand the
    floor 1740 s instead, and ``max`` returns 1800 either way. A
    ``max(workers, 1)`` was written here and removed once it survived its own
    deletion against the whole ``tools`` suite -- no argument can reach it.

    Note that the floor is *not* what decides the shipped value at ordinary
    worker counts: at two the line gives 2100 s and at three 2460 s, both above
    it. The floor only binds at one worker and below.
    """
    walk = _WALK_BASE_SECONDS + _WALK_PER_WORKER_SECONDS * workers
    return max(_DEFAULT_TIMEOUT_SECONDS, int(walk * _TIMEOUT_HEADROOM))


# Dropped into a prepared tree. Dot-prefixed to stay clear of anything in the
# suite that walks the repository root.
_RUNNER_NAME: Final = ".mutate-run"

# The source checkout's tracked file list, recorded in the copy because the copy
# has no `.git` to be asked. A contract with
# `packages/theurian-core/tests/command_population.py`, which reads this file by
# this name and takes it over its own name-based guess -- the format is exactly
# `git ls-files --cached -z` output, so both ends parse it the same way.
# `packages/theurian-core/tests/unit/test_dogfood_corpus_governance.py` is the
# second reader, and it needs the manifest for a different reason: without one
# its `git` calls exit 128 in a copy, 11 of its rules fail, and the batch's own
# unmutated control goes RED.
#
# Without it that guess drops the whole repository-root `.theurian/`, which on
# the dogfood corpus branch is 81 tracked files -- 26 knowledge documents, 26
# migrations, 26 proposal evidence files and 3 `.gitkeep` placeholders (measured
# 2026-08-20) -- 78 of them with a suffix the scan reads, against a scanned
# population of 321. The harness would then run every verdict against 24% less
# than the gate it stands in for, and say nothing about the difference.
_POPULATION_NAME: Final = ".mutate-population"


# The same class of variable `command_population._INHERITED_GIT_OVERRIDES`
# drops, and for the same reason: `GIT_INDEX_FILE` binds the index while the
# `-C` argument binds the working tree, so an inherited one answers for another
# tree and `ls-files` comes back empty. Git exports these to hooks, and a harness
# started from one would record a manifest belonging to somebody else's index.
_INHERITED_GIT_OVERRIDES: Final = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_WORK_TREE",
    }
)


def _is_complete(listing: bytes) -> bool:
    """Whether a manifest is a whole one.

    ``ls-files -z`` terminates *every* entry including the last, so a listing
    that does not end in a NUL was cut short -- a partial write, a full disk, a
    harness killed between the two. Empty fails the same test, which is the
    point: an empty manifest is a population of nothing, and the reader would
    otherwise adopt it as the answer.
    """
    return listing.endswith(b"\0")


def _git_in_source(*arguments: str) -> subprocess.CompletedProcess[bytes] | None:
    """One read-only git command in the source checkout, or ``None`` if it cannot run.

    ``None`` rather than an exception for the two ways running it is impossible:
    no git on ``PATH``, and a git that cannot be executed. The second is not
    theoretical -- a ``PATH`` entry that has gone away raises ``OSError`` from
    ``subprocess``, and an uncaught one here would walk straight past
    ``_prepare_mode``'s ``except HarnessError`` and leave the work root behind.
    """
    git = shutil.which("git")
    if git is None:
        return None
    try:
        return subprocess.run(  # noqa: S603 - argv is harness-owned, never user input
            [git, "-C", str(REPO_ROOT), *arguments],
            capture_output=True,
            check=False,
            env={
                name: value
                for name, value in os.environ.items()
                if name not in _INHERITED_GIT_OVERRIDES
            },
        )
    except OSError:
        return None


def _tracked_paths() -> bytes | None:
    """``git ls-files --cached -z`` for the source checkout, or ``None``.

    **Three guards, and the reader holds the same three** -- see
    ``_git_listing`` and ``_manifest_listing`` in
    ``packages/theurian-core/tests/command_population.py``. They are duplicated
    rather than shared because ``tools/`` and the core's test tree reach
    ``sys.path`` by different mechanisms and neither imports the other; the two
    sites name each other so a change to one is a search away from the other.

    1. **The environment is the harness's, not the caller's.** ``GIT_INDEX_FILE``
       binds the index while ``-C`` binds the working tree, so an inherited one
       answers from another index. Git exports it to hooks.
    2. **The toplevel must be this checkout.** A source that is not a repository
       but sits *inside* one is answered for by the outer repository, and the
       answer is not empty -- measured on a scratch tree, ``ls-files`` exits 0
       and lists the outer repository's paths *relative to the source*,
       including a file the source itself does not track. Neither the exit code
       nor the emptiness check sees it; only comparing the toplevel does.
    3. **The listing must be whole.** A zero exit with nothing on stdout is what
       an empty or foreign index looks like, and a 0-byte manifest tells the
       copy that this repository ships nothing.
    """
    toplevel = _git_in_source("rev-parse", "--show-toplevel")
    if toplevel is None or toplevel.returncode != 0:
        return None
    named = toplevel.stdout.decode("utf-8", "surrogateescape").strip()
    if not named or Path(named).resolve() != REPO_ROOT.resolve():
        return None
    listing = _git_in_source("ls-files", "--cached", "-z")
    if listing is None or listing.returncode != 0 or not _is_complete(listing.stdout):
        return None
    return listing.stdout


def _record_population(destination: Path) -> None:
    """Write the source checkout's tracked paths into the copy, or refuse to build.

    **A tree whose population cannot be recorded raises rather than degrading**,
    and that is a decision worth stating because the alternative looks kinder.
    Printing a warning and letting the copy fall back to its name-based guess
    means every verdict in the batch is computed against a population the real
    gate does not have -- 78 scanned files fewer on the corpus branch, about a
    third of it -- while each verdict still reads as an ordinary KILLED or
    SURVIVED. Nothing downstream can tell. The harness already refuses to build
    a tree whose virtualenv it cannot make; a tree whose *suite* it cannot make
    honest is the same kind of refusal, and ``_prepare_mode`` already unwinds
    the work root on ``HarnessError``.

    The one case that is not a degrade: a copy of a tree that was itself
    prepared carries the manifest its source carried, which lists the same
    files. That is kept, and said out loud on stderr -- ``--prepare-tree`` puts
    the tree's path on stdout and nothing else, so commentary that lands there
    would be captured by ``$(...)`` and break the caller's ``cd``.

    Written through a temporary name and renamed into place, because the reader
    cannot distinguish a manifest that is short from one that is truncated
    except by its terminator, and the cheapest way to never write a short one is
    to never write into the name at all.
    """
    listing = _tracked_paths()
    if listing is not None:
        staging = destination / f"{_POPULATION_NAME}.partial"
        staging.write_bytes(listing)
        staging.replace(destination / _POPULATION_NAME)
        return

    carried = destination / _POPULATION_NAME
    if carried.is_file() and _is_complete(carried.read_bytes()):
        _note(f"{destination}: kept the population its source recorded; git could not be asked")
        return

    raise HarnessError(
        f"could not record the population for {destination}: `git ls-files` did not answer "
        f"for {REPO_ROOT}, and no manifest came with the copy. The suite inside it would "
        "silently scan a different set of files than the gate this batch stands in for."
    )


def _lend_git_objects(destination: Path) -> None:
    """Give the copy a repository of its own, borrowing the source's objects.

    **Why a copy needs one at all.** ``_COPY_IGNORE`` drops ``.git`` and
    :func:`_record_population` hands the suite a path list instead, which is
    enough for every rule that reads a *path* or the bytes in the working tree.
    It is not enough for a rule that needs to ask git something a path list
    cannot answer.

    **The population, and how to re-derive it rather than recount it by hand.**
    Three hand-audits (four members 2026-08-31, five at #679, seven at #788, all
    under a narrower key than the one below) each missed members the next audit
    found, which is why this docstring now states a *key* and a *command*
    instead of a number to keep re-typing:

    Key: every test node -- or, for a module that cannot even be collected, the
    module itself -- whose outcome under a gitless ``--prepare-tree`` copy
    differs from its outcome under a ``--with-git`` twin of the same commit.

    Command: from a plain clone (``--with-git`` refuses inside a linked
    worktree or a bare checkout), build one tree of each kind at the same
    commit::

        uv run python tools/mutate.py --prepare-tree --work-dir <bare-dir> \\
            --file <f> --old <a> --new <b> --label bare
        uv run python tools/mutate.py --prepare-tree --with-git --work-dir <git-dir> \\
            --file <f> --old <a> --new <b> --label wg

    then run each freshly prepared tree once (a stale ``.pyc`` left from an
    earlier run is a recorded source of a false verdict) with::

        sh <dir>/tree-0/.mutate-run -q -rA --tb=no --continue-on-collection-errors

    (the last flag matters: one member below is a collection error, and without
    it pytest aborts before running anything else) and diff the PASSED / FAILED
    / SKIPPED / ERROR lines.

    Measured 2026-09-25, PR #802 -- 25 members:

    - **Skip under the gitless tree, pass under ``--with-git`` (5):**
      ``test_dogfood_corpus_governance.py::test_every_pinned_body_is_byte
      _identical_to_its_source_anchor_commit`` (``git cat-file blob
      <commitSha>:<filePath>``); ``test_root_corpus_applies.py::test_the
      _committed_root_corpus_applies_cleanly_to_an_empty_store`` (``git
      ls-files``); ``test_git_trailer_source.py::test_frozen_4c4a784_pins
      _the_parsed_corpus`` (a second, independent blob read); and
      ``test_premise_check_verification.py``'s two ``test_name`` pins (#788),
      which check :func:`premise_verify.git_repository_present` before a
      ``git grep`` they otherwise drive directly. A sibling in
      ``test_git_trailer_source.py``, ``test_live_origin_main_accounts_for
      _every_trailer_loss_free``, reads ``refs/remotes/origin/main`` and skips
      under both trees in *this* measurement, because the clone this was
      re-derived from carries no ``origin`` tracking ref -- its own guard
      already states that dependency, so it stays a member on that word
      rather than on this diff.
    - **Fail under the gitless tree, pass under ``--with-git`` (19):**
      ``test_port_count_row_claims.py``'s two ``git grep``/``git ls-files
      --cached`` tests (#679) -- a bare ``assert completed.returncode in
      (0, 1)``, not a git-shaped SKIP, so a gitless copy fails rather than
      skips; four of ``test_phase0_exit_records.py``'s tests, each reading
      ``git ls-files``/``git grep`` for an ADR, roadmap or README count with
      no git-shaped guard of its own; five of ``test_corpus_fixture
      _consistency.py``'s tests, reading tracked-path state to check the eval
      corpus's source anchors and links; and 8 of ``test_census_audits_run
      .py``'s 11 gitless failures (#527) -- the remaining 3 (``[sha_anchors]``
      on all three parametrized functions) persist even under ``--with-git``,
      a narrower and separate concern from #527's own scope, not fixed here.
    - **Errors at collection under the gitless tree, collects under
      ``--with-git`` (1):** ``tests/ci/test_core_paths_filter_covers_reads.py``
      runs ``git ls-files`` at module scope with ``check=True``; a gitless
      copy raises ``CalledProcessError`` there and pytest reports
      "Interrupted: 1 error during collection" for the whole run, not a
      per-test outcome the skip-or-fail taxonomy above had a word for.

    In a copy without this flag: a mutation whose only killer is one of the
    five *skip*-type members above comes back SURVIVED from a harness that
    never ran the test that holds it, and the reader has no way to tell that
    verdict from a real one. Every *fail*-type member and the collection error
    instead set pytest's own exit code nonzero regardless of what mutation, if
    any, is in the tree -- ``mutate_run._recognised_summary`` reads either
    shape (``... failed ...`` or ``1 error in Ns``) as a real summary line, so
    the *unmutated control* comes back red the same way, which
    :func:`_verdict_mode` already treats as voiding every KILLED verdict in
    that batch. The fail-type and collection-error members therefore cost a
    batch rather than mislead about a mutation, and only once someone reads
    the ``control-red`` flag rather than the KILLED verdicts underneath it.

    **Why objects are lent rather than copied.** Measured 2026-08-31, on two
    machines: a scratch clone and this machine's own checkout root both copy
    to ~13 MB excluding ``.git``/``.venv`` (``du -sk``), against a working
    developer checkout carrying other agents' ``.claude/worktrees/`` and
    machine-local ``.theurian/`` knowledge -- neither filtered by
    ``_COPY_IGNORE`` -- measured at ~124 MB the same day. Both figures grow
    with the corpus, the test suite and how a given machine has been used, so
    the *ratio* between source and copy is not the durable claim; the figure
    that held on every machine measured is ``objects/info/alternates`` making
    every object in the source readable from the copy without moving a byte,
    confirmed at 104 KB actually copied into each tree's own ``.git``
    (``du -sk``, same date) regardless of how large the source or the working
    copy is. The harness's cost claim is load-bearing (see ``_COPY_IGNORE``),
    and 104 KB per tree is the part of it this flag must not move. The index
    and refs are small enough to copy outright.

    **The copy still answers for itself.** The borrowed directory is objects
    only -- content-addressed, so nothing in it can name the source's paths.
    ``HEAD``, the refs and the index are the copy's own, and its worktree is the
    copy, so ``ls-files`` reports the source's *tracked set* against the copy's
    *bytes*, which is exactly what the rules want. Nothing here writes to the
    source, and no rule in the suite runs a git command that would.

    **The source's object store must outlive the batch.** Objects are lent, not
    copied, so a source-side ``git gc --prune=now`` (or any other history
    rewrite) that runs *during* a batch can remove an object a lent copy still
    references. Do not run one against ``REPO_ROOT`` while a batch using
    ``--with-git`` is in flight.
    """
    git_dir = REPO_ROOT / ".git"
    if not git_dir.is_dir():
        raise HarnessError(
            f"--with-git needs a plain repository at {git_dir}; a linked worktree or a "
            "bare checkout does not carry the index this lends. Two options: drop "
            "--with-git and accept that the population it unblocks (this function's own "
            "docstring measures and dates it) does not run; or run the batch from the "
            "plain checkout this worktree belongs to -- its own committed history and "
            "working tree, not a fresh clone or another worktree, both of which lose "
            "whatever is uncommitted or untracked here (see this module's docstring), so "
            "neither is offered as a substitute."
        )

    version_probe = _git_in_source("config", "--get", "core.repositoryformatversion")
    format_version = (
        version_probe.stdout.decode("utf-8", "replace").strip()
        if version_probe is not None and version_probe.returncode == 0
        else "0"
    )
    if format_version != "0":
        raise HarnessError(
            f"--with-git only lends a repositoryformatversion=0 source; {git_dir} is format "
            f"{format_version!r}, a format this lend does not reproduce. A non-zero format "
            "declares an extension this function does not read, and more than one sets "
            "format 1 for a different reason -- a --object-format=sha256 repository (a "
            "different object hash algorithm) and a reftable refs backend (plain SHA-1 "
            "objects, but refs stored outside refs/ and packed-refs) both do, and this "
            "hardcoded config would handle neither correctly. Drop --with-git and accept "
            "that the population it unblocks (this function's own docstring measures and "
            "dates it) does not run, or run the batch against a "
            "repositoryformatversion=0 clone of this source instead."
        )

    borrowed = destination / ".git"
    (borrowed / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (borrowed / "objects" / "info" / "alternates").write_text(
        f"{(git_dir / 'objects').resolve()}\n", encoding="utf-8"
    )
    (borrowed / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n",
        encoding="utf-8",
    )
    for name in ("HEAD", "index", "packed-refs", "shallow"):
        source = git_dir / name
        if source.is_file():
            shutil.copy2(source, borrowed / name)
    if (git_dir / "refs").is_dir():
        shutil.copytree(git_dir / "refs", borrowed / "refs", dirs_exist_ok=True)
    if not (borrowed / "index").is_file():
        raise HarnessError(f"--with-git found no index in {git_dir}; the copy could not be asked")


def _build_tree(destination: Path, cache_dir: Path, *, with_git: bool = False) -> Path:
    """Copy the checkout and give the copy its own virtualenv."""
    shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(REPO_ROOT, destination, ignore=_COPY_IGNORE, symlinks=True)
    _record_population(destination)
    if with_git:
        _lend_git_objects(destination)
    completed = subprocess.run(  # noqa: S603 - argv is harness-owned, never user input
        [_uv(), "sync", "--frozen"],
        cwd=destination,
        env=_child_env(destination, cache_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise HarnessError(f"uv sync failed in {destination}:\n{completed.stderr[-2000:]}")
    marker = destination / ".venv/lib"
    if not marker.exists():
        raise HarnessError(f"no virtualenv materialised in {destination}")
    return destination


def _report(outcome: Outcome) -> None:
    """Print one result immediately.

    ``flush`` is not decoration: a batch runs for many minutes and its output is
    usually being read through a pipe, where Python block-buffers and nothing
    appears until the very end.
    """
    suffix = {
        "SURVIVED": " (suite GREEN -- nothing holds this)",
        "KILLED": " (suite RED)",
        "HUNG": " (suite NEVER FINISHED -- it cannot go RED for this)",
        "control-green": " (baseline GREEN)",
        "control-red": " (baseline RED -- every KILLED below is meaningless)",
        "ERROR": " (the run proves nothing)",
    }.get(outcome.verdict, "")
    print(f"{outcome.label:44s} {outcome.verdict}{suffix}  {outcome.seconds:6.1f}s", flush=True)
    print(f"{'':44s} {outcome.summary}", flush=True)
    for failure in outcome.failures[:6]:
        print(f"{'':44s}   {failure[:120]}", flush=True)


def _cache_dir() -> Path:
    """uv's cache, resolved before ``HOME`` is moved, so children stay warm."""
    return Path(os.environ.get("UV_CACHE_DIR") or Path.home() / ".cache/uv")


def _work_root(options: Options) -> Path:
    """Where the copies live -- anywhere but inside the thing being copied.

    ``copytree`` snapshots the source before it creates the destination, so a
    ``--work-dir`` under the checkout survives the first tree and then copies
    ``tree-0`` into ``tree-1``. ``--prepare-tree`` makes ``--work-dir`` worth
    reaching for, which is what puts this within reach.
    """
    if options.work_dir is None:
        return Path(tempfile.mkdtemp(prefix="theurian-mutate-"))
    root = options.work_dir.resolve()
    if root == REPO_ROOT or REPO_ROOT in root.parents:
        raise HarnessError(f"--work-dir must be outside {REPO_ROOT}; the trees are copies of it")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _execute(mutations: tuple[Mutation, ...], options: Options) -> list[Outcome]:
    cache_dir = _cache_dir()
    root = _work_root(options)
    workers = max(1, min(options.workers, len(mutations)))
    print(f"building {workers} isolated tree(s) under {root}", flush=True)

    trees: queue.Queue[Path] = queue.Queue()
    try:
        for index in range(workers):
            trees.put(_build_tree(root / f"tree-{index}", cache_dir, with_git=options.with_git))

        outcomes: list[Outcome] = []

        def task(mutation: Mutation) -> Outcome:
            tree = trees.get()
            try:
                return _run_one(tree, mutation, options, cache_dir)
            finally:
                trees.put(tree)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(task, item): item for item in mutations}
            for future in concurrent.futures.as_completed(futures):
                mutation = futures[future]
                try:
                    outcome = future.result()
                except HarnessError as error:
                    outcome = Outcome(
                        label=mutation.label,
                        verdict="ERROR",
                        suite_green=None,
                        seconds=0.0,
                        summary=str(error),
                    )
                _report(outcome)
                outcomes.append(outcome)
                _persist(outcomes, options)
        return outcomes
    finally:
        if options.keep_trees:
            print(f"trees kept at {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)


def _batch_options(options: Options) -> dict[str, object]:
    """The flags that decide what a verdict in this batch *means*.

    Not every field of :class:`Options`: ``json_path``, ``work_dir`` and
    ``keep_trees`` say where the run put its files, which changes nothing about
    how a KILLED or a SURVIVED should be read. These six do -- and ``deselect``
    most of all, because it is the one that makes the batch's verdicts cover
    less than the whole suite.
    """
    return {
        "workers": options.workers,
        "failFast": options.fail_fast,
        "control": options.control,
        "timeout": options.timeout,
        "withGit": options.with_git,
        "deselect": list(options.deselect),
    }


def _persist(outcomes: list[Outcome], options: Options) -> None:
    """Write after every result, so a long batch is inspectable while it runs.

    **The document is an object, not the bare list it used to be** (#566). The
    list carried the verdicts and nothing about the run that produced them, so a
    batch that subtracted tests with ``--deselect`` wrote a file whose "0
    SURVIVED" is a stronger claim than the run made -- and the caveat lived only
    on a terminal line that has scrolled away by the time anyone reads the JSON.
    Anything that reads these files takes ``["outcomes"]`` now; nothing in this
    repository did, checked with
    ``git grep -n '_persist\\|asdict(outcome)' -- tools tests packages``, which
    finds only this function and its one call site.
    """
    if options.json_path is None:
        return
    document = {"options": _batch_options(options), "outcomes": [asdict(o) for o in outcomes]}
    payload = json.dumps(document, indent=2, ensure_ascii=False)
    options.json_path.write_text(payload + "\n", encoding="utf-8")


def _note(line: str = "") -> None:
    """Prepared-tree commentary goes to stderr; only the path goes to stdout."""
    print(line, file=sys.stderr, flush=True)


def _write_runner(tree: Path, cache_dir: Path) -> Path:
    """Drop a launcher into the prepared tree.

    The environment is the point: no inherited virtualenv, and ``HOME``,
    ``THEURIAN_DATA_DIR`` and ``UV_CACHE_DIR`` as the verdict path sets them.
    Its ``PYTHONDONTWRITEBYTECODE=1`` is no stale-``.pyc`` guard for editing and
    re-running one tree: a test that starts Python with a scrubbed environment
    writes ``.pyc`` anyway. Use a freshly prepared tree per perturbation, or the
    verdict path, which clears ``__pycache__`` around each edit.
    """
    quoted = {
        "tree": shlex.quote(str(tree)),
        "home": shlex.quote(str(tree / ".mutate-home")),
        "data": shlex.quote(str(tree / ".mutate-data")),
        "cache": shlex.quote(str(cache_dir)),
    }
    script = tree / _RUNNER_NAME
    script.write_text(
        "#!/bin/sh\n"
        "# Generated by tools/mutate.py --prepare-tree.\n"
        "# Runs pytest inside this prepared copy, with the verdict path's HOME,\n"
        "# data dir and uv cache. Any pytest arguments are passed straight through.\n"
        f"cd {quoted['tree']} || exit 1\n"
        "exec env -u VIRTUAL_ENV -u PYTHONHOME -u PYTHONPATH \\\n"
        "    PYTHONDONTWRITEBYTECODE=1 \\\n"
        f"    HOME={quoted['home']} \\\n"
        f"    THEURIAN_DATA_DIR={quoted['data']} \\\n"
        f"    UV_CACHE_DIR={quoted['cache']} \\\n"
        '    uv run --frozen --no-sync pytest -p no:randomly -p no:cacheprovider "$@"\n',
        encoding="utf-8",
    )
    return script


def _single_mutation(args: argparse.Namespace) -> Mutation | None:
    """The one mutation a prepared tree will hold, or ``None`` for a clean tree."""
    if not args.spec and not args.file:
        return None
    mutations = _mutations_from(args)
    if len(mutations) != 1:
        raise HarnessError(
            f"--prepare-tree holds one mutation; this spec has {len(mutations)}. "
            "Prepare them one at a time, or drop --prepare-tree to run the batch."
        )
    return mutations[0]


def _apply_to_prepared(tree: Path, mutation: Mutation | None) -> tuple[Applied, ...] | None:
    """Apply the mutation and prove it did not land in the real checkout."""
    if mutation is None:
        return None
    before = _digest_targets((mutation,))
    landed = _apply(tree, mutation)
    strayed = _changed_targets(before, _digest_targets((mutation,)))
    if strayed:
        raise HarnessError(f"the mutation wrote to {REPO_ROOT}, not to the copy: {strayed[0]}")
    return landed


def _describe_prepared(
    tree: Path,
    root: Path,
    mutation: Mutation | None,
    land: tuple[Applied, ...] | None,
    deselect: tuple[str, ...] = (),
) -> None:
    _note("prepared tree ready -- nothing has been run in it")
    if deselect:
        # Said out loud rather than honoured. A prepared tree runs whatever
        # selection its user types, and pre-subtracting from that would quietly
        # change the answer to a question the harness is not the one asking.
        # Silence here would be worse than either: the flag was accepted.
        _note(f"  --deselect IGNORED in this mode ({len(deselect)} id(s)); the runner below")
        _note("             forwards its own arguments, so pass them to it directly")
    _note(f"  path       {tree}")
    if mutation is not None and land:
        _note(f"  mutation   {mutation.label}")
        for edit, applied in zip(mutation.edits, land, strict=True):
            _note(f"  applied    {edit.path}  {applied.before[:12]} -> {applied.mutated[:12]}")
    else:
        _note("  mutation   none -- this is an unmutated baseline copy")
    _note("run any selection inside it, as many times as you like:")
    _note(f"  sh {shlex.quote(str(tree / _RUNNER_NAME))} <pytest args>")
    _note("left in place -- name it in your report; the orchestrator removes it:")
    _note(f"  {shlex.quote(str(root))}")
    _note(
        "a selection tells you whether *that* test catches it. Only the verdict "
        "path -- this tool without --prepare-tree -- tells you whether anything does."
    )


def _prepare_mode(args: argparse.Namespace, options: Options) -> int:
    """Build one mutated tree, hand back its path, and run nothing."""
    mutation = _single_mutation(args)
    cache_dir = _cache_dir()
    root = _work_root(options)
    try:
        tree = _build_tree(root / "tree-0", cache_dir, with_git=options.with_git)
        land = _apply_to_prepared(tree, mutation)
    except HarnessError:
        shutil.rmtree(root, ignore_errors=True)
        raise
    _write_runner(tree, cache_dir)
    _describe_prepared(tree, root, mutation, land, options.deselect)
    print(tree)
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tools/mutate.py",
        description="Apply source mutations and report which ones the suite fails to catch.",
    )
    parser.add_argument("--spec", help="JSON list of {label, file, old, new}")
    parser.add_argument("--file", help="repository-relative source file to mutate")
    parser.add_argument("--old", help="exact text to replace; must occur exactly once")
    parser.add_argument("--new", help="replacement text")
    parser.add_argument("--old-file", help="read --old from this file (multi-line anchors)")
    parser.add_argument("--new-file", help="read --new from this file")
    parser.add_argument("--label", help="name for the single inline mutation")
    parser.add_argument("--workers", type=int, default=4, help="isolated trees to run across")
    parser.add_argument(
        "--no-fail-fast",
        dest="fail_fast",
        action="store_false",
        help="walk the whole suite even once a test has failed",
    )
    parser.add_argument(
        "--no-control",
        dest="control",
        action="store_false",
        help="skip the unmutated baseline run (not recommended)",
    )
    parser.add_argument(
        "--deselect",
        action="append",
        default=[],
        metavar="NODEID",
        help=(
            "remove one node id from every run in the batch, control included -- for a "
            "test this MACHINE cannot pass (a bound port, no network), never to narrow "
            "the question. Repeatable. Printed with the summary. Ignored by "
            "--prepare-tree, whose runner takes pytest arguments of its own"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=(
            "seconds one suite run may take before it is called hung; "
            f"default scales with --workers, from {_default_timeout(1)}s at one worker "
            f"to {_default_timeout(4)}s at four"
        ),
    )
    parser.add_argument("--json", dest="json_path", help="write results here after every mutation")
    parser.add_argument("--work-dir", help="where to build the isolated trees")
    parser.add_argument("--keep-trees", action="store_true", help="do not delete the copies")
    parser.add_argument(
        "--with-git",
        action="store_true",
        help=(
            "give each copy a .git that borrows the source's objects, so the "
            "population _lend_git_objects's docstring measures and dates runs for "
            "real instead of skipping, failing, or -- for one module -- never "
            "collecting"
        ),
    )
    parser.add_argument(
        "--prepare-tree",
        action="store_true",
        help=(
            "build and mutate one tree, print its path to stdout, run nothing "
            "and delete nothing -- for iterating on a single test"
        ),
    )
    return parser.parse_args(argv)


def _report_summary(outcomes: list[Outcome], elapsed: float, options: Options) -> None:
    """The block a reader pastes into a PR, so what was *not* run belongs in it.

    Every deselected node id is named here rather than only at the invocation.
    A summary is what survives into a review comment, and one that says
    "12 KILLED, 0 SURVIVED" while three tests were subtracted from every run is
    a stronger claim than the batch made. The line is printed only when
    something was deselected, so the ordinary batch's output does not move.
    """
    survivors = [item for item in outcomes if item.verdict == "SURVIVED"]
    hung = [item for item in outcomes if item.verdict == "HUNG"]
    print(
        f"\n{len(outcomes)} run(s) in {elapsed:.1f}s across {options.workers} worker(s): "
        f"{len(survivors)} SURVIVED, "
        f"{len(hung)} HUNG, "
        f"{len([i for i in outcomes if i.verdict == 'KILLED'])} KILLED, "
        f"{len([i for i in outcomes if i.verdict == 'ERROR'])} ERROR"
    )
    if options.deselect:
        print(
            "  deselected from every run, control included: "
            f"{', '.join(options.deselect)}  -- no verdict here covers them"
        )
    for survivor in survivors:
        print(f"  SURVIVED  {survivor.label}")
    for item in hung:
        print(
            f"  HUNG      {item.label}  -- the suite cannot report this as a failure "
            f"(timeout {options.timeout}s)"
        )


def _timed_out_control(outcomes: list[Outcome]) -> Outcome | None:
    """The unmutated baseline, when it ran out of clock rather than finishing.

    Returned rather than answered yes/no, because "it timed out" is not on its
    own enough to name a remedy: a suite killed by the clock may have been
    perfectly green up to that moment or may already have printed ``FAILED``,
    and those two need opposite advice. The caller reads ``failures`` to tell
    them apart -- the same discriminator :func:`mutate_run._hung_summary` uses
    one layer down.

    Both cases end the batch at exit 2 and neither yields a usable verdict, so
    the exit code cannot tell any of this apart on its own.
    """
    for item in outcomes:
        if item.label == _CONTROL_LABEL and item.timed_out:
            return item
    return None


def _verdict_mode(args: argparse.Namespace, options: Options) -> int:
    """Run the whole suite per mutation and report KILLED / SURVIVED."""
    mutations = _mutations_from(args)
    if options.control:
        mutations = (Mutation(_CONTROL_LABEL, None, "", ""), *mutations)

    before_targets = _digest_targets(mutations)
    before_status = _porcelain_entries()
    started = time.monotonic()
    outcomes = _execute(mutations, options)
    elapsed = time.monotonic() - started

    # Printed before the integrity verdict, not after: the old order threw the
    # whole summary away whenever the checkout check tripped, which is exactly
    # when someone most needs to see that the verdicts themselves were fine.
    _report_summary(outcomes, elapsed, options)
    if _report_checkout(mutations, before_targets, before_status):
        return 2
    if any(item.verdict == "control-red" for item in outcomes):
        print("the unmutated control was RED: no KILLED verdict here means anything")
        print(
            "  if the failing test is one this MACHINE cannot pass -- a bound port, "
            "no network -- name it with --deselect and run again"
        )
        return 2
    if any(item.verdict == "ERROR" for item in outcomes):
        # A control that timed out lands here, not in `control-red` above: a
        # hung run produces no verdict at all. Said out loud because the two
        # look alike in a summary and only one of them means the tree is broken
        # -- see `_hung_summary`, which puts "timed out" on the line itself.
        #
        # Two remedies, and the wrong one costs the timeout again to find out.
        # A suite can print `FAILED` and *then* run past the clock, and telling
        # that operator to raise --timeout is advice that cannot work: the
        # baseline is red whatever the bound. `failures` is what separates them.
        timed_out = _timed_out_control(outcomes)
        if timed_out is not None and timed_out.failures:
            print(
                f"the unmutated control was already RED when it ran out of clock at "
                f"{options.timeout}s: raising --timeout will not fix it. Fix the tree, or "
                "--deselect a test this MACHINE cannot pass"
            )
            for failure in timed_out.failures[:6]:
                print(f"  {failure[:120]}")
        elif timed_out is not None:
            print(
                f"the unmutated control did not finish within {options.timeout}s: the tree is "
                "not RED, the clock ran out. Raise --timeout or lower --workers"
            )
        return 2
    return 1 if any(item.verdict in {"SURVIVED", "HUNG"} for item in outcomes) else 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    workers = int(args.workers)
    options = Options(
        workers=workers,
        fail_fast=bool(args.fail_fast),
        control=bool(args.control),
        timeout=int(args.timeout) if args.timeout is not None else _default_timeout(workers),
        keep_trees=bool(args.keep_trees),
        json_path=Path(args.json_path) if args.json_path else None,
        work_dir=Path(args.work_dir) if args.work_dir else None,
        with_git=bool(args.with_git),
        deselect=tuple(args.deselect),
    )
    try:
        if args.prepare_tree:
            return _prepare_mode(args, options)
        return _verdict_mode(args, options)
    except HarnessError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception:
        # Last resort: anything that reaches here is a bug in the harness, not
        # a verdict. Uncaught, Python's default exit code for this is 1 --
        # indistinguishable from the documented "at least one survived",
        # which is the exact false signal this tool exists to prevent.
        traceback.print_exc(file=sys.stderr)
        print("error: the harness raised an exception it did not anticipate", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
