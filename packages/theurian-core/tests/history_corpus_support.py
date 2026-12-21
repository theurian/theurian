"""ADR-0042 *Compliance* item 1's corpora, built through real migrations and the CLI.

``declare`` separates H from H⁻: whether each declaring operation carries
``historyDisclosure: disclosable`` and, on ``deprecateItem``, the
``expectedRevision`` decision 3.2 requires beside it. ``withheld`` separates H
from E: whether rows (a) to (i), (j)'s and (k)'s withheld rows, and every
relation and alias naming them are written. Declarations travel in migrations,
so the corpus does too, through the CLI.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import pytest
import review_candidate_fixtures as review
from fakes.clock import FrozenClock
from git_harness import commit_migrations
from migration_fixtures import body_pin
from review_candidate_project import commit_one, git, land_and_build, runner
from typer.testing import Result

from theurian.application.project_service import ProjectPaths, ProjectRegistry, read_active_state
from theurian.cli.context import composed_clock
from theurian.cli.main import app

PROJECT: Final = "history"
SECRET: Final = "AKIAIOSFODNN7EXAMPLE"  # noqa: S105 - AWS's published example key, not a credential
BUILT_AT: Final = datetime(2026, 9, 1, tzinfo=UTC)

A: Final = "history.a"
B: Final = "history.b"
C: Final = "history.c"
HUB: Final = "history.k-hub"
#: Row (k)'s admitted set, which E keeps; ``HUB`` lists them interleaved with row (k)'s withheld.
ADMITTED_K: Final = tuple(f"history.k-0{n}" for n in (1, 3, 5, 7))
ALIAS: Final = "history.alias-of-b-bare"
ABSENT: Final = "history.absent"
#: Row (j): N withheld successors of B, ``history.b-w1`` onward, whose ids sort ahead of C's.
WITHHELD_SUCCESSORS: Final = 5
F: Final = "history.f-confidential"
SIDEWAYS: Final = "history.i-sideways"

#: Row letter to the withheld items it adds and the status each ends in. Row (h) is
#: A's first revision, which A's second replaces, not an item.
ROWS: Final[dict[str, dict[str, str]]] = {
    "a": {"history.a-undeclared": "deprecated"},
    "b": {"history.b-bare": "deprecated"},
    "c": {"history.c-through-a": "deprecated"},
    "d": {"history.d-inplace": "rejected", "history.d-named": "rejected"},
    "e": {
        "history.e-revision": "superseded",
        "history.e-inplace": "superseded",
        "history.e-deprecate": "deprecated",  # (a)'s shape, its successor B mid-chain
    },
    "f": {F: "deprecated"},
    "g": {
        "history.g-deprecate": "deprecated",
        "history.g-upsert": "superseded",
        "history.g-restore": "deprecated",
        "history.g-approved": "deprecated",
        "history.g-inplace": "superseded",
        "history.g-reordered": "superseded",
    },
    "i": {SIDEWAYS: "deprecated"},
    "j": {f"history.b-w{n}": "rejected" for n in range(1, WITHHELD_SUCCESSORS + 1)},
    "k": {"history.k-02": "rejected", "history.k-04": "deprecated", "history.k-06": "superseded"},
}
WITHHELD: Final = {item: status for row in ROWS.values() for item, status in row.items()}
ITEMS: Final = (A, B, C, HUB, *ADMITTED_K, *WITHHELD)
#: Written at the status they end in; every other withheld row starts ``approved``.
BORN_WITHHELD: Final = {"history.d-named", *ROWS["j"], *ROWS["k"]}

_DISCLOSABLE: Final = "    historyDisclosure: disclosable\n"


def rid(item: str, number: int) -> str:
    """Revision ``number`` of ``item``: one id in every corpus, whatever it omits."""
    return f"01KR{ITEMS.index(item):020d}{number:02d}"


class CorpusRefusedError(Exception):
    """A CLI step exited non-zero; the message carries the command and its output."""


class _Script:
    """The migration set, one document per step, ``withheld=False`` dropping held steps."""

    def __init__(self, *, declare: bool, withheld: bool) -> None:
        self.declare = declare
        self.withheld = withheld
        self.steps: dict[int, list[str]] = {}
        self.bodies: dict[str, str] = {}
        self._step = 0
        self._held = False

    def at(self, step: int, *, held: bool) -> None:
        self._step, self._held = step, held

    def _add(self, text: str) -> bool:
        if self._held and not self.withheld:
            return False
        self.steps.setdefault(self._step, []).append(text)
        return True

    def create(self, item: str) -> None:
        self._add(
            f"  - op: createItem\n    itemId: {item}\n    kind: architecture\n"
            f"    namespace: backend\n    owner: platform-team\n"
            f"    sensitivity: {_level(item)}\n"
        )

    def revise(  # noqa: PLR0913 -- one keyword per way a revision write differs
        self,
        item: str,
        number: int,
        status: str,
        *,
        expected: int | None = None,
        declared: bool = False,
        planted: bool | Literal["body"] = True,
    ) -> None:
        """``planted="body"`` plants the body alone, leaving the title and anchor clean."""
        revision = rid(item, number)
        marker = f" {SECRET}" if planted else ""
        label, key = (marker, f"?key={SECRET}") if planted is True else ("", "")
        body = f"# {item}\n\n{item} revision {number}, kept as history.{marker}\n"
        text = (
            f"  - op: upsertRevision\n    itemId: {item}\n    revisionId: {revision}\n"
            + ("" if expected is None else f"    expectedRevision: {rid(item, expected)}\n")
            + (_DISCLOSABLE if declared and self.declare else "")
            + f"    contentFile: ../knowledge/history/{revision}.md\n"
            f"    contentSha256: {body_pin(body)}\n"
            f'    metadata:\n      title: "{item} r{number}{label}"\n'
            f"      contentType: text/markdown\n      kind: architecture\n"
            f"      namespace: backend\n      status: {status}\n      owner: platform-team\n"
            f"      trustLevel: reviewed\n      sensitivity: {_level(item)}\n"
            f"      sourceAnchors:\n        - provider: git\n"
            f'          sourceUri: "git://demo/{item}.md{key}"\n'
        )
        if self._add(text):
            self.bodies[revision] = body

    def deprecate(
        self, item: str, *, by: str | None = None, declared_over: int | None = None
    ) -> None:
        """``declared_over`` is the revision a declaring ``deprecateItem`` names (decision 3.2)."""
        text = f'  - op: deprecateItem\n    itemId: {item}\n    reason: "retired {SECRET}"\n'
        if by is not None:
            text += f"    supersededBy: {by}\n"
        if declared_over is not None and self.declare:
            text += f"    expectedRevision: {rid(item, declared_over)}\n{_DISCLOSABLE}"
        self._add(text)

    def restore(self, item: str) -> None:
        self._add(f"  - op: restoreItem\n    itemId: {item}\n")

    def reclassify(self, item: str, sensitivity: str) -> None:
        self._add(
            f"  - op: changeSensitivity\n    itemId: {item}\n    sensitivity: {sensitivity}\n"
            f"    reason: reclassified\n"
        )

    def relate(self, source: str, relation: str, target: str, *, planted: bool = True) -> None:
        note = f'    note: "{SECRET}"\n' if planted else ""
        self._add(
            f"  - op: addRelation\n    sourceItemId: {source}\n    relationType: {relation}\n"
            f"    targetItemId: {target}\n{note}"
        )

    def alias(self, alias: str, item: str) -> None:
        self._add(f"  - op: addAlias\n    alias: {alias}\n    itemId: {item}\n")

    def documents(self, keep: Callable[[int], bool]) -> dict[str, str]:
        return {
            f"01KH{step:022d}-step-{step}.yaml": (
                f"apiVersion: theurian.dev/v1\nid: 01KH{step:022d}\n"
                f"createdAt: 2026-08-0{step}T10:00:00+00:00\nauthor: engineer@example.com\n"
                f"operations:\n{''.join(ops)}"
            )
            for step, ops in self.steps.items()
            if keep(step)
        }


def _level(item: str) -> str:
    return "confidential" if item == F else "internal"


def _script(*, declare: bool, withheld: bool) -> _Script:  # noqa: PLR0915 -- the corpus, row by row
    s = _Script(declare=declare, withheld=withheld)
    s.at(1, held=True)
    s.create(A)
    s.revise(A, 1, "approved")  # row (h)

    s.at(2, held=False)
    s.create(A)
    s.revise(A, 2, "approved", expected=1 if withheld else None)
    s.create(B)
    s.revise(B, 1, "approved", planted=False)
    s.create(C)
    s.revise(C, 1, "approved")  # the plant both corpora serve
    for item in (HUB, *ADMITTED_K):
        s.create(item)
        s.revise(item, 1, "approved", planted=False)
        if item != HUB:
            s.relate(HUB, "supersedes", item, planted=False)

    s.at(3, held=True)
    for item, status in WITHHELD.items():
        s.create(item)
        born = item in BORN_WITHHELD
        s.revise(item, 1, status if born else "approved", declared=item == "history.d-named")

    s.at(4, held=False)
    s.deprecate(A, by=B, declared_over=2)
    s.revise(B, 2, "superseded", expected=1, declared=True)
    s.relate(C, "supersedes", B)

    s.at(5, held=True)
    s.deprecate("history.a-undeclared", by=C)
    s.deprecate("history.b-bare", declared_over=1)
    s.deprecate("history.c-through-a", by="history.a-undeclared", declared_over=1)
    s.relate(C, "supersedes", "history.d-inplace")
    s.revise("history.d-inplace", 1, "rejected", declared=True)
    s.relate(C, "supersedes", "history.d-named")
    s.revise("history.e-revision", 2, "superseded", expected=1)
    s.revise("history.e-inplace", 1, "superseded")
    for item in ("history.e-revision", "history.e-inplace"):
        s.relate(C, "supersedes", item)
    s.deprecate("history.e-deprecate", by=B)
    for item in (F, "history.g-deprecate", "history.g-restore", "history.g-reordered"):
        s.deprecate(item, by=C, declared_over=1)
    for item in ("history.g-upsert", "history.g-approved", "history.g-inplace"):
        s.revise(item, 2, "superseded", expected=1, declared=True)
        s.relate(C, "supersedes", item)
    s.deprecate(SIDEWAYS, declared_over=1)
    s.relate(SIDEWAYS, "related_to", C)
    for item in ROWS["j"]:
        s.relate(item, "supersedes", B)
    for item in ROWS["k"]:
        s.relate(HUB, "supersedes", item)
    s.alias(ALIAS, "history.b-bare")

    # Row (g)'s endings; g-reordered's declaration sorts before the revision that ends it.
    s.at(6, held=True)
    s.deprecate("history.g-deprecate")
    s.revise("history.g-upsert", 3, "superseded", expected=2)
    s.restore("history.g-restore")
    s.deprecate("history.g-restore")
    s.revise("history.g-approved", 3, "approved", expected=2)
    s.deprecate("history.g-approved")
    s.revise("history.g-inplace", 2, "superseded")
    s.revise("history.g-reordered", 2, "superseded", expected=1)
    return s


@dataclass(frozen=True)
class HistoryCorpus:
    registry: ProjectRegistry
    root: Path
    database: Path
    #: ``index build``'s payload; under ``index_after``, that step's build's, before the purge.
    index_build: dict[str, Any]
    #: The last ``migrate apply``'s ``indexPurge``.
    index_purge: dict[str, Any]
    export: Path
    #: Touches the review corpus's ``FILE_PATH``; parentless, so one sha in every corpus.
    fix_commit: str


def _cli(*args: str) -> dict[str, Any]:
    if args[:2] == ("migrate", "apply"):
        commit_migrations()
    result = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    if result.exit_code != 0:
        raise CorpusRefusedError(f"{' '.join(args)}: {result.stdout}{result.stderr}")
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


def _database(root: Path) -> Path:
    paths = ProjectPaths.of(root)
    active = read_active_state(paths)
    assert active is not None, "migrate apply built no canonical state"
    return paths.state / active.database_filename


@contextmanager
def _session(base: Path) -> Iterator[Path]:
    """In ``base``'s project root, with its own environment and the fixed clock."""
    root = base / PROJECT
    with pytest.MonkeyPatch.context() as patch, composed_clock(FrozenClock(BUILT_AT)):
        for name in ("HOME", "THEURIAN_DATA_DIR", "UV_TOOL_DIR", "UV_CACHE_DIR"):
            patch.setenv(name, str(base / name.lower()))
        for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            patch.setenv(name, BUILT_AT.isoformat())
        patch.chdir(root)
        yield root


