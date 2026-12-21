"""How many places in the product can hand candidates to the gate (SEC-13, T-17a).

:data:`~theurian.application.retrieval_service.CandidateSource` is
``Callable[[Visibility], SearchOutcome]``, and its own docstring records what
that buys and — twice rewritten, because it was twice written larger — what it
does not. The signature makes the visibility *available* where candidates come
into existence. It cannot make it *used*: a closure may ignore its parameter, and
``admit(request, lambda _visible: precomputed)`` is a conforming source that
publishes a document the canonical store withholds. Not reasoned — measured,
against a real project whose index still held a deprecated document, twice in
Milestone 5 and recorded in two different files.

So what keeps a withheld row out of a response is not the type. It is that
**exactly one call site exists**, and that site is covered by tests which fail
when it stops ranking through its visibility. That count was true and enforced by
nothing, which is the same shape as a comment saying "do not call this twice".

The enumeration is pinned the way ``test_no_registered_tool_can_reach_a_canonical
_write`` pins its own (``tests/integration/test_mcp_tools.py``): against the
shipped source rather than against a naming convention, and with the expected set
spelled out so that adding to it is a decision someone makes rather than a
diff nobody notices.

**What this cannot see.** It reads names, so ``getattr(gate, "admit")``, a
dispatch table, or a second gate class with the same method under another name
all pass. It is a floor on the review a new call site gets, not a proof that one
cannot exist.

Pure in the sense the other structural tests are: it parses the shipped ``.py``
files as text and opens no database, no socket, and no temporary directory.
"""

from __future__ import annotations

import ast
import inspect
import pathlib
import re
from collections import Counter
from collections.abc import Callable, Iterator

import pytest

import theurian
from theurian.application.retrieval_service import ResultGate
from theurian.domain import enums
from theurian.domain.enums import may_disclose, may_surface
from theurian.infrastructure.sqlite.store import (
    _ITEM_METADATA_SQL,
    _ITEM_WITH_CURRENT_CONTENT_SQL,
    _item_from_row,
)
from theurian.mcp import results

pytestmark = pytest.mark.unit

#: Repo root, for the security document that lives outside the wheel.
#:
#: ``parents[4]`` is ``.../tests/unit/`` → ``tests`` → ``theurian-core`` →
#: ``packages`` → repo root, the reckoning ``test_schemas.py`` and
#: ``test_install_claims.py`` use for the same reason.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]

#: The package as *imported*, not a path relative to this file.
#:
#: So the tree scanned is the tree the suite runs against. A hand-built relative
#: path can drift from the installed package and would then scan a directory with
#: no call sites in it at all.
SRC = pathlib.Path(theurian.__file__).resolve().parent

#: The gate method whose call sites are counted.
ATTRIBUTE = "admit"

#: The one place in the product that may hand candidates to the gate, as
#: ``(module path under theurian/, enclosing function)``.
#:
#: ``hybrid_answer`` is where the retrieval pipeline and the canonical read
#: session meet. What holds *it* to using the visibility it is handed is
#: ``test_a_withheld_document_changes_nothing_a_caller_can_see``
#: (``tests/integration/test_mcp_tools.py``), red in all twenty parametrisations
#: when that function ranks through a visibility that withholds nothing. A second
#: call site inherits none of that.
#:
#: The enclosing function rather than the line number: a line number moves
#: whenever anything above it is edited, and a test that fails on an unrelated
#: edit is a test that gets its expectation updated without being read.
SOLE_CALL_SITE = ("mcp/search.py", "hybrid_answer")


