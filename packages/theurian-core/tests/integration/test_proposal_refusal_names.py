"""What a refusal on the accept path may print of the author's own strings (#360).

``test_proposal_secret_scan.py`` proves the *scan* refuses what an acceptance
would land. This is the other half, and neither of the two can say it: a refusal
that fires for some entirely unrelated reason -- a name already taken, a body
that is not where the migration says it is, a document the parser cannot read --
prints the author's filename, ``contentFile`` or ``id`` on its way out, and
several of those refusals run *before* the scan does. Measured on ``63e3851``
under the shipped ``block`` default, a credential placed in any of the three was
echoed at full length into the terminal and into ``accept --json``.

Two kinds of test live here, and the first is the one that closes the class:

* :func:`test_every_interpolation_in_a_message_is_gated_or_recorded` reflects
  over ``proposal_service.py``'s own syntax tree, so the population is *every*
  interpolation in that module rather than the ones a reader thought to
  enumerate. A new raw ``{name}`` in a new refusal reddens it without anyone
  remembering this file exists.
* The end-to-end tests drive representative members of that population through
  the real :class:`ProposalService`, because a gate the refusal path does not
  actually call is a gate that passes its own unit test.

**The population is one module's, and the boundary is deliberate.** The accept
path also reaches ``migration_loader.py``, which prefixes a landed migration's
filename onto every error it raises and is read by four other commands besides;
``_names``' own docstring records that as an out-of-module population, measured
and not closed. A reader who takes the reflection below for a whole-codebase
claim will be wrong about that one.

Its own module rather than an addition to ``test_proposal_secret_scan.py``,
which is already 3,500 lines: the fixtures below are that module's, copied for
the reason it records -- a fixture shared across files would have to move to a
``conftest`` and take every other test in those modules with it.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import os
import re
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Final

import pytest
import yaml
from fakes.clock import FrozenClock
from fakes.ids import SeededIdGenerator

from theurian.application import proposal_service
from theurian.application.item_labels import CurrentItem
from theurian.application.project_service import ProjectPaths, initialize_project
from theurian.application.proposal_service import (
    _AT_EVIDENCE,
    _MAX_NAME_CHARS,
    _MAX_REPORT_CHARS,
    _REDACTED_NAME,
    _REDACTED_REPORT,
    _TRUNCATED,
    ProposalError,
    ProposalRequest,
    ProposalService,
    _bounded,
    _names,
    _their_words,
)
from theurian.cli.migration_pipeline import current_item_in, rehearse_migration_set
from theurian.domain.enums import KnowledgeKind
from theurian.domain.errors import IrregularSourceFileError
from theurian.domain.identifiers import AgentId, ItemId, MigrationId, ProjectId, TaskId
from theurian.domain.knowledge import SourceAnchor
from theurian.domain.migration import Migration
from theurian.domain.project import DEFAULT_KNOWLEDGE_DIRECTORY
from theurian.domain.proposal import Evidence, is_migration_file_name
from theurian.domain.values import MARKDOWN
from theurian.infrastructure.filesystem.migration_loader import (
    load_migrations,
    validate_migration_document,
)
from theurian.security.content_secrets import _MAX_TOKEN_CHARS, scan_text
from theurian.security.yaml_loading import MAX_RENDERED_SCALAR_CHARS

pytestmark = pytest.mark.integration

SCHEMAS = Path(__file__).resolve().parents[4] / "schemas"

ANCHOR = SourceAnchor(
    provider="git",
    source_uri="https://github.com/acme/api/commit/0123456789abcdef",
    commit_sha="0123456789abcdef",
)

EVIDENCE = Evidence(
    agent_id=AgentId("claude-code"),
    task_id=TaskId("task-7"),
    model="claude-opus-5",
    reasoning="The review thread on #41 settled the retry budget at three attempts.",
    anchors=(ANCHOR,),
)

CLEAN_BODY: Final = "# Retry policy\n\nThree attempts, then fail loudly.\n"

#: A credential spelled the way a *migration filename* can carry one. The name
#: pattern is ``<ulid>-[a-z0-9]+(-[a-z0-9]+)*.yaml``, so only a lower-case family
#: fits in one; ``openai-api-key`` is ``sk-`` plus 20 or more candidate
#: characters. Derived rather than drawn, for the reason
#: ``test_proposal_secret_scan.py``'s ``PLANTED_TOKEN`` records: a drawn fixture
#: reddens the suite for its own luck, and no credential-shaped literal then
#: exists in the file.
NAME_SECRET: Final = (
    "sk-" + hashlib.sha256(b"theurian refusal-name fixture (#360)").hexdigest()[:40]
)

#: The same, for a second channel, so re-seeding one fixture cannot silently
#: change what another one tests.
ID_SECRET: Final = "sk-" + hashlib.sha256(b"theurian refusal-id fixture (#360)").hexdigest()[:40]

#: A credential at the ``openai-api-key`` family's 20-character floor. Short
#: enough to survive PyYAML's own snippet window whole, which is what makes the
#: parser-error channel a full-length echo rather than a truncated one.
REPORT_SECRET: Final = "sk-" + "a" * 20

#: The *generic* family, for the straddle sweep, because the two families fail
#: the boundary differently: a prefix family loses its anchor as soon as the cut
#: passes ``sk-``, while ``high-entropy-token`` keeps matching every shortened
#: run that still clears the 32-character floor -- which is why it published 31
#: of its 43 characters where ``sk-`` published 22. Base64url of a digest, so it
#: carries the mixed case and the digit the class gate wants without being drawn.
HIGH_ENTROPY_SECRET: Final = (
    base64.urlsafe_b64encode(hashlib.sha256(b"theurian straddle fixture (#360 R1-B)").digest())
    .decode()
    .rstrip("=")
)


@pytest.fixture
def paths(tmp_path: Path) -> Iterator[ProjectPaths]:
    root = tmp_path / "demo"
    root.mkdir()
    project = ProjectPaths(root=root, knowledge_dir=root / DEFAULT_KNOWLEDGE_DIRECTORY)
    initialize_project(project)
    yield project


@pytest.fixture
def service(paths: ProjectPaths) -> ProposalService:
    def current_item(item_id: ItemId) -> CurrentItem | None:
        loaded = load_migrations(paths.root, paths.migrations, SCHEMAS)
        return current_item_in(
            loaded, item_id, paths=paths, project_id=ProjectId("demo"), clock=FrozenClock()
        )

    def landed_migration(migration_id: MigrationId) -> Migration | None:
        loaded = load_migrations(paths.root, paths.migrations, SCHEMAS)
        return loaded.migration_set.get(migration_id)

    def landed_migrations() -> Collection[Migration]:
        loaded = load_migrations(paths.root, paths.migrations, SCHEMAS)
        return loaded.migration_set

    return ProposalService(
        paths=paths,
        project_id=ProjectId("demo"),
        clock=FrozenClock(),
        ids=SeededIdGenerator(),
        validate=lambda document: validate_migration_document(document, SCHEMAS),
        current_item=current_item,
        landed_migration=landed_migration,
        landed_migrations=landed_migrations,
        rehearse=lambda candidate: rehearse_migration_set(candidate, clock=FrozenClock()),
    )


def _request(body: str = CLEAN_BODY) -> ProposalRequest:
    return ProposalRequest(
        item_id=ItemId("architecture.retry-policy"),
        title="Retry policy",
        kind=KnowledgeKind.ARCHITECTURE,
        owner="platform-team",
        author="platform-team@example.com",
        description="Record the retry budget the API review settled on.",
        body=body,
        content_type=MARKDOWN,
        evidence=EVIDENCE,
        source_anchors=(ANCHOR,),
    )


def _published(error: ProposalError) -> str:
    """Everything one refusal puts in front of a caller.

    Both halves, because ``--json`` publishes both: ``cli.commands._fail`` writes
    ``{"error": str(exc), "remedy": exc.remedy}``, so a value withheld from the
    message and repeated in the remedy is published all the same.
    """
    return f"{error}\n{error.remedy}"


# -- the class: every interpolation that can reach a caller ------------------

#: The gates a string reaching a message must pass through. Matched on the
#: *expression text* rather than by resolving the call, so the reflection below
#: needs no import graph: a new gate has to be named here to be recognised, which
#: is the point -- a helper that quietly stops scanning would not be a gate.
_GATES: Final = (
    "_names(",
    "_one_name(",
    "_plain(",
    "_rendered_scalar(",
    "_their_words(",
)

#: Every string reaching a message in ``proposal_service.py`` that is *not*
#: routed through a gate, with why that particular one needs none. This is an
#: allowlist and not a description: an entry absent from it is a failure, so a
#: new raw ``{name}`` reddens
#: :func:`test_every_interpolation_in_a_message_is_gated_or_recorded` whether or
#: not anyone remembers this file.
#:
#: **Keyed on (enclosing function, expression), and the pair is load-bearing.**
#: Keyed on the expression alone, eleven of its rows were bare identifiers --
#: ``name``, ``named``, ``head``, ``at``, ``index`` -- and a bare identifier is a
#: module-wide wildcard: round one reintroduced #360's exact defect, spelled
#: ``name = path.name`` at a real refusal site, and it SURVIVED the full suite
#: with this reflection green, because some *other* function's ``name`` had
#: earned the row. The pair confines each reason to the site it was written
#: about. ``ast.unparse`` normalises whitespace and quoting, so a reformat does
#: not redden it and a change of expression does.
#:
#: **A reason that is true by a different argument is a different row.** Two of
#: these were false as written before round one attacked them, and both were
#: false in the same way: a true sentence about one site, copied to another where
#: something else is what makes it safe.
#:
#: **What the pair key still cannot tell apart, measured.** A function *name* is
#: not unique in a module, so four rows are keyed on names that could recur:
#: ``__post_init__`` twice (a dataclass hook, so a second dataclass here would
#: share it) and ``refuse`` twice (a nested helper inside
#: :func:`_unmoved_generated_bodies`, so a second nested ``refuse`` would too). A
#: new site of either name using one of those same expressions would inherit a
#: reason written about a different one. Checked at this commit: zero lambdas,
#: zero decorator interpolations, zero rows attributed to ``<module>``, and the
#: only duplicated function name in the module is ``__init__``, which carries no
#: rows. This is a far narrower residual than the module-wide wildcard the key
#: replaced -- two names rather than every bare identifier -- and it is recorded
#: rather than closed because qualifying by line number would redden on every
#: edit above a row.
_UNGATED_BY_CONSTRUCTION: Final[Mapping[tuple[str, str], str]] = {
    # -- validated identifiers, and the messages built out of them -----------
    # A `ProposalId` is a ULID, so nothing a caller typed survives into
    # `location.relative` or a searched-directory list.
    ("_ambiguous_locations", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_evidence_indeterminate", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_inferred_answer", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_no_migration_error", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_require_directory", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_require_migration", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_unreadable", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("refuse", "proposal_id.value"): "ProposalId, an anchored ULID",
    ("_edit_cure", "revision.value"): "RevisionId, an anchored ULID",
    ("_refuse_if_migration_present", "migration_id.value"): "MigrationId, an anchored ULID",
    ("_no_migration_error", "recorded.value"): "MigrationId, an anchored ULID",
    ("_refuse_a_reported_upsert", "row.migration_id.value"): "MigrationId, an anchored ULID",
    ("_refuse_a_landed_overwrite", "first.migration_id.value"): "MigrationId, an anchored ULID",
    ("_check_expected_revision", "current.value"): "RevisionId, an anchored ULID",
    ("_check_expected_revision", "expected.value"): "RevisionId, an anchored ULID",
    # NOT "an anchored pattern", which was the reason here and is false:
    # `_DOTTED_PATTERN` is lower-case kebab with dots, and `sk-<40 hex>` matches
    # it exactly (measured). What makes this one safe is provenance, not shape --
    # `_check_expected_revision` runs only from `draft`, so the value is the
    # caller's own `--item-id` on this very invocation, not content arriving
    # through a committed proposal directory. It is the caller's to read back.
    ("_check_expected_revision", "request.item_id.value"): (
        "the caller's own --item-id on this invocation, not third-party content"
    ),
    ("_ambiguous_locations", "location.relative"): "built from a validated ULID",
    ("_evidence_indeterminate", "location.relative"): "built from a validated ULID",
    ("_evidence_unscannable", "location.relative"): "built from a validated ULID",
    ("_require_directory", "location.relative"): "built from a validated ULID",
    ("_secret_refusal", "location.relative"): "built from a validated ULID",
    ("_union_refusal", "location.relative"): "built from a validated ULID",
    ("_require_directory", "self._within_project(parent)"): (
        "a project-relative path of this module's own parent directories"
    ),
    ("_require_directory", "' or '.join(searched)"): "the two proposal parents, ULID-free",
    ("_require_directory", "' and '.join(searched)"): "the two proposal parents, ULID-free",
    # -- the OS's own words, never `str(exc)` --------------------------------
    # `str(OSError)` carries the absolute filename and with it the machine's
    # home directory; `strerror` is the OS's category for the failure.
    ("_unreadable", "error.strerror or 'it could not be read'"): "OSError.strerror, or a literal",
    ("refuse", "error.strerror or 'it could not be read'"): "OSError.strerror, or a literal",
    ("_commit", "exc.strerror or 'the write failed'"): "OSError.strerror, or a literal",
    ("_ensure_local_is_ignored", "reason"): "OSError.strerror, or a literal",
    # The `fallthrough` is each caller's own literal, and it is part of the key:
    # one shared default was right for the indeterminate diagnosis and a false
    # statement for the scan, which never parses anything (round 1, M-6).
    (
        "_evidence_indeterminate",
        "_evidence_failure_reason(error, fallthrough='it is not a JSON object')",
    ): "a fixed table keyed on the exception's type, never its text",
    (
        "_evidence_unscannable",
        "_evidence_failure_reason(error, fallthrough='the security layer refused it')",
    ): "a fixed table keyed on the exception's type, never its text",
    # -- gated where they were built, interpolated again here ----------------
    # One hop, and the hop is named. Splitting these is what round one asked
    # for: as a single `named` row, the reason below was *false* at the
    # `_ambiguous_locations` site, which never calls `_names` at all.
    ("_unreadable", "named"): "assigned from _names two lines above",
    ("_read_failure_remedy", "named"): "the gated name _unreadable passed in",
    ("_permission_remedy", "named"): "the gated name _unreadable passed in",
    ("_permission_remedy", "named_parent"): "assigned from _names two lines above",
    ("_remove_proposal_sources", "leftover"): "assigned from _names two lines above",
    ("_read_failure_remedy", "self._permission_remedy(error, named)"): (
        "a remedy built from the gated name above"
    ),
    # A different `named` entirely, and safe for a different reason: it is
    # `" and ".join(location.relative)`, so it is ULID-derived like every other
    # `location.relative` row and reaches `_names` nowhere.
    ("_ambiguous_locations", "named"): "the two locations joined, each built from a ULID",
    ("_read_failure_remedy", "self._MIGRATIONS_TAIL"): "this module's own literal",
    # -- this module's own literals, and integers ----------------------------
    ("__post_init__", "AUTHORED_IN_THEURIAN"): "a domain literal",
    ("_refuse_a_document_the_schema_rejects", "MIGRATION_API_VERSION"): "a domain literal",
    ("_refuse_past_the_operation_cap", "MAX_UPSERT_OPERATIONS"): "this module's own constant",
    # `raw` is an operation's `op`, interpolated only inside the arms reached
    # *after* `OperationKind(raw)` succeeded -- so it is one of the fourteen
    # closed OperationKind values, this build's own vocabulary, never arbitrary
    # caller text (ADR-0032 decision 3's op-set gate).
    ("_refuse_operations_outside_the_v1_set", "raw"): "a value of the closed OperationKind enum",
    # A permissive-move row's label field and its two values: the `LabelField` literal
    # and closed `KnowledgeStatus` / `Sensitivity` members the engine set, never text.
    ("_refuse_a_reported_upsert", "row.field"): "a LabelField literal, status or sensitivity",
    ("_refuse_a_landed_overwrite", "first.field"): "a LabelField literal, status or sensitivity",
    ("_refuse_a_reported_upsert", "row.before.value"): "a closed KnowledgeStatus/Sensitivity value",
    ("_refuse_a_reported_upsert", "row.after.value"): "a closed KnowledgeStatus/Sensitivity value",
    ("_refuse_a_reported_upsert", "landed"): "one of this function's two literals",
    ("_refuse_a_landed_overwrite", "first.before.value"): "a closed status or sensitivity value",
    ("_refuse_a_landed_overwrite", "first.after.value"): "a closed status or sensitivity value",
    ("_refuse_a_landed_overwrite", "landed"): "one of this function's two literals",
    ("_evidence_indeterminate", "EVIDENCE_FILE"): "this module's own constant",
    ("_evidence_unscannable", "EVIDENCE_FILE"): "this module's own constant",
    ("_inferred_answer", "EVIDENCE_FILE"): "this module's own constant",
    ("_landed_text", "_AT_BODY_CONTENT"): "a finding-location literal (#349)",
    ("_landed_text", "_AT_BODY_PATH"): "a finding-location literal (#349)",
    ("__post_init__", "name"): "a field name from a fixed tuple in the loop above",
    ("_fields", "name"): "a field name from an allowlist tuple, never a document key",
    ("_authored_strings", "at"): "a finding location built from this module's literals (#349)",
    ("_fields", "at"): "a finding location built from this module's literals (#349)",
    ("_list_strings", "at"): "a finding location built from this module's literals (#349)",
    ("_metadata_strings", "at"): "a finding location built from this module's literals (#349)",
    ("_authored_strings", "index"): "an integer position",
    ("_landed_text", "index"): "an integer position",
    ("_list_strings", "index"): "an integer position",
    ("_metadata_strings", "index"): "an integer position",
    ("_refuse_past_the_operation_cap", "count"): "an integer the caller is deliberately told",
    # `draft`'s byte-cap refusal: `len(...)` of `request.body.encode("utf-8")` is an
    # `int`, the body's length in bytes, so no character of the body is rendered.
    ("draft", "len(body_bytes)"): "an int: the UTF-8 byte length of the body, no body text",
    ("draft", "MAX_SOURCE_FILE_BYTES"): "an imported integer constant, theurian.security.paths",
    # -- the gate's own internals --------------------------------------------
    ("_one_name", "head"): "what _bounded returned, inside the gate itself",
    ("_one_name", "_TRUNCATED"): "this module's own constant",
    ("_plain", "head"): "what _bounded returned, inside the gate itself",
    ("_plain", "_TRUNCATED"): "this module's own constant",
    ("_names", "shown"): "names already through _one_name, inside _names",
    ("_names", "remaining"): "an integer count, inside _names",
    # The accept scan of what a declaration covers (ADR-0042 decision 3.7): finding
    # locations built from `_AT_COVERED`, integer positions and
    # `authored_anchor_strings`' fixed field names; the body, title, anchor value and
    # note are the scanned text, not part of the location.
    ("_scan_covered_history", "_AT_COVERED"): "a finding-location literal",
    ("_scan_covered_history", "index"): "an integer position",
    ("_scan_covered_history", "location.relative"): "built from a validated ULID",
    ("_covered_text", "at"): "a finding location built from `_AT_COVERED` and an integer",
    ("_covered_text", "index"): "an integer position",
    ("_covered_text", "name"): "a field name from authored_anchor_strings' fixed tuple",
    # -- arguments to an error type that renders them itself -----------------
    # `IrregularSourceFileError` interpolates `shape` and `referrer`; the
    # `referrer` at both sites is gated, and `shape` is a literal from the fixed
    # vocabulary `read_source_file` chooses from (never a path).
    ("_read_within_project", "exc.shape"): "a fixed shape literal from the security layer",
    ("_commit", "exc.shape"): "a fixed shape literal from the security layer",
    # `PathEscapeError` renders NEITHER positional argument: with `entry=None`
    # -- which is every construction in this module -- its message is the fixed
    # "Path escapes the permitted root" and its remedy names no path.
    # `tests/unit/test_path_security.py::
    # test_no_reachable_refusal_branch_echoes_the_attacker_supplied_path` is what
    # holds that. These rows exist so that passing `entry=` from here, which IS
    # rendered, reddens the reflection.
    ("_within_project", "str(path)"): "PathEscapeError renders no positional argument",
    ("_within_project", "str(self._paths.root)"): "PathEscapeError renders no positional argument",
    ("_reject_symlink_in_chain", "str(path)"): "PathEscapeError renders no positional argument",
    ("_reject_symlink_in_chain", "str(root)"): "PathEscapeError renders no positional argument",
    ("_destination_of", "content_file"): "PathEscapeError renders no positional argument",
    ("_destination_of", "str(knowledge)"): "PathEscapeError renders no positional argument",
}


#: Error types this module constructs whose *arguments* become message text
#: somewhere else. An f-string walk cannot see these: the value is handed over as
#: an argument and the interpolation happens in the other module's
#: ``__init__`` -- which is exactly how ``IrregularSourceFileError``'s
#: ``referrer`` carried an author's ``contentFile`` character-for-character into
#: both halves of a CP-2 payload while the reflection stayed green (round 1,
#: R1-A face ii).
#:
#: Only the types whose constructor *renders* what it is given belong here.
#: ``ProposalError`` and its subclasses build their own text from f-strings in
#: this module, so the walk already sees their arguments as interpolations;
#: listing them again would double-count without adding a check.
_RENDERING_ERROR_TYPES: Final = frozenset({"IrregularSourceFileError", "PathEscapeError"})


def _callee(node: ast.expr) -> str:
    """The bare name a call's callee ends in, for ``Name`` and ``Attribute`` alike."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _interpolations() -> list[tuple[int, str, str]]:
    """Every string this module hands to a message, with its line.

    Two shapes, because one of them is invisible to the other's walk:

    * **f-string interpolations**, over the whole module and not only the error
      constructions -- a remedy is assembled by
      :meth:`ProposalService._read_failure_remedy` *outside* the
      ``ProposalError(...)`` call that publishes it, so a walk scoped to error
      constructions would call that remedy unreachable and miss it.
    * **arguments to an error type that renders them itself**
      (:data:`_RENDERING_ERROR_TYPES`). A value handed to another module's
      constructor never becomes an ``ast.FormattedValue`` here, so the f-string
      walk is structurally blind to it. That blindness was not theoretical: it
      is where round one's second R1-A face lived.

    An argument that needs no gate is not special-cased here: it goes in the same
    allowlist every f-string uses, so the two shapes are judged by one rule and
    not by two.

    **What is still invisible, measured rather than assumed.** This sees f-string
    interpolation and the two error constructors above, so seven other ways to
    put a value into a string would pass it: ``%``-formatting, ``str.format``,
    ``str.join``, ``+`` concatenation, ``string.Template``, ``textwrap`` over a
    built value, and a message assembled in a list and joined at the end. None of the
    seven is walked, ``str.join`` and list-assembled messages included.

    The ``+`` sites that add a value no gated helper produced, keyed as a chain of
    ``+`` holding a string literal and a non-literal operand in ``proposal_service.py``:
    ``_redraft_remedy`` (MigrationIds, grammar-pinned by
    ``test_no_remedy_prints_a_dependson_token_outside_the_migration_id_grammar``; and
    ``location.relative``) and ``_removal_cure`` (ItemIds checked by ``_one_name``, pinned
    by ``test_a_remedy_never_prints_an_id_the_refusals_message_redacts``; body paths
    checked by ``_printable_body`` and ``_one_name``, pinned by
    ``test_a_body_path_outside_the_plain_grammar_leaves_the_directory_only_cure``; and
    ``location.relative``). ``_floor_refusal`` and ``_union_refusal`` concatenate already
    gated output. The end-to-end tests below would catch another such edit; neither
    alone is the guard.

    Each is returned with the function that encloses it, because the allowlist is
    keyed on the pair -- see :data:`_UNGATED_BY_CONSTRUCTION` for what a
    bare-identifier key let through.
    """
    tree = ast.parse(inspect.getsource(proposal_service))
    scopes = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]

    def enclosing(lineno: int) -> str:
        # Innermost wins: a nested `def` inside a method -- `refuse` inside
        # `_unmoved_generated_bodies` is the live one -- owns its own rows, and
        # taking the outermost would merge them with its parent's.
        names = [
            node.name
            for node in scopes
            if node.lineno <= lineno <= (node.end_lineno or node.lineno)
        ]
        return names[-1] if names else "<module>"

    found = [
        (node.lineno, enclosing(node.lineno), ast.unparse(node.value))
        for node in ast.walk(tree)
        if isinstance(node, ast.FormattedValue)
    ]
    found.extend(
        (argument.lineno, enclosing(argument.lineno), ast.unparse(argument))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _callee(node.func) in _RENDERING_ERROR_TYPES
        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
    )
    return found