def build_history_corpus(
    base: Path, *, declare: bool, withheld: bool, index_after: int | None = None
) -> HistoryCorpus:
    """Init, register, apply, build the index, export and land the review corpus, under ``base``.

    ``index_after`` builds the index after that step and applies the later steps after it
    with no rebuild, so only the withdrawal purge can take the rows they withdraw out of
    the index. After step 3 the withheld rows other than :data:`BORN_WITHHELD` are
    ``approved``; step 4 is the last step E⁻ holds.
    """
    assert index_after is None or index_after in _script(declare=declare, withheld=True).steps
    (base / PROJECT).mkdir(parents=True)
    script = _script(declare=declare, withheld=withheld)
    with _session(base) as root:
        git(root, "init", "-q", "-b", "main")
        # The collector's edges. C's comes from a parentless commit both corpora share: a
        # commit carrying C's ref that differed between them moved its `edgeId` and
        # evidence `commitSha` and `sourceUri` (measured). Row (i)'s comes from a child
        # commit only H has.
        commit_one(root, "src/history.py", "HISTORY = 1\n", f"history\n\nRefs: {C}\n")
        if withheld:
            commit_one(root, "src/history.py", "HISTORY = 2\n", f"i\n\nRefs: {SIDEWAYS}\n")
        _cli("init")
        # Under `block` the build that finds the served plant exits 6 (measured).
        (root / ".theurian/config.yaml").write_text("security:\n  secretScan: warn\n")
        knowledge = root / ".theurian/knowledge/history"
        knowledge.mkdir(parents=True)
        for revision, body in script.bodies.items():
            (knowledge / f"{revision}.md").write_text(body)
        migrations = root / ".theurian/migrations"
        last = max(script.steps) if index_after is None else index_after
        for name, text in script.documents(lambda step: step <= last).items():
            (migrations / name).write_text(text)
        _cli("project", "register", "--project-id", PROJECT)
        applied = _cli("migrate", "apply")
        index_build = _cli("index", "build")
        if index_after is not None:
            for name, text in script.documents(lambda step: step > last).items():
                (migrations / name).write_text(text)
            applied = _cli("migrate", "apply")
        database = _database(root)
        _cli("okf", "export", str(base / "okf"))
        fix = base / "fix"
        fix.mkdir()
        git(fix, "init", "-q", "-b", "main")
        fix_commit = commit_one(fix, review.FILE_PATH, "def retry():\n    pass\n", "fix retry")
        git(root, "fetch", "-q", str(fix), "main")
        registry = ProjectRegistry.default(base / "theurian_data_dir")
        land_and_build(registry, root, records=review.evidence_records(), withheld=frozenset())
    return HistoryCorpus(
        registry=registry,
        root=root,
        database=database,
        index_build=index_build,
        index_purge=applied["indexPurge"],
        export=base / "okf",
        fix_commit=fix_commit,
    )