def _iter_nodes_with_scope(tree: ast.AST) -> Iterator[tuple[ast.AST, tuple[str, ...]]]:
    """Yield ``(node, scope)`` for every node, ``scope`` the dotted enclosing defs.

    Shared by every scan in this file so they agree on what "enclosing function"
    means. A ``def``/``class`` extends the scope for its body and is not itself
    yielded as a candidate; everything else is yielded once, under the scope it
    sits in.
    """

    def walk(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[ast.AST, tuple[str, ...]]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                yield from walk(child, (*scope, child.name))
            else:
                yield child, scope
                yield from walk(child, scope)

    yield from walk(tree, ())


def _here(module: str, scope: tuple[str, ...]) -> tuple[str, str]:
    """A scan hit as ``(module path under theurian/, enclosing function)``."""
    return module, ".".join(scope) or "<module>"


def _attribute_uses(path: pathlib.Path) -> list[tuple[str, str]]:
    """Every ``.admit`` in ``path``, as ``(module path, enclosing function)``.

    Matches the *attribute*, not the call, so binding the method without calling
    it — ``publish = gate.admit`` — counts as the call site it is.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = path.relative_to(SRC).as_posix()
    return [
        _here(module, scope)
        for node, scope in _iter_nodes_with_scope(tree)
        if isinstance(node, ast.Attribute) and node.attr == ATTRIBUTE
    ]


def test_the_scanner_looks_for_a_method_the_gate_actually_has() -> None:
    """Guards the guard below, which reads a name and cannot resolve a type.

    If :meth:`ResultGate.admit` is renamed, the scan below starts looking for a
    name nothing in the product has. It would still fail — the expected set is
    non-empty — but it would fail saying "no call sites found", which reads as a
    broken test rather than as the rename it is. This says which it was.
    """
    assert hasattr(ResultGate, ATTRIBUTE), (
        f"`ResultGate.{ATTRIBUTE}` no longer exists, so the call-site count below "
        f"is counting a name the product has stopped using. Rename ATTRIBUTE and "
        f"SOLE_CALL_SITE together, or the enumeration silently protects nothing"
    )


def test_exactly_one_place_in_the_product_hands_candidates_to_the_gate() -> None:
    """A second ``.admit`` call site is a new publication path, and must be argued for.

    The safety of :data:`~theurian.application.retrieval_service.CandidateSource`
    rests on this count and on nothing in the type system: the parameter can be
    ignored, and a source that ignores it publishes what the canonical store
    withheld. That was measured, not inferred.

    The assertion is an equality against the whole enumeration rather than a
    length, so it fails in both directions — a call site added, and the known one
    moved or deleted — and its failure names the sites it found.
    """
    sites = sorted({site for path in sorted(SRC.rglob("*.py")) for site in _attribute_uses(path)})

    assert sites == [SOLE_CALL_SITE], (
        f"`ResultGate.{ATTRIBUTE}` is reachable from {len(sites)} place(s) in the "
        f"shipped source, expected exactly one:\n"
        + "\n".join(f"  {module} :: {function}" for module, function in sites)
        + f"\n\nExpected only: {SOLE_CALL_SITE[0]} :: {SOLE_CALL_SITE[1]}\n\n"
        f"`CandidateSource` is `Callable[[Visibility], SearchOutcome]` and a "
        f"closure may ignore its parameter: `{ATTRIBUTE}(request, lambda _visible: "
        f"precomputed)` published a deprecated document's credential against a "
        f"real project, where the shipped path answered `count: 0`. Nothing in "
        f"the signature rejects that, so the property is held by the call sites "
        f"themselves.\n\n"
        f"A second call site is permitted and is not free. Before widening "
        f"SOLE_CALL_SITE, establish for the new site:\n"
        f"  1. its source ranks through the `Visibility` it is handed, rather "
        f"than closing over candidates ranked somewhere else;\n"
        f"  2. one query against two corpora -- an index holding withheld "
        f"documents and an index that never did -- returns the identical "
        f"response through it, which is the closure argument this milestone "
        f"settled on after four review rounds; and\n"
        f"  3. a test that goes red when (1) stops holding, confirmed by "
        f"breaking it.\n"
        f"Then list the site here, with the test from (3) named beside it."
    )


# -- The status gate: every place the product consults may_surface ------------

#: The domain function that decides *whether* a status may be shown (SEC-13,
#: T-15). Read off the symbol so a rename breaks the import above — loudly — long
#: before this scan quietly finds zero sites for a name nothing has.
STATUS_GATE = may_surface.__name__

#: The domain function that decides whether this *deployment* may disclose an
#: item's sensitivity class (SEC-13, #119), read off the symbol for the same
#: reason. The second axis, enumerated the same way as the first, because it fails
#: the same way: a read path that forgets it publishes above-ceiling content, and
#: nothing in the type system says a path was meant to consult it.
DISCLOSURE_GATE = may_disclose.__name__

#: Every place the product consults the status gate, as
#: ``(module path under theurian/, enclosing function)``.
#:
#: The set ``may_surface``'s docstring enumerates by key and mcp/results.py names — the
#: set they got wrong: both said "three layers" and the module docstring said
#: *four* callers while the tree held five — the fifth,
#: ``mcp/tools.py :: _relation_is_visible`` (``_readable_row`` since #1034), gates each
#: relation endpoint on ``knowledge.get`` and was added after the count was written. A count in a
#: docstring is enforced by nothing; this set is.
#:
#: By responsibility, and the behavioural test that holds each to
#: gating (so removing a site is caught here *and* the removal turns one red):
#:   - the index builder decides what to write
#:     (``test_index_builder`` withholds unapproved from the index);
#:   - the OKF export decides what a *distributable* bundle holds (ADR-0037
#:     decision 3), which is the same question one artifact further out: a copy
#:     nobody can withdraw
#:     (``test_okf_export.py::test_only_approved_in_ceiling_rows_become_concepts``
#:     and ``::test_the_gate_reads_the_item_and_never_the_revisions_metadata``);
#:   - ``knowledge.search`` gates each of its two answer paths — the ranked path
#:     through ``CanonicalVisibility._may_surface`` and the substring fallback
#:     through ``mcp.search._scan``
#:     (``test_a_withheld_document_changes_nothing_a_caller_can_see``);
#:   - ``knowledge.get`` gates the item it hands over by id, and, per edge, each
#:     endpoint of a relation before publishing it
#:     (``test_knowledge_get_will_not_hand_over_what_search_withheld`` and the
#:     relation-visibility tests in ``tests/integration/test_mcp_tools.py``);
#:   - the write-intent tools' caller-scoped lookup of the current revision and labels
#:     consults it so an item this caller may not see answers ``None`` (ADR-0032 decision 6), the
#:     driving test being slice B4 cluster 3's;
#:   - the withdrawal purge decides which revisions a still-published index must
#:     stop holding (ADR-0024 decision 5) — the one *inverse* use, naming what is
#:     non-surfaceable so the purge and the surfacing gate cannot disagree
#:     (``test_a_withdrawal_purges_the_published_index_without_a_separate_build``
#:     and ``test_a_restored_item_survives_the_replay_a_later_apply_forces``);
#:   - the permissive-move report decides which replayed upserts the engine names as
#:     readmitting an item their migration leaves readmitted at its end (GHSA-v2qg-23fc-7fqp)
#:     (``test_permissive_move_report.py``'s race and control tests), and, since GHSA-wwq9
#:     (0.5.2), whether ``accept`` lands a proposal: ``loosened_after`` reads the same
#:     predicate in ``_refuse_a_landed_overwrite``
#:     (``test_accept_refuses_a_replay_order_overwrite.py``).
STATUS_GATE_CALL_SITES = {
    ("application/index_builder.py", "IndexBuilder._build"),
    ("application/migration_engine.py", "revisions_to_purge"),
    # The OKF export's population (ADR-0037 decision 3). `include_unapproved` is
    # passed `False` as a literal rather than threaded from a request field:
    # there is no bundle flag that widens this population, and the bundle is the
    # easier artifact to forward than a query result.
    ("application/okf_export.py", "OkfExporter._walk"),
    ("application/visibility.py", "CanonicalVisibility._may_surface"),
    ("mcp/search.py", "_scan"),
    ("mcp/tools.py", "_readable_row"),
    # The write-intent tools' caller-scoped lookup of the current revision and labels
    # (ADR-0032 decision 6): it consults the gate so an item this caller may not see answers
    # `None`, which keeps `proposeChange`'s optimistic-concurrency refusal from
    # oracling a `rejected` item's existence. The driving test that it returns
    # `None` for a withheld item and the revision for an in-view one is slice B4
    # cluster 3's.
    ("mcp/tools.py", "register._draft_only_proposals.current_item"),
    # The status floor: `accept` refuses a proposal whose replay moves an item from
    # non-surfaceable to surfaceable, and the drafter refuses to write one for an
    # item the gates withhold, but only on the CLI and OKF lookups, the operator's own
    # unscoped view. Over MCP a withheld item answers like an absent id, so the draft
    # succeeds and `accept` is where it is refused. Both read the same definition
    # `may_surface` holds.
    ("application/item_labels.py", "readmitted_items"),
    ("application/proposal_service.py", "_refuse_a_retired_item"),
    # The permissive-move report (GHSA-v2qg-23fc-7fqp, GHSA-wwq9): `MigrationEngine.apply`
    # records each upsert that itself moves an item from non-surfaceable to
    # surfaceable, when the upsert's migration leaves surfaceable at its end an item
    # it found non-surfaceable, and, as `reorders`, any label write that ends a field
    # below the level a larger-id writer left it. `_loosens` decides those rows by the
    # accept floor's predicate and, through `loosened_after`, `accept`'s end-state
    # refusal (`_refuse_a_landed_overwrite`): whether a proposal lands.
    ("application/permissive_moves.py", "_loosens"),
}

#: A writer decides which *canonical* content a persisted artefact holds or loses; a reader,
#: what a response returns.
STATUS_GATE_WRITER_SITES = {
    ("application/index_builder.py", "IndexBuilder._build"),
    ("application/migration_engine.py", "revisions_to_purge"),
    ("application/okf_export.py", "OkfExporter._walk"),
    ("application/item_labels.py", "readmitted_items"),
    # Since GHSA-wwq9 (0.5.2) `_loosens` decides, through `loosened_after` in
    # `_refuse_a_landed_overwrite`, which proposals `theurian propose accept` lets into
    # `.theurian/migrations/`, as `readmitted_items` does. It also still decides what the
    # engine's apply report returns.
    ("application/permissive_moves.py", "_loosens"),
}
STATUS_GATE_READER_SITES = {
    ("application/visibility.py", "CanonicalVisibility._may_surface"),
    ("mcp/search.py", "_scan"),
    ("mcp/tools.py", "_readable_row"),
    ("mcp/tools.py", "register._draft_only_proposals.current_item"),
    ("application/proposal_service.py", "_refuse_a_retired_item"),
}

#: Every place the product consults the disclosure gate, as
#: ``(module path under theurian/, enclosing function)``.
#:
#: By responsibility: the canonical-side read paths a caller can reach content through
#: (#119 phase 2), the write-intent tools' caller-scoped lookup of the current
#: revision and labels (ADR-0032 decision 6), the build side that decides what exists to be
#: reached (#119 phase 3), the purge that removes it from a build already published
#: (#119 phase 5), and the OKF export, which decides what leaves the machine
#: altogether (ADR-0037 decision 3), each with the test that holds it to gating:
#:   - the ranked path's canonical re-check on the item's *current* level
#:     (``test_the_ranked_path_withholds_a_document_reclassified_after_the_build``);
#:   - ``knowledge.get``'s gate on the item it hands over by id, refused in the
#:     words that refuse an absent one
#:     (``test_a_narrow_ceiling_withholds_the_item_from_search_and_from_get`` and
#:     ``test_absence_proof.py``'s generated refusal equality);
#:   - the per-edge gate on each endpoint of a relation, because an edge's target
#:     id and ``note`` are the disclosure whether or not the body is
#:     (``test_a_relation_to_an_above_ceiling_item_is_not_published``);
#:   - the index builder, which decides what is *written* rather than what is
#:     shown, so that an above-ceiling document's text never reaches the FTS5
#:     tables whose collection statistics price every visible row -- the T-17a
#:     mechanism, moved to this axis (ADR-0025 part 1,
#:     ``test_forest_builder.py::test_an_above_ceiling_document_reaches_neither_
#:     half_of_the_index``);
#:   - the withdrawal purge, the one *inverse* use -- it names what a published
#:     build must stop holding once an item is reclassified past the ceiling that
#:     build ran under, so the purge and the read gates cannot disagree about what
#:     "withheld" means for a given file (ADR-0025 part 2,
#:     ``test_sensitivity_purge.py::test_a_reclassification_above_the_ceiling_
#:     purges_the_published_index_without_a_separate_build``);
#:   - the OKF export, where the consequence of forgetting is the least
#:     recoverable on this list: a purge reaches every index build on the machine
#:     and reaches no distributed copy of a bundle (ADR-0037 decision 3,
#:     ``test_okf_export.py::test_only_approved_in_ceiling_rows_become_concepts``
#:     and ``::test_a_relation_is_exported_only_when_both_endpoints_cleared_the_gate``).
#:
#: **The gates spelled as a predicate are deliberately absent, and they are not
#: further sites.** This axis is enforced in two spellings, and a scan that reads
#: names can only see one of them:
#:   - ``mcp/search.py :: _scan`` hands the grant to the *canonical* store as a
#:     SQL predicate, so an above-ceiling row is never materialised for a Python
#:     check to run on (``test_the_unranked_scan_withholds_an_above_ceiling_item``,
#:     and the cost note on ``list_items_by_status``);
#:   - every retriever hands it to the *index* the same way, through
#:     ``SqliteIndexStore._scope`` and ``._node_scope`` (#119 phase 4), which emit
#:     ``chunks.sensitivity IN (…)`` and ``nodes.sensitivity IN (…)`` in the same
#:     statement as the match.
#: Adding either here would mean deleting the predicate that makes it cheap. What
#: covers the predicate side instead is
#: ``test_the_axes_security_md_publishes_are_the_axes_the_scope_filter_emits``
#: below, which reads ``_scope``'s own clause literals -- so between the two
#: tests, a gate that disappears is caught whichever way it was written.
#:
#: ``cli/index_commands.py :: _indexable_items`` is absent for the reason it is
#: absent from the status set above: it *repeats* the builder's selection rule
#: inline rather than calling either gate, so that "what was there to be indexed"
#: and "what got indexed" stay two derivations that can be caught disagreeing.
DISCLOSURE_GATE_CALL_SITES = {
    ("application/index_builder.py", "IndexBuilder._build"),
    ("application/migration_engine.py", "revisions_to_purge"),
    # The OKF export's population (ADR-0037 decision 3). The grant reaches it
    # from the same `load_serving_profile` the daemon and `index build` read, so
    # a bundle and the deployment that produced it cannot expand one declared
    # ceiling two different ways.
    ("application/okf_export.py", "OkfExporter._walk"),
    ("application/visibility.py", "CanonicalVisibility._may_surface"),
    ("mcp/tools.py", "_readable_row"),
    # The write-intent tools' caller-scoped lookup of the current revision and labels
    # (ADR-0032 decision 6): the disclosure half of the same lookup, so an item above the
    # deployment's ceiling answers `None` and the concurrency refusal about it
    # cannot be told from one about an absent item. Cluster 3 drives it.
    ("mcp/tools.py", "register._draft_only_proposals.current_item"),
}


#: The module ``may_surface`` lives in, matched against imports to follow the
#: symbol rather than a spelling.
ENUMS_MODULE = "theurian.domain.enums"


def _dotted(node: ast.AST) -> str | None:
    """The dotted name of a ``Name``/``Attribute`` chain, else ``None``.

    ``theurian.domain.enums`` → ``"theurian.domain.enums"``; a subscript or call
    in the chain → ``None``, because it is not a plain module reference.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _enums_bindings(tree: ast.AST, symbol: str) -> tuple[set[str], set[str]]:
    """Per module: the local names bound to ``symbol``, and to the enums module.

    So the scan follows the import, not a spelling. ``import may_surface as gate``
    binds ``gate`` to the function (a *direct* name); ``import theurian.domain.enums
    as e`` and ``from theurian.domain import enums`` bind a name to the *module*,
    through which the function is reached as ``e.may_surface``. Both are how an
    unlisted call site could hide from a scan that only knew the bare name — the
    adversarial review demonstrated both survive a bare-``Name`` scan.

    ``symbol`` is a parameter because there are two gates on this path and they
    fail identically. A second copy of this resolver for ``may_disclose`` would be
    the same rule written twice, which is what the enumeration exists to stop
    happening to the rules themselves.
    """
    direct: set[str] = set()
    module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level:
            if node.module == ENUMS_MODULE:
                direct |= {a.asname or a.name for a in node.names if a.name == symbol}
            elif node.module == "theurian.domain":
                module_aliases |= {a.asname or a.name for a in node.names if a.name == "enums"}
        elif isinstance(node, ast.Import):
            module_aliases |= {a.asname or a.name for a in node.names if a.name == ENUMS_MODULE}
    return direct, module_aliases


def _gate_uses(path: pathlib.Path, symbol: str) -> list[tuple[str, str]]:
    """Every place ``path`` reaches ``symbol``, as ``(module path, enclosing function)``.

    Resolves imports rather than matching a spelling, so all reaching forms count:
    the bare name it is imported under (``may_surface`` or an ``as`` alias) and an
    attribute on the imported module (``enums.may_surface``). Matches the reference,
    not the call, so binding without calling counts. The ``def`` and the ``import``
    lines are a ``FunctionDef``/``ast.alias`` and are matched by neither arm.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = path.relative_to(SRC).as_posix()
    direct, module_aliases = _enums_bindings(tree, symbol)
    found: list[tuple[str, str]] = []
    for node, scope in _iter_nodes_with_scope(tree):
        by_bare_name = isinstance(node, ast.Name) and node.id in direct
        by_module_attr = (
            isinstance(node, ast.Attribute)
            and node.attr == symbol
            and _dotted(node.value) in module_aliases
        )
        if by_bare_name or by_module_attr:
            found.append(_here(module, scope))
    return found


def _sites_reaching(symbol: str) -> list[tuple[str, str]]:
    """The whole shipped tree's call sites for ``symbol``, sorted and deduplicated."""
    return sorted({site for path in sorted(SRC.rglob("*.py")) for site in _gate_uses(path, symbol)})


def test_every_place_the_product_consults_the_status_gate_is_enumerated() -> None:
    """A new ``may_surface`` call site is a new place a withheld status can leak past.

    ``may_surface`` (SEC-13, T-15) is the single rule for whether a status may be
    shown at all: retired knowledge — deprecated, superseded, rejected — is
    reachable through no flag, because a rejected revision is where the secret
    that caused the rejection still lives. Every path that hands content to a
    caller has to consult it, and ``knowledge.get`` having *no* copy is precisely
    how a caller who could not search for a withheld item could still fetch it
    (``test_knowledge_get_will_not_hand_over_what_search_withheld``).

    This is the control that would have caught the docstring drift #63 phase 0
    fixed: enums.py claimed *four* callers in three layers while the tree held
    five. A count in prose is enforced by nothing. The assertion is an equality
    against the whole spelled-out set, so it fails in both directions — a site
    added, and a known one moved or deleted — and names the sites it found. A new
    site is a decision someone records here, not a diff nobody notices.

    The scan follows the import, so the three reaching forms all count: the bare
    name, an ``as`` alias (``import may_surface as gate; gate(...)``), and an
    attribute on the imported module (``enums.may_surface(...)``). The adversarial
    review showed the last two survive a scan that only knew the bare name; both
    are now killed. What it still cannot see is a name it cannot resolve
    statically — ``getattr``, a dispatch table, a re-export under a third name —
    so it is a floor on the review a new call site gets, not a proof that an
    ungated path cannot exist.
    """
    sites = _sites_reaching(STATUS_GATE)

    assert sites == sorted(STATUS_GATE_CALL_SITES), (
        f"`{STATUS_GATE}` is consulted from {len(sites)} place(s) in the shipped "
        f"source, and the pinned set has {len(STATUS_GATE_CALL_SITES)}:\n"
        + "\n".join(f"  {module} :: {function}" for module, function in sites)
        + "\n\nExpected exactly:\n"
        + "\n".join(
            f"  {module} :: {function}" for module, function in sorted(STATUS_GATE_CALL_SITES)
        )
        + f"\n\n`{STATUS_GATE}` is the one rule for whether a status may surface "
        f"(SEC-13, T-15). If you added a call site, it is a new path a withheld "
        f"status can leave by — establish that it gates through `{STATUS_GATE}` "
        f"before returning content, add a test that goes red when it stops, and "
        f"only then add it here with that test named beside it. Whatever changed, "
        f"amend this set, `{STATUS_GATE}`'s docstring entry for the site (it names "
        f"each by its `module :: qualname` key), and STATUS_GATE_WRITER_SITES or "
        f"STATUS_GATE_READER_SITES together; test_roadmap_claims.py then holds "
        f"docs/roadmap.md's two counts to the set's new size."
    )


def test_every_place_the_product_consults_the_disclosure_gate_is_enumerated() -> None:
    """A new ``may_disclose`` call site is a new place a deployment ceiling can be forgotten.

    The sibling of the status assertion above, and it exists for the reason that
    one turned out to be needed: a second gate on the same paths, consulted from
    several places, whose omission from any one of them is invisible until
    somebody reaches content through it. ``knowledge.get`` having no copy of the
    *status* gate is how a caller who could not search for a withheld item could
    still fetch it; the same shape on this axis would be a caller who could not
    search for an above-ceiling item fetching it by id, or reading its id and its
    ``note`` off a relation.

    Equality against the whole spelled-out set, so it fails in both directions.
    A site added is a new disclosure path to argue for; a site removed or moved is
    a gate that has quietly stopped being consulted, and either way the failure
    names what it found.

    The scan is the same resolver the status assertion uses, so all three reaching
    forms count here too -- bare name, ``as`` alias, and module attribute.
    """
    sites = _sites_reaching(DISCLOSURE_GATE)

    assert sites == sorted(DISCLOSURE_GATE_CALL_SITES), (
        f"`{DISCLOSURE_GATE}` is consulted from {len(sites)} place(s) in the shipped "
        f"source, and the pinned set has {len(DISCLOSURE_GATE_CALL_SITES)}:\n"
        + "\n".join(f"  {module} :: {function}" for module, function in sites)
        + "\n\nExpected exactly:\n"
        + "\n".join(
            f"  {module} :: {function}" for module, function in sorted(DISCLOSURE_GATE_CALL_SITES)
        )
        + f"\n\n`{DISCLOSURE_GATE}` is the one rule for whether this deployment may "
        f"disclose an item's sensitivity class (SEC-13, #119). If you added a call "
        f"site, it is a new path above-ceiling content can leave by -- establish that "
        f"it gates before returning content, add a test that goes red when it stops, "
        f"and only then add it here with that test named beside it. If you removed "
        f"one, say which query or which build-side exclusion now enforces that path "
        f"instead, the way `mcp/search.py :: _scan` is accounted for above."
    )


#: A site as a gate docstring names it, ``module :: qualname`` in double
#: backticks, matched in whitespace-collapsed text so a wrapped pair still counts.
_DOCSTRING_SITE = re.compile(r"``(\S+\.py) :: (\S+?)``")

_CARDINAL_WORDS = (
    *("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"),
    *("eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen"),
    *("eighteen", "nineteen", "twenty"),
)
_ORDINALS_PAST_FIRST = (
    *("second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"),
    *("eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth"),
    *("seventeenth", "eighteenth", "nineteenth", "twentieth"),
)
_PAST_FIRST = rf"\d+(?:st|nd|rd|th)|{'|'.join(_ORDINALS_PAST_FIRST)}"

#: Reach: an ordinal but the word ``first`` anywhere ("a ninth"), or a cardinal or ordinal
#: whose optional emphasis or backticks are followed by whitespace or a hyphen, then up to two
#: words before site, caller, place or path, no ``.,;:!?`` between ("seven gated paths").
#: Spellings outside that -- "(eight) call sites", "twenty-first", "three writers" -- are #846.
_SITE_COUNT = re.compile(
    rf"\b(?:{_PAST_FIRST}|first|\d+|{'|'.join(_CARDINAL_WORDS)})\b[*_`]*"
    rf"(?:[\s-]+[^\s.,;:!?]+){{0,2}}?[\s-]+[*_`]*(?:site|caller|place|path)s?\b"
    rf"|\b(?:{_PAST_FIRST})\b",
    re.IGNORECASE,
)

#: The numbers these docstrings hold that count something other than sites, as exact phrases.
_NOT_A_SITE_COUNT = {
    may_disclose.__name__: ("A second axis rather than a widening",),
    results.__name__: ("A shape constructed in two places drifts in one of them.",),
}


def _site_counts(owner: str, doc: str | None) -> list[str]:
    """*doc*'s site counts, once each of *owner*'s exempt phrases is asserted present and cut."""
    text = " ".join((doc or "").split())
    for phrase in _NOT_A_SITE_COUNT.get(owner, ()):
        assert phrase in text, f"`{owner}`'s docstring no longer reads the exempt {phrase!r}"
        text = text.replace(phrase, ".")
    return [match.group(0) for match in _SITE_COUNT.finditer(text)]


def test_each_gate_docstring_enumerates_exactly_its_pinned_sites() -> None:
    """The docstrings counted these sites and read seven, six and six when the
    OKF export (#809) made the sets eight, seven and eight; nothing recomputed them.
    """
    for gate, pinned in (
        (may_surface, STATUS_GATE_CALL_SITES),
        (may_disclose, DISCLOSURE_GATE_CALL_SITES),
    ):
        named = _DOCSTRING_SITE.findall(" ".join((gate.__doc__ or "").split()))
        repeated = sorted(site for site, times in Counter(named).items() if times > 1)

        assert not repeated, f"`{gate.__name__}`'s docstring names {repeated} more than once"
        assert set(named) == pinned, (
            f"`{gate.__name__}`'s docstring names sites the pinned set does not hold, "
            f"or misses sites it does.\nOnly in the docstring: {sorted(set(named) - pinned)}"
            f"\nOnly in the set: {sorted(pinned - set(named))}\nName each site once as "
            f"``module :: qualname``, the set's own key."
        )

    counted = {
        owner: _site_counts(owner, doc)
        for owner, doc in (
            (may_surface.__name__, may_surface.__doc__),
            (may_disclose.__name__, may_disclose.__doc__),
            (enums.__name__, enums.__doc__),
            (results.__name__, results.__doc__),
        )
    }

    assert not any(counted.values()), (
        f"a gate docstring counts call sites again: {counted}. A count is the copy "
        f"that went stale; enumerate by key instead, or, if the number counts "
        f"something else, add its exact phrase to _NOT_A_SITE_COUNT."
    )


def test_every_status_gate_site_is_classified_as_writer_or_reader() -> None:
    """docs/roadmap.md's Phase D row counts the writers, so a site cannot join
    the status set without someone deciding which side it is on.
    """
    assert STATUS_GATE_WRITER_SITES < STATUS_GATE_CALL_SITES, (
        f"STATUS_GATE_WRITER_SITES is not a proper subset of STATUS_GATE_CALL_SITES: "
        f"{sorted(STATUS_GATE_WRITER_SITES - STATUS_GATE_CALL_SITES)}"
    )
    assert not STATUS_GATE_WRITER_SITES & STATUS_GATE_READER_SITES, (
        f"classified as both writer and reader: "
        f"{sorted(STATUS_GATE_WRITER_SITES & STATUS_GATE_READER_SITES)}"
    )
    assert STATUS_GATE_WRITER_SITES | STATUS_GATE_READER_SITES == STATUS_GATE_CALL_SITES, (
        f"unclassified: "
        f"{sorted(STATUS_GATE_CALL_SITES - STATUS_GATE_WRITER_SITES - STATUS_GATE_READER_SITES)}"
        f"; classified but not a site: "
        f"{sorted((STATUS_GATE_WRITER_SITES | STATUS_GATE_READER_SITES) - STATUS_GATE_CALL_SITES)}"
    )


#: Direct readers of ``SURFACEABLE_STATUSES`` outside ``may_surface`` (#842), by class. The
#: canonical-derived writers are held by ``STATUS_GATE_WRITER_SITES``, not here.
SURFACEABLE_READ_ONLY_SITES = {
    ("cli/index_commands.py", "_indexable_items"),
    ("infrastructure/sqlite/store.py", "SqliteCanonicalStore.count_surfaceable_by_status"),
    ("infrastructure/sqlite/store.py", "SqliteCanonicalStore.count_surfaceable_items"),
}
#: Writes ``project_integrity.expected_surfaceable_count``, recomputed only by ``migrate apply``.
SURFACEABLE_PERSISTED_SITES = {
    ("infrastructure/sqlite/store.py", "SqliteWriter.record_expected_surfaceable_count"),
}
SURFACEABLE_DIRECT_READERS = SURFACEABLE_READ_ONLY_SITES | SURFACEABLE_PERSISTED_SITES


def test_every_direct_reader_of_the_surfaceable_set_is_classified() -> None:
    """A reader that bypasses ``may_surface`` re-decides the gate's population (#842).

    A persisted member stores its answer, so a change to the set leaves the stored
    value stale until whatever recomputes it runs.
    """
    sites = set(_sites_reaching("SURFACEABLE_STATUSES"))

    assert sites == SURFACEABLE_DIRECT_READERS, (
        f"unclassified direct readers of SURFACEABLE_STATUSES: "
        f"{sorted(sites - SURFACEABLE_DIRECT_READERS)}; classified but not a reader: "
        f"{sorted(SURFACEABLE_DIRECT_READERS - sites)}. Classify each site as read-only or "
        f"persisted in SURFACEABLE_READ_ONLY_SITES / SURFACEABLE_PERSISTED_SITES; a "
        f"persisted site must also name what recomputes its stored value."
    )
    assert not SURFACEABLE_READ_ONLY_SITES & SURFACEABLE_PERSISTED_SITES, (
        f"classified as both read-only and persisted: "
        f"{sorted(SURFACEABLE_READ_ONLY_SITES & SURFACEABLE_PERSISTED_SITES)}"
    )


# -- The scope filter: its axes are the axes the documents publish ------------

#: The shipped WHERE-clause filter (#63) and the two documents that claim to
#: derive their authorization-axis list from it.
INDEX_STORE = SRC / "infrastructure" / "sqlite" / "index_store.py"
SECURITY_MD = REPO_ROOT / "SECURITY.md"
REGISTER_MD = REPO_ROOT / "docs" / "architecture" / "requirements-analysis.md"

#: Every document that publishes the enforced-axis list, each pinned to ``_scope``.
#: A third copy of ``{project_id, status}`` that no test read is how a count
#: drifts, so both copies are checked against the one source.
PINNED_AXIS_DOCS = (
    ("SECURITY.md", SECURITY_MD),
    ("requirements-analysis.md", REGISTER_MD),
)

#: The block, in each of those documents, whose ``chunks.<column>`` tokens *and*
#: spelled count must both match ``_scope``. The markers name the pinning test
#: *file* (stable), not a function, so renaming a test does not silently orphan a
#: document from its check.
ENFORCED_AXES_BEGIN = "enforced-axes:begin"
ENFORCED_AXES_END = "enforced-axes:end"

#: Spelled cardinals, so "**two** axes" in a document is pinned to the number of
#: axes listed beside it — the count-in-prose drift ``may_surface`` had, kept off
#: the document side too.
_CARDINALS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
}