def test_the_reflection_finds_the_interpolations_it_claims_to_range_over() -> None:
    """The positive control on the test below, which is vacuous without it.

    A walk that found nothing -- a renamed module, a changed AST node type --
    would report every interpolation gated and pass. Two floors: there are
    interpolations at all, and the two shapes the allowlist and the gate set are
    each meant to cover are both present.
    """
    found = _interpolations()

    assert len(found) > 50, f"the walk found only {len(found)} interpolations; it is not reaching"
    assert any(expression.startswith(_GATES) for _, _, expression in found), (
        "the walk found no gated interpolation, so the gate set matches nothing"
    )
    keys = {(function, expression) for _, function, expression in found}
    assert keys & set(_UNGATED_BY_CONSTRUCTION), (
        "the walk found none of the allowlisted rows, so the allowlist matches nothing"
    )
    # The blind spot R1-A face (ii) lived in, held open by name: an f-string-only
    # walk returns nothing for this line, so a green reflection would say nothing
    # about it.
    assert any(
        function == "_read_within_project" and expression.startswith("_plain(")
        for _, function, expression in found
    ), "the walk no longer reaches an error constructor's arguments"


def test_every_allowlisted_row_matches_an_interpolation_the_walk_reaches() -> None:
    """A row matching nothing is an exemption nobody reads: it would silently cover the next
    site that happens to spell the same pair (#942)."""
    walked = {(function, expression) for _, function, expression in _interpolations()}

    assert sorted(set(_UNGATED_BY_CONSTRUCTION) - walked) == []