_OPERATIONS: Final = json.loads(
    (Path(__file__).resolve().parents[3] / "schemas/migrations/migration.schema.json").read_text(
        encoding="utf-8"
    )
)["$defs"]

#: The strict xfail for a leg that builds H or E: only the build's refusal satisfies it,
#: until the schema admits the field (D2c).
UNTIL_THE_FIELD: Final = pytest.mark.xfail(
    not all(
        "historyDisclosure" in _OPERATIONS[op]["properties"]
        for op in ("opDeprecateItem", "opUpsertRevision")
    ),
    strict=True,
    raises=CorpusRefusedError,
    reason="ADR-0042 Compliance 1: the field lands in D2c",
)


def build_declared_corpus(base: Path, *, withheld: bool) -> HistoryCorpus:
    """H, or E with ``withheld=False``, failing a refusal that names no ``historyDisclosure``
    at an operation.

    The refusal echoes the whole operation (measured), so a declaring one refused for
    another reason names the field too and passes, as it did under #1282's guard.
    """
    try:
        return build_history_corpus(base, declare=True, withheld=withheld)
    except CorpusRefusedError as refused:
        if not all(
            part in str(refused) for part in (" is invalid at operations/", "historyDisclosure")
        ):
            pytest.fail(
                f"refused for something other than the loader refusing the field: {refused}"
            )
        raise


def apply_step(corpus: HistoryCorpus, write: Callable[[_Script], None]) -> None:
    """``migrate apply`` step 7's document, with what ``write`` adds to it; once per corpus,
    since a second call would rewrite that document after it was applied."""
    script = _Script(declare=True, withheld=True)
    script.at(7, held=False)
    write(script)
    with _session(corpus.root.parent) as root:
        for revision, body in script.bodies.items():
            (root / f".theurian/knowledge/history/{revision}.md").write_text(body)
        for name, text in script.documents(lambda _: True).items():
            (root / ".theurian/migrations" / name).write_text(text)
        _cli("migrate", "apply")


def cli(corpus: HistoryCorpus, *args: str) -> Result:
    """``theurian <args> --json`` in ``corpus``'s root and environment, whatever its exit."""
    with _session(corpus.root.parent):
        return runner.invoke(app, [*args, "--json"], catch_exceptions=False)