def _scope_where_axes() -> set[str]:
    """The ``chunks.<column>`` axes ``_scope``'s WHERE clause names, read from source.

    Parses the shipped ``index_store.py`` and pulls the column out of every
    ``chunks.<column>`` that a comparison operator follows, inside ``_scope``'s
    clause literals. Three deliberate choices:

    - **Any comparison operator, not only ``= ?``.** The next axis is as likely to
      arrive as ``chunks.sensitivity <= ?`` or ``chunks.acl_group IN (?)`` as an
      equality; a regex pinned to ``= ?`` would silently miss it.
    - **The docstring is excluded.** ``ast.walk`` would otherwise read the prose
      beside the clauses, where a future sentence naming ``chunks.foo`` would add
      a phantom axis that this test's own SECURITY.md marker could then be edited
      to "match" — the #115 class, reproduced inside the test.
    - **Source, not a call.** A clause the runtime takes on only one branch — the
      ``status`` predicate, added only when ``include_unapproved`` is false —
      still counts as an axis the filter can emit.
    """
    tree = ast.parse(INDEX_STORE.read_text(encoding="utf-8"), filename=str(INDEX_STORE))
    scope = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_scope"),
        None,
    )
    assert scope is not None, (
        f"No function named `_scope` in {INDEX_STORE}; it was renamed or moved, and "
        f"this test is now deriving axes from nothing. Point it at the new name — "
        f"the watcher needs a watcher, the way `ResultGate.admit` has one above."
    )

    doc = ast.get_docstring(scope, clean=False)
    literals = " ".join(
        node.value
        for node in ast.walk(scope)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != doc
    )
    return set(
        re.findall(
            r"chunks\.(\w+)(?=\s*(?:[=<>!]|\b(?:IN|IS|LIKE|NOT)\b))",
            literals,
            re.IGNORECASE,
        )
    )