def test_every_interpolation_in_a_message_is_gated_or_recorded() -> None:
    """The class #360 names, closed by population rather than by site.

    The issue's own table listed seven sites. Reading for them found seven; this
    walk finds every interpolation in the module, which is what a *class* closure
    needs: a refusal added next year with a raw ``{path.name}`` in it is caught
    here, and no reviewer has to have read this file.

    An addition is either routed through one of :data:`_GATES` or added to
    :data:`_UNGATED_BY_CONSTRUCTION` with the reason it needs no gate -- and
    writing that reason down is the review, because it is the sentence that is
    false when the value is in fact the author's.
    """
    raw = sorted(
        (lineno, function, expression)
        for lineno, function, expression in _interpolations()
        if not expression.startswith(_GATES)
        and (function, expression) not in _UNGATED_BY_CONSTRUCTION
    )

    assert raw == [], (
        "these interpolations reach a message ungated and unrecorded; route each through "
        f"_names/_their_words/_rendered_scalar or record why it needs no gate: {raw}"
    )


# -- the gate itself ---------------------------------------------------------


def test_the_planted_names_are_reported_by_the_detector() -> None:
    """The positive control every test below rests on.

    Each asserts that a refusal withholds a planted credential. A plant the
    detector does not report would be withheld by nothing at all and every one of
    them would pass against the unfixed build.
    """
    for label, planted in (
        ("NAME_SECRET", NAME_SECRET),
        ("ID_SECRET", ID_SECRET),
        ("REPORT_SECRET", REPORT_SECRET),
    ):
        families = [finding.family for finding in scan_text(planted)]
        assert families == ["openai-api-key"], (
            f"the detector reports {families or 'nothing'} for {label}, so a redaction test "
            f"built on it would be testing nothing"
        )