def _published_axes_and_count(path: pathlib.Path) -> tuple[set[str], list[int]]:
    """A document's marked block: its ``chunks.<column>`` axes and every spelled count in it."""
    text = path.read_text(encoding="utf-8")
    begin = text.index(ENFORCED_AXES_BEGIN)
    end = text.index(ENFORCED_AXES_END)
    block = text[begin:end]
    axes = set(re.findall(r"chunks\.(\w+)", block))
    counts = [_CARDINALS[w] for w in re.findall(r"[a-z]+", block.lower()) if w in _CARDINALS]
    return axes, counts


@pytest.mark.parametrize("label, path", PINNED_AXIS_DOCS, ids=[doc[0] for doc in PINNED_AXIS_DOCS])
def test_the_axes_security_md_publishes_are_the_axes_the_scope_filter_emits(
    label: str, path: pathlib.Path
) -> None:
    """Hold each document to its own claim: the axes it publishes are the ones ``_scope`` emits.

    SECURITY.md tells a reader which authorization axes are enforced on retrieval
    today -- project isolation, status withholding and, since #119 phase 4, the
    deployment's disclosure class (T-11, SEC-13) -- and the FR-R1 register repeats
    the list; both source it to ``_scope``. Neither the axes nor the count is
    spelled here, deliberately: this test derives both from the shipped source, so
    the next axis needs no edit to it. A document
    naming a control that has drifted from — or never matched — the code is exactly
    the compliance-claims defect #115 tracks, and a *third* copy nothing reads is
    how the count drifts, so both documents are pinned here against one source.

    Fails three ways, each demonstrated by mutation: give ``_scope`` a
    ``chunks.tenant`` (or ``chunks.sensitivity <=``) predicate a document does not
    publish; drop a predicate a document still advertises; or add an axis to a
    document's block without correcting its spelled count. The empty-set guard
    stops the two extractors agreeing vacuously if a marker moves.
    """
    scope_axes = _scope_where_axes()

    assert scope_axes, (
        f"Found no `chunks.<column>` predicate in `_scope` at {INDEX_STORE}. The "
        f"reader broke, not the filter — comparing two empty sets would assert "
        f"nothing. Fix the extractor before trusting a green result here."
    )

    published_axes, published_counts = _published_axes_and_count(path)

    assert published_axes == scope_axes, (
        f"{label}'s enforced-axes block publishes {sorted(published_axes)}, but "
        f"`_scope` emits {sorted(scope_axes)}.\n\n"
        f"{label} derives its authorization-axis list from `_scope`. The two have "
        f"diverged. If `_scope` gained or dropped a predicate, re-derive the block "
        f"delimited by `{ENFORCED_AXES_BEGIN}`/`{ENFORCED_AXES_END}` in both "
        f"SECURITY.md and docs/architecture/requirements-analysis.md to match. A "
        f"published axis that no predicate emits, or a predicate no document names, "
        f"is the compliance-claims defect #115 tracks."
    )

    assert set(published_counts) == {len(scope_axes)}, (
        f"{label}'s enforced-axes block spells its count as {published_counts} but "
        f"lists {len(scope_axes)} axis/axes ({sorted(scope_axes)}). Correct the "
        f"spelled number inside the markers so a third axis cannot land while the "
        f"prose still says 'two' — the count-in-prose drift `may_surface` had, kept "
        f"off the document side."
    )