def test_a_name_the_detector_reports_is_withheld_whole_and_not_in_part() -> None:
    """No prefix, no suffix, no elision of the middle -- a literal instead.

    A partial echo is the walk-around ``SecretFinding``'s four-character bound
    exists to prevent, and it is the shape ``_landed_text`` already refuses for a
    finding's *location*. The assertion is on the longest run rather than on the
    whole name, because "the whole name is absent" is satisfied by an
    implementation that drops one character.
    """
    rendered = _names([f"{NAME_SECRET}.yaml"])

    assert rendered == _REDACTED_NAME, f"a dirty name was rendered as {rendered!r}"
    longest = max(NAME_SECRET.split("-"), key=len)
    assert longest not in rendered, f"{longest!r} survived into {rendered!r}"


def test_both_bounds_hold_the_values_their_reasons_were_written_about() -> None:
    """The two constants are pinned by their *values*, not by fixtures built from them.

    Every other test here sizes its fixture off the constant -- ``"a" *
    (_MAX_NAME_CHARS + 500)`` -- so all of them move with it and none of them
    holds it. Setting ``_MAX_NAME_CHARS = 10_000_000`` survived the full suite,
    which restores #339's own defect (an unbounded ``contentFile`` echoed into a
    terminal) with everything green (round 1, M-1).

    Derived and not literal: ``_MAX_NAME_CHARS`` is *defined* as
    ``MAX_RENDERED_SCALAR_CHARS`` on the recorded ground that a second number
    beside it would be two answers to one question, so recomputing that identity
    is what pins it. ``_MAX_REPORT_CHARS`` has no such source and is asserted
    outright, against the two measurements its own comment records: 779 and 763
    characters, which it must clear, and a ceiling that keeps it a bound at all.
    """
    assert _MAX_NAME_CHARS == MAX_RENDERED_SCALAR_CHARS == 200, (
        "the name bound has drifted from the codebase's own answer to how much of an untrusted "
        "scalar may be interpolated; #339's echo is bounded by this number and nothing else"
    )
    assert _MAX_REPORT_CHARS == 2000, "the report bound moved without its reason moving"
    longest_legitimate_report = 779
    assert longest_legitimate_report < _MAX_REPORT_CHARS, (
        "the report bound now cuts the longest legitimate diagnosis this gate was measured "
        "against, which is the failure that made it a second constant"
    )


def test_every_withheld_literal_says_something() -> None:
    """Three of the four redaction literals emptied out green (round 1, M-2).

    ``endswith("")``, ``x == ""`` after an empty return, and ``"" in message``
    are all vacuously true, so ``_TRUNCATED``, ``_REDACTED_REPORT`` and
    ``_AT_EVIDENCE`` could each be blanked with the suite still passing --
    publishing a cut with no marker, a withheld report as the empty string, and a
    finding located by nothing. ``_REDACTED_NAME`` was held, by an equality
    against a non-empty value; the asymmetry is the whole finding.

    Content and not only non-emptiness: a literal reduced to ``"x"`` is non-empty
    and says nothing, so each is checked for the word that carries its meaning.
    """
    for literal, word in (
        (_TRUNCATED, "truncated"),
        (_REDACTED_NAME, "secret"),
        (_REDACTED_REPORT, "secret"),
        (_AT_EVIDENCE, "evidence"),
    ):
        assert literal.strip(), "a redaction literal is empty, so every assertion on it is vacuous"
        assert word in literal, f"{literal!r} no longer says {word!r}, so it explains nothing"


def test_a_clean_name_is_still_quoted_and_whole() -> None:
    """AC-2: the bound must not mangle the names this product mints itself.

    ``_looks_like_a_secret`` subtracts Theurian's own ULIDs before it judges,
    which is what makes this possible at all: all 26 of this repository's
    committed migration filenames scored above the entropy floor before that
    subtraction. A generated migration filename, a generated body path and a bare
    ULID all have to come out readable, or the fix for #360 has broken every
    ordinary refusal on the path.
    """
    generated = "01K3Z8Q9V4MRB7T2XNFCD5HGJW-retry-policy.yaml"
    assert is_migration_file_name(generated), "the fixture is not a name accept would ever see"

    for name in (
        generated,
        "architecture/retry-policy.01K3Z8Q9V4MRB7T2XNFCD5HGJW.md",
        "../knowledge/architecture/retry-policy.01K3Z8Q9V4MRB7T2XNFCD5HGJW.md",
        "01K3Z8Q9V4MRB7T2XNFCD5HGJW",
    ):
        assert _names([name]) == repr(name), f"{name!r} was mangled by the bound"