# -- build_server's one default in a required-no-default change ---------------
#
# The deployment grant (#119) is a required argument everywhere it decides what a
# caller may be shown -- `Visibility` has no default because "everything is
# visible" is the bug and a default parameter is how it comes back, and
# `CanonicalVisibility.__init__` says the same in prose. `build_server` is the one
# constructor on that change that keeps a `grant=None` default, and it keeps it for
# a narrow, test-only reason: 29 call sites across the suite lean on it to mean
# "this build's own default ceiling", and making it required would churn them for
# no production safety, since `serve` is the only shipped caller and already reads
# the operator's profile and passes the grant. What must stay true is that no
# *shipped* path relies on the default -- the default is `DEFAULT_CEILING`, so a
# production caller that inherited it would serve a ceiling nobody declared.

#: The constructor whose shipped call sites are counted.
BUILD_SERVER = "build_server"

#: The shipped `build_server` call sites that pass an explicit grant, as
#: `(module path under theurian/, enclosing function)`. One: the composition root,
#: which hands `serve`'s resolved deployment grant to the server it builds.
BUILD_SERVER_CALLS_WITH_GRANT = {("daemon/runner.py", "serve")}

#: The shipped `build_server` call sites that omit the grant. Empty by decision
#: (#119): the `grant=None` default is a test seam, and a production
#: `build_server(registry)` relying on it is the finding this pins.
BUILD_SERVER_CALLS_WITHOUT_GRANT: set[tuple[str, str]] = set()