def test_a_name_past_the_bound_is_cut_and_says_so_without_publishing_its_length() -> None:
    """A ``contentFile`` is a raw YAML scalar, so its length is the author's.

    ``_MAX_NAMES_LISTED`` bounded how many names a refusal lists and nothing about
    how long one is: the ``_body_moves`` refusal echoed the whole scalar. The
    marker sits outside the quotes so a name that genuinely ends in an ellipsis is
    still tellable from one that was cut, and it carries no count -- how much was
    dropped is the contributor's number, the same reason ``_secret_refusal``
    suppresses ``_names``' own "and N more" tail.
    """
    long_name = "a" * (_MAX_NAME_CHARS + 500)

    rendered = _names([long_name])

    assert rendered.endswith(_TRUNCATED), f"the cut is not marked: {rendered!r}"
    assert len(rendered) < _MAX_NAME_CHARS + 50, f"the cut did not happen: {len(rendered)}"
    assert str(len(long_name)) not in rendered, "the refusal published the name's own length"


def test_the_scan_reads_the_whole_string_and_the_cut_happens_after_it() -> None:
    """Three directions, and the third is the one that was wrong (round 1, R1-B).

    A credential wholly inside the cut has to redact, and a credential wholly
    past it has to redact too -- the second is what cutting first got wrong, by
    scanning only the head, and it is what made the straddle a leak.

    **The reason both scans are needed is not set containment.** Round one
    defended scanning the whole with "the scanned set is a superset of the
    printed set, so nothing can drift in between", by analogy with GHSA-3f65.
    That analogy is false: containment says nothing about how a *detector*
    answers, and this one is not monotone under truncation in either direction
    (``test_a_credential_whose_run_overruns_the_family_cap_is_still_withheld``
    is the other direction, and it published 43 of 43). What holds is the direct
    property: every string that prints has itself been scanned, as printed.
    """
    # A path separator either side of the plant: `openai-api-key` anchors on
    # `\bsk-`, and a run of `b` immediately before it is a word character that
    # denies the boundary -- the plant would then be reported by nothing and the
    # assertions below would be the only thing that noticed.
    past_the_cut = "b" * _MAX_NAME_CHARS + f"/{NAME_SECRET}"
    inside_the_cut = f"{NAME_SECRET}/" + "b" * _MAX_NAME_CHARS

    assert scan_text(past_the_cut), "the fixture plants nothing the detector reports"
    assert scan_text(inside_the_cut), "the fixture plants nothing the detector reports"
    assert _bounded(inside_the_cut, _MAX_NAME_CHARS) is None, (
        "a credential inside the cut was not caught"
    )
    assert _bounded(past_the_cut, _MAX_NAME_CHARS) is None, (
        "a credential past the cut was not caught, so the scan ran on the cut text and a "
        "credential straddling the boundary would publish its head"
    )


#: The padding that puts :data:`NAME_SECRET`'s candidate run exactly *at* the
#: four ``{n,255}`` families' cap. Derived from the detector's own constant and
#: the fixture's own length, never written as 215: the cliff below *is* this
#: arithmetic, and a hardcoded copy would keep passing if the cap moved while the
#: leak it guards moved with it. The cap counts characters after the ``sk-``
#: literal, which is what makes it 215 and not 255.
_PADDING_AT_THE_CAP: Final = _MAX_TOKEN_CHARS - (len(NAME_SECRET) - len("sk-"))


def test_a_credential_whose_run_overruns_the_family_cap_is_still_withheld() -> None:
    """The other direction of the same non-monotonicity (round 2, HIGH-1).

    Four of the detector's six specific families are ``{n,255}`` followed by a
    negative lookahead over their own character class, so a candidate run
    *longer* than that cap matches nothing: every backtrack lands on a candidate
    character and the lookahead never succeeds. ``-`` and ``_`` are candidate
    characters, so an ordinary descriptive slug after a credential pushes the run
    past it -- this needs no adversarial padding.

    Scanning the whole *alone* then inverts into a leak worse than the straddle
    it was fixing: the cut brings the run back under the cap, so the head scans
    dirty while the whole scans clean, and the head is what prints -- the entire
    43-character credential, in the message and again in the remedy, under the
    shipped ``block`` default. Scanning both is what catches it, and the head is
    the scan that does.

    **No separator between the token and the padding**, which is the whole point:
    every other fixture in this file puts a ``/`` there, and a separator ends the
    candidate run at the token, so no fixture carrying one can build an over-long
    run at all. That is why three green pins sat over this.
    """
    overrun = NAME_SECRET + "a" * (_PADDING_AT_THE_CAP + 1)

    assert scan_text(NAME_SECRET), "the fixture plants nothing the detector reports"
    assert not scan_text(overrun), (
        "the detector reports the overrun shape whole, so this test no longer drives the "
        "non-monotonicity it exists for -- re-derive the padding from the family cap"
    )
    assert _bounded(overrun, _MAX_NAME_CHARS) is None, (
        "a credential whose candidate run overruns the family cap printed in full; the whole "
        "was scanned and the whole is exactly what the cap defeats, so the head must be too"
    )


def test_one_character_of_run_decides_whether_the_detector_reports_it() -> None:
    """The cliff, as a boundary case rather than a curve (adversarial e38).

    The cap is exact, not fuzzy: a run of :data:`_MAX_TOKEN_CHARS` after ``sk-``
    is matched, and one character more matches nothing. Both sides are asserted,
    because "the detector reports it" is satisfied by a detector that reports
    everything and "the gate withholds it" by a gate that withholds everything.

    This is the *detector's* boundary and not the gate's, which is why it is
    asserted on ``scan_text``. The gate's answer is checked beside it so that the
    one character cannot change what a refusal prints.
    """
    at_the_cap = NAME_SECRET + "a" * _PADDING_AT_THE_CAP
    past_the_cap = NAME_SECRET + "a" * (_PADDING_AT_THE_CAP + 1)

    assert scan_text(at_the_cap), "a run exactly at the cap should still be reported"
    assert not scan_text(past_the_cap), (
        "a run one character past the cap is still reported, so the cliff has moved and the "
        "overrun test above is driving nothing"
    )
    assert _bounded(at_the_cap, _MAX_NAME_CHARS) is None, "the reported run was printed"
    assert _bounded(past_the_cap, _MAX_NAME_CHARS) is None, (
        "one character of padding turned a withheld credential into a printed one"
    )


def test_the_report_bound_cannot_recover_an_overrun_run_and_that_is_recorded() -> None:
    """The residual the fix does not close, pinned to the mechanism that causes it.

    The name bound recovers an over-long run because 200 characters is narrower
    than the cap: the cut *shortens* the run back under it and the head scans
    dirty. The report bound is 2,000, so the head keeps the run over the cap and
    neither scan reports -- and when the string is shorter than the bound the two
    scans are literally the same scan. No ordering of them can help; the string
    prints.

    This is the detector's hole and not the gate's. It was leaking identically
    under every ordering this gate has had, and it is live in
    ``_scan_for_secrets`` itself, where an over-long tail on a *body* is not
    reported either. Asserted rather than left as prose so that fixing the
    detector reddens this and the residual gets removed from the record with it.
    """
    overrun = NAME_SECRET + "a" * (_PADDING_AT_THE_CAP + 1)

    assert not scan_text(overrun), "the detector now reports the overrun; the residual is closed"
    assert len(overrun) < _MAX_REPORT_CHARS, (
        "the fixture is longer than the report bound, so this would test the cut rather than "
        "the case where head and whole are the same string"
    )
    printed = _bounded(overrun, _MAX_REPORT_CHARS)
    assert printed is not None and NAME_SECRET in printed, (
        "the report bound now withholds an overrun run -- the recorded residual at `_bounded` "
        "and in the threat model is stale and must be removed"
    )


def test_another_components_words_are_bounded_and_redacted_but_not_quoted() -> None:
    """A parser's message is a sentence a reader finishes, not a name to copy.

    ``repr`` on a multi-line ``yaml.YAMLError`` is unreadable, so ``_their_words``
    renders unquoted -- which is the whole of the difference from ``_one_name``.
    The bound and the redaction are the same gate.
    """
    assert _their_words(ValueError("plainly wrong")) == "plainly wrong"
    assert _their_words(ValueError(f"refused {REPORT_SECRET}")) == _REDACTED_REPORT
    assert _their_words(ValueError("z" * (_MAX_REPORT_CHARS + 5))).endswith(_TRUNCATED)


# -- the population, driven through the real service -------------------------


def _renamed_to(directory: Path, slug: str) -> Path:
    """The proposal's migration file, renamed ``<its own ULID>-<slug>.yaml``.

    The ULID prefix is kept, so ``_require_filename_matches_id`` still agrees with
    the document's ``id`` and cannot be what refuses. A committed proposal
    directory is a contributor's (ADR-0013 point 7), so a hand-renamed file is
    the ordinary shape here and not a contrived one.
    """
    original = next(path for path in directory.iterdir() if is_migration_file_name(path.name))
    renamed = directory / f"{original.name.split('-', 1)[0]}-{slug}.yaml"
    assert is_migration_file_name(renamed.name), (
        f"{renamed.name!r} is not a name accept recognises as a migration, so the refusal under "
        f"test would be 'this proposal holds no migration' instead"
    )
    original.rename(renamed)
    return renamed


def test_a_name_already_in_place_is_refused_without_printing_the_name(
    service: ProposalService, paths: ProjectPaths
) -> None:
    """``_refuse_if_migration_present``, and it ran *before* the scan.

    The sharpest member of the class: the refusal fires on a name collision, has
    nothing to do with secrets, and reached the terminal ahead of the control
    that would have redacted the very same string. Reproduced on ``63e3851``:
    the whole ``sk-`` token, verbatim, under the shipped ``block`` default.
    """
    drafted = service.draft(_request())
    renamed = _renamed_to(drafted.directory, NAME_SECRET)
    paths.migrations.mkdir(parents=True, exist_ok=True)
    (paths.migrations / renamed.name).write_text("placeholder\n", encoding="utf-8")

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "already in .theurian/migrations/" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the filename was echoed whole: {published}"
    assert _REDACTED_NAME in published, "the refusal does not say a name was withheld"


def test_a_body_the_migration_cannot_find_is_refused_without_printing_its_path(
    service: ProposalService,
) -> None:
    """``_body_moves``, which is #339's face of this class, closed with it.

    #339 filed the missing-body refusal on its own; it is the same root cause as
    every other site here -- an author-written name interpolated into a refusal
    that runs before the scan -- so it closes with the class rather than beside
    it. Both names in the message are the author's: the ``contentFile`` as
    written and the tail it resolves to.
    """
    drafted = service.draft(_request())
    document = yaml.safe_load(drafted.migration_file.read_text(encoding="utf-8"))
    for operation in document["operations"]:
        if operation["op"] == "upsertRevision":
            operation["contentFile"] = f"../knowledge/architecture/{NAME_SECRET}.md"
    drafted.migration_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "is not in the proposal directory" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the contentFile was echoed whole: {published}"


def test_a_mismatched_id_is_refused_without_printing_the_id(service: ProposalService) -> None:
    """``_require_filename_matches_id``, on a value the schema has not seen yet.

    The ``id`` here is raw YAML: this check runs before stage-1 validation, so
    "it is a ULID" is exactly what has not been established. ``is_bounded_scalar``
    already refused an alias bomb before rendering it (#291); what it did not do
    is stop a 43-character credential, which is a perfectly bounded scalar.
    """
    drafted = service.draft(_request())
    document = yaml.safe_load(drafted.migration_file.read_text(encoding="utf-8"))
    document["id"] = ID_SECRET
    drafted.migration_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "filename ULID must equal" in published, "a different refusal fired"
    assert ID_SECRET not in published, f"the authored id was echoed whole: {published}"


def test_a_binary_id_is_refused_without_printing_what_it_decodes_to(
    service: ProposalService,
) -> None:
    """The same refusal, reached with a value that is not a ``str`` (round 1, R1-A).

    ``_rendered_scalar`` used to select its gate by *type*: a ``str`` went through
    the gate and everything else took a bare ``repr``, on the recorded ground that
    ``is_bounded_scalar`` admits only "a bool, a number, ``None`` or a timestamp".
    The enumeration was wrong. ``_StrictLoader`` is a ``SafeLoader``, so
    ``!!binary`` constructs ``bytes``; ``is_bounded_scalar`` admits ``bytes``
    under the render cap explicitly; and ``repr(bytes)`` spells the decoded
    credential verbatim. Both reviewers reproduced it through the real CLI under
    the shipped ``block`` default, at a refusal that fires before the scan.

    No real corpus produces a ``!!binary`` id -- ``draft`` writes a ULID string --
    which is exactly why this test has to plant one: the arm it drives is
    unreachable from every fixture the suite otherwise builds, so it survived its
    own deletion until now.
    """
    drafted = service.draft(_request())
    document = drafted.migration_file.read_text(encoding="utf-8")
    encoded = base64.b64encode(ID_SECRET.encode()).decode()
    document = re.sub(r"^id: .*$", f"id: !!binary {encoded}", document, count=1, flags=re.MULTILINE)
    drafted.migration_file.write_text(document, encoding="utf-8")

    parsed = yaml.safe_load(document)["id"]
    assert isinstance(parsed, bytes), (
        f"the fixture did not produce bytes but {type(parsed).__name__}; the non-str arm this "
        f"test exists for would not be reached"
    )
    assert ID_SECRET in repr(parsed), "the plant does not survive repr, so nothing could leak it"

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "filename ULID must equal" in published, "a different refusal fired"
    assert ID_SECRET not in published, f"the decoded bytes were echoed whole: {published}"