def _passes_a_grant(node: ast.Call) -> bool:
    """Whether a `build_server(...)` call hands over an explicit grant.

    A second positional argument, or a `grant=` keyword. `grant=None` written out
    would count as passing one: it is an explicit choice at the call site, which is
    what this enforces -- not the value.
    """
    return len(node.args) >= 2 or any(keyword.arg == "grant" for keyword in node.keywords)


def _build_server_calls(
    path: pathlib.Path,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """`build_server` call sites in `path`, split into (with grant, without grant).

    Matches `build_server(...)` as a bare `Name` call, the only form the product
    uses. A docstring mention -- `infrastructure/sqlite/connection.py` has one --
    is an `ast.Constant`, not a `Call`, and the `def build_server` line is a
    `FunctionDef`; neither is matched.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = path.relative_to(SRC).as_posix()
    with_grant: set[tuple[str, str]] = set()
    without_grant: set[tuple[str, str]] = set()
    for node, scope in _iter_nodes_with_scope(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == BUILD_SERVER
        ):
            target = with_grant if _passes_a_grant(node) else without_grant
            target.add(_here(module, scope))
    return with_grant, without_grant


def test_every_shipped_build_server_call_passes_an_explicit_grant() -> None:
    """`build_server`'s `grant=None` default is a test seam no shipped path may use.

    The default resolves to `DEFAULT_CEILING`, so a production caller that inherited
    it would serve a ceiling the operator never declared -- the same "everything is
    visible" shape the rest of #119 makes impossible by requiring the grant. It is
    the one default in that change, kept only because 29 test call sites lean on it;
    the discipline it breaks with is held on the *shipped* tree instead, here.

    Two equalities rather than a length, and the pair is what makes it fail rather
    than pass vacuously: the with-grant set pins the one real call site, so a
    scanner that found nothing (a rename of `build_server`, a broken parser) reddens
    on it; the without-grant set is empty, so a new shipped `build_server(registry)`
    reddens on that. RED confirmed by mutation: dropping the grant from the `serve`
    composition (`daemon/runner.py`, `build_server(ProjectRegistry.default(resolved),
    grant)` -> `build_server(ProjectRegistry.default(resolved))`) moves that site
    from with-grant to without-grant and fails both assertions.
    """
    with_grant: set[tuple[str, str]] = set()
    without_grant: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        found_with, found_without = _build_server_calls(path)
        with_grant |= found_with
        without_grant |= found_without

    assert with_grant == BUILD_SERVER_CALLS_WITH_GRANT, (
        f"`{BUILD_SERVER}` is called with an explicit grant from {sorted(with_grant)}, "
        f"expected {sorted(BUILD_SERVER_CALLS_WITH_GRANT)}. If the composition root "
        f"moved or a second shipped caller now passes a grant, amend "
        f"BUILD_SERVER_CALLS_WITH_GRANT; if this found nothing, `{BUILD_SERVER}` was "
        f"renamed and this test is now counting a name the product has stopped using."
    )
    assert without_grant == BUILD_SERVER_CALLS_WITHOUT_GRANT, (
        f"`{BUILD_SERVER}` is called *without* a grant from {sorted(without_grant)} in "
        f"the shipped source, and that set is pinned empty (#119): the `grant=None` "
        f"default is a test seam, and a production call that inherits it serves "
        f"`DEFAULT_CEILING` to a deployment that declared nothing. Pass the "
        f"deployment's grant explicitly -- the way `serve` does -- rather than adding "
        f"the site here."
    )


# -- The metadata read's projection: explicit columns, no revision body -------
#
# 0.2.3 closed a size-and-existence timing channel (T-26, SEC-13, T-17). The read
# gates -- `knowledge.get`, `_relation_is_visible`,
# `CanonicalVisibility._may_surface` -- decide on `status`/`sensitivity` from the
# pointer row and must materialise no part of a withheld item's body before they
# refuse, so a refusal's wall-clock cannot leak that body's size.
# `_BodyReadCounter` (`tests/integration/test_pre_gate_body_materialization.py`)
# holds that at run time, but it keys on the *method name*: it counts
# `get_item_metadata` as a bodyless `metadata_read` whatever SQL that method runs.
# So if `knowledge_items` ever grew a body column and `_ITEM_METADATA_SQL`
# (`infrastructure/sqlite/store.py`) regressed to `SELECT *`, or a join to
# `knowledge_revisions` returned, a body would be materialised again while every
# counter pin stayed GREEN -- the leak reopened with nothing red.
#
# L2 of 0.2.3 made `_ITEM_METADATA_SQL` an explicit-column projection so
# "materialises no body" is true by construction, not by the incidental fact that
# today's `knowledge_items` holds no body column -- and its own docstring records
# that no test pins this, because the counter is method-keyed. These pins are that
# missing test: they read the live constant the store runs, which the counter
# cannot see, and go red on exactly the reverts the counter waves through.


def _projection_clause(sql: str) -> str:
    """The text between `SELECT` and `FROM` in a single-table read, from source."""
    match = re.search(r"\bSELECT\b(.*?)\bFROM\b", sql, re.IGNORECASE | re.DOTALL)
    assert match is not None, (
        f"`_ITEM_METADATA_SQL` did not parse as a projecting query:\n{sql!r}\n"
        f"The reader broke, not the constant -- fix this extractor before trusting a "
        f"green result, the way `_scope_where_axes` guards its own empty set above."
    )
    return match.group(1).strip()


def _projected_columns(sql: str) -> set[str]:
    """The set of column tokens in `sql`'s projection, split on commas, from source."""
    return {column.strip() for column in _projection_clause(sql).split(",")}


def _row_keys_read(func: Callable[..., object]) -> set[str]:
    """Every `row["<column>"]` key `func` reads, parsed from its live source.

    Derived, never hardcoded: comparing this against the projection catches a
    column dropped from `_ITEM_METADATA_SQL` while `_item_from_row` still reads it
    (a `KeyError` at run time) and a column added to the reader without the
    projection -- both sets taken from the shipped source, so neither can drift
    from it silently.
    """
    tree = ast.parse(inspect.getsource(func))
    return {
        node.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "row"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    }


def test_the_metadata_read_projects_explicit_columns_never_a_star() -> None:
    """`_ITEM_METADATA_SQL` names its columns, so it cannot select a body by `*`.

    The structural half of 0.2.3's body-freeness guarantee, and the half no
    run-time test holds. `_BodyReadCounter` keys on the method name
    (`get_item_metadata`), so it counts that read as bodyless whatever the SQL
    projects; a regression to `SELECT *` -- or `SELECT knowledge_items.*` -- would
    silently materialise a body column the day one is added to `knowledge_items`,
    and every timing pin would stay GREEN. This fails on that revert instead
    (confirmed by reverting `_ITEM_METADATA_SQL` to `SELECT * FROM knowledge_items
    WHERE ...` in a throwaway tree: this reddens while the counter pins do not).
    """
    projection = _projection_clause(_ITEM_METADATA_SQL)

    assert "*" not in projection, (
        f"`_ITEM_METADATA_SQL` projects `{projection}`, which selects columns by "
        f"`*`. 0.2.3 (L2) made this an explicit-column projection so a withheld "
        f"item's gate read materialises no body by construction. `SELECT *` reopens "
        f"the size-and-existence timing channel the instant `knowledge_items` grows "
        f"a body column, and `_BodyReadCounter` -- keyed on the method name, not on "
        f"this SQL -- would not catch it. Name the `knowledge_items` columns "
        f"`_item_from_row` reads, as the shipped constant does."
    )


def test_the_metadata_read_materialises_nothing_from_the_revisions_table() -> None:
    """`_ITEM_METADATA_SQL` reads `knowledge_items` alone -- no revision body or title.

    The other way the channel reopens: a join to `knowledge_revisions` -- the shape
    `_ITEM_WITH_CURRENT_CONTENT_SQL` has, and must have, for the GHSA-3f65 serve
    gate -- would materialise the current revision's body on the very read the gates
    decide from. The method-keyed counter would still tally it as a `metadata_read`,
    so this reads the live constant for the join and the body/title columns instead
    (confirmed red by adding a `LEFT JOIN knowledge_revisions ... current.body` to
    the constant in a throwaway tree).
    """
    assert re.search(r"\bknowledge_revisions\b", _ITEM_METADATA_SQL, re.IGNORECASE) is None, (
        f"`_ITEM_METADATA_SQL` names `knowledge_revisions`:\n{_ITEM_METADATA_SQL!r}\n"
        f"The metadata gate read must touch only `knowledge_items`; a join to the "
        f"revisions table materialises the body it exists to avoid."
    )
    assert re.search(r"\bJOIN\b", _ITEM_METADATA_SQL, re.IGNORECASE) is None, (
        f"`_ITEM_METADATA_SQL` contains a JOIN:\n{_ITEM_METADATA_SQL!r}\n"
        f"The gates decide from the pointer row alone; a join is how a body sneaks "
        f"back onto that read while `_BodyReadCounter` stays GREEN."
    )
    assert re.search(r"\b(?:body|title)\b", _ITEM_METADATA_SQL, re.IGNORECASE) is None, (
        f"`_ITEM_METADATA_SQL` projects a `body`/`title` column:\n{_ITEM_METADATA_SQL!r}\n"
        f"Those live on `knowledge_revisions`, and pulling either onto the metadata "
        f"read materialises served content the refusal path must never touch."
    )


def test_the_metadata_projection_is_exactly_the_columns_item_from_row_reads() -> None:
    """`_ITEM_METADATA_SQL` projects precisely the `knowledge_items` columns the
    mapper needs -- no more (an extra column could be a body), no fewer (a dropped
    one is a `KeyError`).

    Both sets are read from live source -- the projection from `_ITEM_METADATA_SQL`,
    the reader keys from `_item_from_row`'s `row["..."]` subscripts -- so the pin
    catches a projection that has drifted from its mapper in either direction
    without hardcoding a copy of either. Under `SELECT *` the projection collapses to
    `{"*"}` and this inequality reddens too; the equality is what additionally
    catches a single column quietly added to or dropped from the list.
    """
    projected = _projected_columns(_ITEM_METADATA_SQL)
    read = _row_keys_read(_item_from_row)

    assert projected == read, (
        f"`_ITEM_METADATA_SQL` projects {sorted(projected)} but `_item_from_row` "
        f"reads {sorted(read)} from the row.\n\n"
        f"Only in the projection: {sorted(projected - read)} -- a column selected "
        f"but never mapped, which for a body column is the timing leak this guards.\n"
        f"Only in the mapper: {sorted(read - projected)} -- a column read but not "
        f"selected, a `KeyError` at run time.\n\n"
        f"Keep the explicit projection and `_item_from_row` in step; the "
        f"method-keyed `_BodyReadCounter` sees neither side of this drift."
    )


def test_the_full_content_read_does_join_the_revision_body_by_contrast() -> None:
    """The positive control for the two pins above: the *full* read joins the body.

    `_ITEM_WITH_CURRENT_CONTENT_SQL` is the read the GHSA-3f65 serve gate uses; it
    must join `knowledge_revisions` and select the current revision's `body`, which
    is exactly what the metadata read must not do. Asserting the join is present
    keeps the metadata pins from passing vacuously -- a suite in which *no* read
    joined the body would satisfy "the metadata read has no join" while the serve
    gate was itself broken.
    """
    upper = _ITEM_WITH_CURRENT_CONTENT_SQL.upper()

    assert "JOIN KNOWLEDGE_REVISIONS" in upper, (
        f"`_ITEM_WITH_CURRENT_CONTENT_SQL` no longer joins `knowledge_revisions`:\n"
        f"{_ITEM_WITH_CURRENT_CONTENT_SQL!r}\nThe serve gate needs the current "
        f"revision's served text to recompute its hash (GHSA-3f65)."
    )
    assert re.search(r"\bbody\b", _ITEM_WITH_CURRENT_CONTENT_SQL, re.IGNORECASE) is not None, (
        f"`_ITEM_WITH_CURRENT_CONTENT_SQL` no longer selects the revision `body`:\n"
        f"{_ITEM_WITH_CURRENT_CONTENT_SQL!r}\nThis is the read the metadata gate "
        f"deliberately avoids; if it stops reading the body, the contrast the two "
        f"pins above rely on is gone."
    )