#: A FIFO is the shape whose ``st_size`` bounds nothing, and it is what makes the
#: irregular-file refusal fire at all. POSIX-only, so the one test that needs it
#: skips where it cannot be made -- the same guard ``test_propose_cli.py`` carries.
_CAN_MAKE_A_BLOCKING_FILE: Final = hasattr(os, "mkfifo")


@pytest.mark.skipif(not _CAN_MAKE_A_BLOCKING_FILE, reason="os.mkfifo is POSIX-only")
def test_an_irregular_body_is_refused_without_printing_the_path_the_author_chose(
    service: ProposalService,
) -> None:
    """The referrer, which no f-string in this module interpolates (round 1, R1-A).

    ``IrregularSourceFileError`` builds its own message and remedy from the
    ``referrer`` it is handed, so the value never becomes an ``ast.FormattedValue``
    here and the reflection was structurally blind to it. What was handed over was
    ``relative``, described in the source as "Theurian's own construction, never
    an authored string" -- true of the prefix and false of the leaf, because
    ``_destination_of`` *resolves* the author's ``contentFile`` and resolution
    normalizes a path without renaming its components. Containment is not
    provenance.

    A FIFO is what makes the refusal fire, so this needs local write access at
    accept time; the echo is what it publishes once it does.
    """
    drafted = service.draft(_request())
    body = drafted.body_file
    tail = body.relative_to(drafted.directory).with_name(f"{NAME_SECRET}.md")
    document = yaml.safe_load(drafted.migration_file.read_text(encoding="utf-8"))
    for operation in document["operations"]:
        if operation["op"] == "upsertRevision":
            operation["contentFile"] = f"../knowledge/{tail.as_posix()}"
    drafted.migration_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    body.unlink()
    os.mkfifo(drafted.directory / tail)

    with pytest.raises(IrregularSourceFileError) as caught:
        service.accept(drafted.proposal_id)

    published = f"{caught.value}\n{caught.value.remedy}"
    assert "not a regular file" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the authored path was echoed whole: {published}"


def test_a_migration_the_parser_refuses_withholds_the_name_and_the_quoted_token(
    service: ProposalService,
) -> None:
    """``_parse_migration``: two channels in one message, and both pre-scan.

    The filename is one. The other is PyYAML's own text, which quotes the
    offending source line through ``Mark.get_snippet``. The positive control
    below is the raw parser error, so this test knows the snippet really did
    carry the whole token before the gate saw it.

    **What it holds is that a token the detector reports is withheld, not that
    the snippet carries nothing.** ``get_snippet`` is bounded to a window around
    the mark, so a *longer* token arrives already cut -- and a 43-character
    ``sk-`` token cut past its prefix is lower-case hex, which no family matches.
    That fragment is printed, it is the detector's recorded best-effort residual
    rather than this gate's, and ``_bounded`` names it with the measurement.
    :data:`REPORT_SECRET` sits at the family's 20-character floor precisely so it
    survives the window whole and the gate is what withholds it.
    """
    drafted = service.draft(_request())
    renamed = _renamed_to(drafted.directory, NAME_SECRET)
    source = f"apiVersion: theurian.dev/v1\nauthor: {REPORT_SECRET}: x\n"
    renamed.write_text(source, encoding="utf-8")

    with pytest.raises(yaml.YAMLError) as raw:
        yaml.safe_load(source)
    assert REPORT_SECRET in str(raw.value), (
        "PyYAML's snippet does not carry the planted token, so this test would pass with the "
        "parser channel ungated"
    )

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "could not be read as a migration" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the filename was echoed whole: {published}"
    assert REPORT_SECRET not in published, f"the parser's snippet was echoed whole: {published}"


def test_two_migration_files_are_refused_without_printing_either_name(
    service: ProposalService,
) -> None:
    """``_require_migration``, whose list is built from a directory listing.

    The names come from ``iterdir``, so they are whatever the contributor's
    directory holds -- and the refusal lists them all, up to the cap. One dirty
    name among several must not take the others down with it: the clean sibling
    stays readable, which is what makes the gate per name rather than per message.
    """
    drafted = service.draft(_request())
    dirty = _renamed_to(drafted.directory, NAME_SECRET)
    clean = drafted.directory / f"{dirty.name.split('-', 1)[0]}-retry-policy.yaml"
    clean.write_text(dirty.read_text(encoding="utf-8"), encoding="utf-8")

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "two or more migration files" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the dirty name was echoed whole: {published}"
    assert clean.name in published, "the clean sibling was redacted with the dirty one"


def test_a_document_the_schema_rejects_prints_neither_the_value_nor_the_name(
    service: ProposalService, paths: ProjectPaths
) -> None:
    """``_refuse_a_document_the_schema_rejects``, reached under ``warn``.

    ``jsonschema`` quotes the instance it refused, in full and bounded by
    nothing. Under the shipped ``block`` this site is unreachable with a plainly
    spelled credential -- the migration's own bytes are scanned first and the
    acceptance is already refused -- so ``warn`` is what exposes it, and ``warn``
    is a posture a project chooses for false positives rather than one that opts
    out of hygiene in a refusal.
    """
    paths.config.write_text('security:\n  secretScan: "warn"\n', encoding="utf-8")
    drafted = service.draft(_request())
    document = yaml.safe_load(drafted.migration_file.read_text(encoding="utf-8"))
    document["operations"][0]["kind"] = NAME_SECRET
    drafted.migration_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    with pytest.raises(ProposalError) as caught:
        service.accept(drafted.proposal_id)

    published = _published(caught.value)
    assert "is not a valid migration" in published, "a different refusal fired"
    assert NAME_SECRET not in published, f"the schema error quoted the value: {published}"
