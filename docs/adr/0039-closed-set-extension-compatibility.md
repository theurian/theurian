# ADR-0039: How the migration format's closed sets change

- Status: accepted
- Date: 2026-09-30
- Deciders: Theurian maintainers
- Requirements: FR-K2, FR-K3, FR-K4, FR-K5, FR-K10, CP-6
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 3 — the
  compatibility policy for extending a closed enum
  ([#274](https://github.com/theurian/theurian/issues/274))
- Situates against [ADR-0005](0005-yaml-knowledge-migrations.md) (the closed
  operation set, and its one rule: adding an operation bumps `apiVersion`) and
  [ADR-0038](0038-specification-folds-into-a-knowledge-kind.md) (the fold that
  adds a `kind` member and retires two operations, sequenced after this policy)

**This ADR records a decision and ships no code.** No enum member, operation,
schema or refusal message moves here. It is Phase C slice C2, as ADR-0038 names
it. The retirement it unblocks is
[#841](https://github.com/theurian/theurian/issues/841), and the diagnosable
refusal it calls for is [#849](https://github.com/theurian/theurian/issues/849).
  *Amended in Amendment 8 (#849):* the refusal it calls for has landed; the
  sentences below that call #849 pending, or quote the `oneOf` refusal as
  current, describe the state before it.

**Every repository fact below was measured on 2026-09-30 against `origin/main`
at `f0e4d754`.** Source paths are relative to
`packages/theurian-core/src/theurian/`; paths beginning `packages/`, `schemas/`,
`plugins/` or `examples/` are from the repository root. A behaviour marked
*measured* was observed by calling the function named, never through the CLI; one
marked *read from source, not run* was not driven at all.

## Context

### The closed sets the v1 format publishes

`git grep -n -E '"(enum|const)":' -- schemas/migrations/migration.schema.json`
prints 21 lines: the `apiVersion` const, six enums, and the fourteen `op` consts
of `$defs/operation.oneOf`'s fourteen branches.

| Set | Published as | Python mirror | Members | Class (decision 1) |
| :-- | :-- | :-- | --: | :-- |
| `kind` | `$defs/kind` | `domain/enums.py` `KnowledgeKind` | 11 | vocabulary |
| `relationType` | `$defs/relationType` | `domain/enums.py` `RelationType` | 14 | vocabulary |
| the operation set | `$defs/operation.oneOf`, one `op` const per branch | `domain/migration.py` `OperationKind` | 14 | grammar |
| `status` | `$defs/status` | `domain/enums.py` `KnowledgeStatus` | 6 | wire-enumerated |
| `sensitivity` | `$defs/sensitivity` | `domain/enums.py` `Sensitivity` | 4 | wire-enumerated |
| `trustLevel` | `$defs/trustLevel` | `domain/enums.py` `TrustLevel` | 4 | wire-enumerated |
| a specification's status | `$defs/opRegisterSpecification/properties/status` | `domain/enums.py` `SpecificationStatus` | 4 | retiring |
| the format version | `properties/apiVersion`, `const` `theurian.dev/v1` | `domain/migration.py` `MIGRATION_API_VERSION` | 1 | the version constant |

`domain/migration.py` also holds `MIGRATION_ENGINE_VERSION = 1`, which is
hashed into the state hash (`domain/state.py:132`) and reported as
`engineVersion` by `theurian project status` (`cli/commands.py:2115`).
  *Amended in Amendment 10 (#272):* ADR-0041's implementation moved it to 2.

Until the amendment this ADR adds to it, ADR-0005 stated one rule about these
sets: adding an operation "is a protocol change and requires a version bump of
`apiVersion`". It said nothing of adding a `kind` or `relationType` member, of
removing, renaming or reordering anything, or of changing what a member means.
The published schema pins
`apiVersion` with a `const`, and both compiled checks compare it for equality
with `MIGRATION_API_VERSION` (ADR-0038, *Negative*), so no Core reads two
versions today.

### What an unknown value meets today

The population is keyed on the three classes the additive policy governs —
`KnowledgeKind`, `RelationType` and `OperationKind` — at every place a value
becomes one of them: a construction from a value, a call of the MCP layer's
closed-set parser with one of them, and a CLI option typed by one of them. JSON
Schema validation, which refuses before any of them is built, is listed too.
Completeness is not achievable statically: Python has unboundedly many ways to
turn a string into a member — a dict of member accesses, a `match`, iteration or
`next` over the members, an attribute chain through a member such as
`member._value2member_map_`, annotation-driven conversion by the MCP SDK's
pydantic models — so the population is keyed, and forms outside the key are not
claimed. The MCP-annotation form is also #856's.

```console
$ git grep -n -E 'KnowledgeKind\(|RelationType\(|OperationKind\(' -- packages/theurian-core/src
packages/theurian-core/src/theurian/application/okf_import.py:287:        return KnowledgeKind(concept.kind)
packages/theurian-core/src/theurian/application/proposal_service.py:3768:            kind = OperationKind(raw)
packages/theurian-core/src/theurian/domain/enums.py:57:class KnowledgeKind(StrEnum):
packages/theurian-core/src/theurian/domain/enums.py:73:class RelationType(StrEnum):
packages/theurian-core/src/theurian/domain/migration.py:51:class OperationKind(StrEnum):
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1670:                kind_=KnowledgeKind(payload["kind"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1690:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1697:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1899:            kind=KnowledgeKind(metadata["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1681:        kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1707:            kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1784:        relation_type=RelationType(row["relation_type"]),
$ git grep -n -E '_closed_value\((KnowledgeKind|RelationType|OperationKind),' -- packages/theurian-core/src
packages/theurian-core/src/theurian/mcp/tools.py:3382:                kind=_closed_value(KnowledgeKind, kind, "kind"),
packages/theurian-core/src/theurian/mcp/tools.py:3542:                    kind=_closed_value(KnowledgeKind, kind, "kind"),
$ git grep -n -E '^[[:space:]]+(KnowledgeKind|RelationType|OperationKind)( \| None)?,' -- packages/theurian-core/src/theurian/cli
packages/theurian-core/src/theurian/cli/propose_commands.py:149:        KnowledgeKind | None, typer.Option("--kind", help="What sort of knowledge (required).")
```

Of the first command's twelve lines, three are class statements and four are the
loader's constructions, which run after schema validation, so no unknown value
reaches them. That leaves five construction sites — `okf_import.py:287`,
`proposal_service.py:3768`, and the store's `:1681`, `:1707` and `:1784` — and
the table accounts for each.

The construction sites of the wire-enumerated and retiring sets are outside this
population: decision 8 sends a change to a wire-enumerated set to its own ADR,
which takes that population on, and the retiring set goes with #841. They are
reachable today. `SqliteCanonicalStore.count_surfaceable_by_status` constructs
`Sensitivity` from a stored row (`infrastructure/sqlite/store.py:845`), and
`knowledge.status` reaches it (`mcp/tools.py:2471`) on the same MCP path that
opens the pointer's database without loading migrations (`mcp/tools.py:1769`;
*The derived store*, below), so the ADR that changes one of those sets inherits
that path for its own decoders.

The entry points an unknown value can reach refuse it as follows:

| Entry point | Where and as what | Names the unknown value? | Established by |
| :-- | :-- | :-- | :-- |
| Migration loader: `load_migrations` → `_load_one` (`infrastructure/filesystem/migration_loader.py:1607-1611`), for every command that loads migrations | JSON Schema validation, `MigrationError`: `<file> is invalid at operations/<N>: does not satisfy 'oneOf' (expected [...]); the value there is {...}`. The location is the operation index and the keyword is the discriminated `oneOf`, which fails whole, so neither the field nor the enum that failed is named | Only inside the echoed operation, which nothing marks as the offending value and which is bounded at `MAX_ECHOED_VALUE` (1,000 characters, `:213`). A legal operation can truncate it away | Measured: a copy of `examples/sample-project` with one value replaced. An unknown `kind` in `createItem` or in `upsertRevision.metadata`, `relationType`, `status`, `sensitivity`, `trustLevel` or `op`, and a `registerSpecification` renamed away, were each refused so, with the value inside the echo; the unmodified copy loads. An `addRelation` carrying a legal 990-character `note` (its `maxLength` is 1,000, and `note` sorts before `relationType` in the echo) and `relationType: traces_to` was refused with `traces_to` nowhere in the 1,315-character message; the same operation with `constrained_by` loads |
| The same loader, `apiVersion` | JSON Schema `const`, `MigrationError`: `is invalid at apiVersion: does not satisfy 'const' (expected 'theurian.dev/v1'); the value there is 'theurian.dev/v2'`, before the compiled comparison at `:1613` is reached. With `theurian.dev/v2` and an unknown `kind` in one document, this is the refusal reported | Yes | Measured, same copy |
| `validate_migration_document` (`:1103`), the validator the proposal service is given | The loader's seam (`_schema_rejection`), `MigrationError`: `invalid migration at operations/<N>: does not satisfy 'oneOf' ...` | As the loader | Measured: an unknown `relationType` and an unknown `op` refused, a valid document accepted |
| Proposal service `draft_from_document` (`application/proposal_service.py`), behind `knowledge.generateMigrationDraft` and OKF import's relations draft | The v1 gate skips an unknown `op` (`OperationKind(raw)` at `:3767-3770` `continue`s) and leaves it to the injected validator: `MigrationError` at draft, with nothing written (the method's `Raises`, `:1002-1004`). At `propose accept`, `_refuse_a_document_the_schema_rejects` wraps the validator's refusal as `ProposalError` (`:1850-1861`) | As the loader | Read from source, not run; the validator is the row above |
| MCP `knowledge.proposeChange` and `review.generateKnowledgeCandidate`, their `kind`, through `_closed_value` (`mcp/tools.py:1251`; called at `:3382` and `:3542`) | Handler, `ToolError`: `` `kind` must be one of: architecture, decision, domain, operations, security, testing, api, incident, convention, rejected-approach, known-exception. `` | No: it names the field and the valid set | Measured: `_closed_value` called with an unknown `kind`; `domain` accepted |
| `theurian propose --kind` (`cli/propose_commands.py:148-150`, typed `KnowledgeKind`) | Option parsing, Typer `BadParameter`: `'requirement' is not one of 'architecture', ..., 'known-exception'.` | Yes, with the valid set | Measured: the option's own type converted the value on the built command; the command was not invoked |
| OKF import, a concept's `type` (`application/okf_import.py:285-289`, `:544-550`) | Per concept, `ImportRefusal(kind="concept", key=<file>, literal="unrecognized type: 'specification'")`; other concepts still import | Yes | Measured: `_map_concept` on one concept file; `type: domain` maps |
| OKF import, a relation entry's `type` (`:586-590`, `_draft_relations` `:829-853`) | Carried verbatim into an `addRelation` in the one relations draft. An unknown type fails that draft's validation, and the whole draft is refused as one `ImportRefusal(kind="relations", key="addRelation")` carrying the validator's message, so every relation in the bundle is dropped, not only the unknown one | As the loader | Read from source, not run |
| Derived store row decoders: `_item_from_row` (`infrastructure/sqlite/store.py:1681`), `_revision_from_row` (`:1707`) and `_relation_from_row` (`:1784`). `knowledge.get`'s first store read is `get_item_metadata` → `_item_from_row` (`mcp/tools.py:2343`), before its `may_surface`/`may_disclose` gate (`:2351-2352`); `list_relations` decodes every edge inside `_read_all` (`store.py:968-973`) before `_relation_is_visible` filters them (`mcp/tools.py:2415`); `_revision_from_row` runs after the gate, through `current_revision` → `get_revision` (`mcp/tools.py:2397`; `store.py:582`, `:538`) | The decoder raises `ValueError` (`'requirement' is not a valid KnowledgeKind`, `'traces_to' is not a valid RelationType`), and every store read runs its decoder inside `_reading()` (`_read_one`, `:418-420`), which re-raises it as `StateDatabaseUnreadableError`: `This project's state database cannot be read (ValueError): it is damaged, or holds a value this build cannot interpret.`, followed by a remedy to delete `.theurian/state/` and run `theurian migrate apply` | No: the message names only the exception type; the value is on `__cause__` | Measured: each decoder called on a mapping inside `_reading()`, as `_read_one` calls it; the valid values decode |

  *Amended in Amendment 3 (#1084):* the `theurian propose --kind` row's message
  and method are retracted. The row is re-measured at
  `d97c48c3`, a commit on the branch of #1084, so it cites that commit's lines:
  the `kind` option is `cli/propose_commands.py:151-153`, and its refusal reads
  `Value error, 'requirement' is not one of 'architecture', 'decision', 'domain', 'operations', 'security', 'testing', 'api', 'incident', 'convention', 'rejected-approach', 'known-exception'.`
  The re-measurement invokes `propose_app` through `typer.testing.CliRunner`
  with `standalone_mode=False` and `_draft`, the command body's drafting call,
  replaced by a recorder. Unlike the preamble's *measured*, it drives
  `propose_app`'s argument parser rather than calling one function. The
  refusal is a `typer.BadParameter` whose `param.opts` is `["--kind"]`, and the
  recorder stays empty, while the same invocation with `--kind domain` reaches
  it once.
  `test_propose_kind_is_refused_at_option_parsing_naming_the_value_and_the_valid_set`
  asserts that exception, its `param.opts`, that message and both recorder
  counts.
  *Amended in Amendment 4 (#1034):* the *Derived store row decoders* row's
  `knowledge.get` gate is no longer two calls in `knowledge_get`: the row
  `get_item_metadata` returns is judged by `_readable_row`. Amendment 4 gives
  the row's `mcp/tools.py` lines as they now stand.
  *Amended in Amendment 5 (#1034):* a further entry point, MCP
  `knowledge.trace`'s `edgeType` through `_closed_value`, is not a row of the
  table. Amendment 5 gives it.
### The derived store

The state hash's inputs are the migration ids and checksums, the body checksums,
`SCHEMA_VERSION` and `MIGRATION_ENGINE_VERSION` (`domain/state.py:47-54`); no Core
version and no enum membership. The CLI names a state database from a loaded
migration set (`application/project_service.py:2582`,
`resolve_state_hash(loaded: LoadedMigrations, ...)`), so a CLI command reaches a
store only after every migration has loaded, which an older Core refuses when a
document names a member it lacks. The MCP tools do not load migrations: they
open the database the project's active-state pointer names
(`mcp/tools.py:1769`, `read_active_state`; `:1817`, `state_database_named`). An
older daemon serving a project whose pointer a newer Core wrote can therefore
reach the row decoders above without meeting the loader's refusal first, and
the store then reports an unreadable database whose remedy, a rebuild through
`theurian migrate apply`, runs into that same loader's refusal. The path is read
from source, not run; what the tool returns then is item 3 of *Compliance*'s
obligations.

Nothing at open checks which engine built the database. `create_database`
writes `schema_metadata.engine_version` (`infrastructure/sqlite/connection.py:1075`),
and the only read of `schema_metadata` at open selects `schema_version` alone
(`:1084`); no statement under `packages/theurian-core/src` selects the
`engine_version` column. So ADR-0007's invalidation holds on the build path, where the
state hash names the database, and not on the serve path, which opens whatever
the pointer names. The serve-path check is #853's.
  *Amended in Amendment 9 (#853):* the open now reads `engine_version` and
  refuses a database another engine built. Amendment 9 gives the check and the
  one reader that skips it.

### What `theurian compat check` compares (read from source, not run)

`resolve_compatibility(declaration, core_version, core_protocol_version)`
(`domain/compatibility.py:439`) decides one of `compatible`, `core-missing`,
`core-too-old`, `core-too-new` and `protocol-mismatch` (`:395-399`). The
command's options are `--plugin-version`, `--core-minimum`,
`--core-maximum-exclusive`, `--protocol-version` and `--json`
(`cli/main.py:149-166`), and the protocol it compares against is
`CURRENT_PROTOCOL_VERSION = "theurian/v1"` (`domain/compatibility.py:125`). It
reads no project, no migration and no enum.

### What the wire carries

**The closure is a construct-agnostic scan, not a list of keywords.** The
schema-side residuals are today's reach, and #856 and #858 are filed to widen it; the
code-side completeness is an inherent static limit. Review found a keyword key
narrower than the claim it held three times — `enum` alone, then
`const` and `oneOf`/`anyOf`, then `properties` with `additionalProperties:
false` — so detection no longer depends on knowing which construct can close a
value.

*Detection.* Every schema under `schemas/` is scanned, the migration schema as
its own population. A governed member occurs where a schema spells it exactly,
in one of three positions. An object key equal to a member is an occurrence
unless it is a JSON Schema 2020-12 keyword and its object does not sit directly
under a name-bearing keyword, inside an instance literal too (see *What the
scan cannot report*); keys directly under `properties`, `$defs`,
`definitions`, `dependentSchemas` and `dependentRequired` are names, so they
are always candidates, and the `deprecated` annotation is the live keyword
case. A string value equal to a
member is an occurrence wherever it sits — `enum`, `const`, `default`,
`examples`, `required`, a `propertyNames` subschema — except under
`description`, `title`, `$comment`, `$schema`, `$id`, `$ref`, `$anchor` or an
`x-` key, whose values are prose or identifiers. And a `pattern` value or a
`patternProperties` key is an occurrence of each member it spells as a whole
word of the regex source, with `-` and `_` counted as word characters, so
`rejected-approach` and `depends_on` match whole and `domain` does not match
inside `domain-behavior`. The rule is exact spelling, not word fragments, so
that the tripwire fires on a governed spelling and not on a new file's
`$schema` URL.

*Tripwire.* That population is held exact. A new occurrence of any member, in
any of those positions, is a change a person classifies before it is accepted.

*Classification.* The keyword key survives only as the classifier. A closing
construct is an `enum`, a `const`, or a `oneOf` or `anyOf` whose every branch
is one of those, and it enumerates a governed set when every value it admits
other than null is a member of that set. An object closes its property names
through `additionalProperties: false` or through `propertyNames`. Each
occurrence falls in exactly one class:

| Class | The occurrence is | Outside the migration schema | Where |
| :-- | :-- | --: | :-- |
| enumerated | a value of a closing construct contained in one governed set | 17 | `retrieval-result.schema.json`'s `status` (3), `trustLevel` (4) and `sensitivity` (4); `project-config.schema.json`'s `retrieval.includeStatuses` (6) |
| key-closure | a property name of an object that closes its property names to names contained in one governed set | 3 | `knowledge-status-response.schema.json`'s `itemsByStatus`: `approved`, `draft`, `proposed` |
| overlap | a value of a closing construct contained in no governed set | 3 | `review-generate-knowledge-candidate-input`'s `category`: `rejected-approach` and `known-exception` (`domain/enums.py:69-70` against `:133-134`); `review-findings-response`'s `reviewer`: `security` (`domain/enums.py:64` against `domain/review_finding.py:65`) |
| pattern | a member spelled in a `pattern` value or a `patternProperties` key | 1 | `project-config.schema.json`'s `traceabilityPolicy` key pattern `^(domain-behavior\|architecture\|bug-fix\|refactoring\|formatting)$`, with `additionalProperties: false`: it closes the policy's keys to a change-category vocabulary that shares `architecture` with `KnowledgeKind`, and its `domain-behavior` is not `domain` |
| property-name | a property-name occurrence: a property name, or a `required` entry, in an object that does not close its names to a governed set | 1 | `project-config.schema.json`'s `security` section |
| non-closing | a `default` or `examples` value | 1 | `includeStatuses`' `default`, `["approved"]` |
| unclassified | none of the above | 0 | — |

The classifier has two more classes, `definition-name` for a key under `$defs`
or `definitions` and `custom-key` for any other non-keyword key, and neither
occurs today. The migration schema's own population is 61 occurrences: 57
enumerated, 2 non-closing defaults (`unverified`, `internal`) and 2 property
names (`operations` as a property and as a `required` entry).
  *Amended in Amendment 6 (#1034):* with `TraceNodeType` governed,
  `definition-name` occurs once and `property-name` four times. Amendment 6
  gives the run and the table.

Outside the migration schema, only `enumerated` and `key-closure` close a
published value or key set to a governed set, no `overlap` contains a whole
governed set, and none of them holds a member of `kind`, `relationType` or the
operation set. Decisions 8 and 9 rest on that.

*What the scan cannot report.* Its reach is exactly its three positions over
the files under `schemas/`. What lies outside that reach passes without turning
anything red, so nothing prompts a person to look. On the schema side it is
today's reach, not a limit; the first four have an issue filed to widen the
scan to them:

- schemas served from outside `schemas/`: the `tools/list` input and output
  schemas the MCP SDK derives from handler annotations, which spell no governed
  member today (#856);
- a member inside an instance-literal object — under `const`, `enum`,
  `default` or `examples` — spelled as a key that is a keyword, or held under
  a prose or identifier key or an `x-` key, where the scan still applies its
  keyword exclusion and its prose-or-identifier exclusion (#858);
- `$dynamicRef`, and a `$ref` spelled other than as `"$ref": "`, with
  whitespace before the colon or an escaped key (#858). A reference spells a
  pointer, not a member: a schema that `$ref`s
  `migration.schema.json#/$defs/kind` would close a value to `KnowledgeKind`
  with no member spelled in its own file. No schema does that today —
  `git grep -n -E '"\$ref": *"[^#"]' -- schemas` prints 10 cross-file `$ref`s,
  to `tool-context`, `retrieval-result` and `retrieval-metadata` — and the
  claims pin holds the population of that canonical spelling only, not every
  reference;
  *Amended in Amendment 5:* it prints 11, the eleventh from
  `knowledge-trace-input.schema.json` to `tool-context`.
- a custom `format` value a client registers, which closes membership for that
  client though JSON Schema 2020-12 treats it as an annotation (#858);
- a `pattern` that closes a value without spelling a member, a character class
  for instance;
- a member embedded in a longer value that is not a pattern, such as a
  `default` or `examples` entry spelled `"status:draft"`: exact spelling does
  not see it, and widening the rule to substrings would bring back the noise it
  exists to avoid.

The last two are stated residuals with no widening filed. A construct that
carries a whole governed set plus other members is not among these: the scan
reports each member it spells, as `overlap`, and a person decides whether it
publishes the set.

```python
# Run from the repository root with `uv run --frozen python`.
import json
import re
from collections import Counter
from pathlib import Path

from theurian.domain import enums, migration

GOVERNED = (
    enums.KnowledgeKind,
    enums.RelationType,
    migration.OperationKind,
    enums.KnowledgeStatus,
    enums.Sensitivity,
    enums.TrustLevel,
    enums.SpecificationStatus,
)
SETS = [{member.value for member in cls} for cls in GOVERNED]
MEMBERS = set().union(*SETS)
KEYWORDS = set(
    """$schema $id $ref $anchor $dynamicRef $dynamicAnchor $vocabulary $comment $defs
    definitions allOf anyOf oneOf not if then else dependentSchemas prefixItems items
    contains properties patternProperties additionalProperties propertyNames
    unevaluatedItems unevaluatedProperties type enum const multipleOf maximum
    exclusiveMaximum minimum exclusiveMinimum maxLength minLength pattern maxItems
    minItems uniqueItems maxContains minContains maxProperties minProperties required
    dependentRequired format contentEncoding contentMediaType contentSchema title
    description default deprecated readOnly writeOnly examples""".split()
)
NAME_BEARING = {"properties", "$defs", "definitions", "dependentSchemas", "dependentRequired"}
IDENTIFIERS = {"description", "title", "$comment", "$schema", "$id", "$ref", "$anchor"}


def in_regex(source):
    """Members spelled as a whole word of a regex source; `-` and `_` are word characters."""
    return [m for m in MEMBERS if re.search(rf"(?<![\w-]){re.escape(m)}(?![\w-])", source)]


def contained(values):
    return bool(values) and any(values <= members for members in SETS)


def closed(node):
    """The values a closing construct admits, as text, or None if it closes nothing."""
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("enum"), list):
        raw = node["enum"]
    elif "const" in node:
        raw = [node["const"]]
    else:
        branches = node.get("oneOf") or node.get("anyOf")
        if not isinstance(branches, list) or not branches:
            return None
        parts = [closed(branch) for branch in branches]
        return None if None in parts else set().union(*parts)
    return {
        value if isinstance(value, str) else json.dumps(value) for value in raw if value is not None
    }


def keys_closed(owner):
    return (
        owner.get("additionalProperties") is False or closed(owner.get("propertyNames")) is not None
    )


def key_occurrence(key, trail):
    """(class, members) for an object key, or None if it spells no member."""
    holder, under = trail[-1] if trail else (None, None)
    if under == "patternProperties":
        found = in_regex(key)
        return ("pattern", found) if found else None
    if key not in MEMBERS or (under not in NAME_BEARING and key in KEYWORDS):
        return None
    if under == "properties":
        names = set(holder["properties"])
        closes = keys_closed(holder) and contained(names)
        return ("key-closure" if closes else "property-name", [key])
    if under in ("$defs", "definitions"):
        return ("definition-name", [key])
    return ("property-name" if under in NAME_BEARING else "custom-key", [key])


def value_occurrence(text, trail):
    """(class, members) for a string value, or None if it spells no member."""
    named = [(i, holder, key) for i, (holder, key) in enumerate(trail) if isinstance(key, str)]
    i, holder, key = named[-1]
    if key in IDENTIFIERS or key.startswith("x-"):
        return None
    if key == "pattern":
        found = in_regex(text)
        return ("pattern", found) if found else None
    if text not in MEMBERS:
        return None
    if key in ("enum", "const"):
        construct = holder
        if i >= 2 and trail[i - 2][1] in ("oneOf", "anyOf") and closed(trail[i - 2][0]) is not None:
            construct = trail[i - 2][0]
        names = any(outer == "propertyNames" for _, _, outer in named[:-1])
        if contained(closed(construct)):
            return ("key-closure" if names else "enumerated", [text])
        return ("overlap", [text])
    kinds = {"default": "non-closing", "examples": "non-closing", "required": "property-name"}
    return (kinds.get(key, "unclassified"), [text])


def visit(node, trail):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key_occurrence(key, trail)
            yield from visit(value, [*trail, (node, key)])
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from visit(value, [*trail, (node, index)])
    elif isinstance(node, str):
        yield value_occurrence(node, trail)


totals, where = {}, {}
for schema in sorted(Path("schemas").rglob("*.json")):
    population = "migration" if schema.name == "migration.schema.json" else "published"
    for found in visit(json.loads(schema.read_text()), []):
        if found is None:
            continue
        kind, members = found
        for member in members:
            totals.setdefault(population, Counter())[kind] += 1
            if population == "published":
                where.setdefault((kind, schema.name), Counter())[member] += 1
for (kind, name), members in sorted(where.items()):
    print(kind, name, sum(members.values()), dict(sorted(members.items())))
for population, counts in sorted(totals.items()):
    print(population, sum(counts.values()), dict(sorted(counts.items())))
```

It prints:

```text
enumerated project-config.schema.json 6 {'approved': 1, 'deprecated': 1, 'draft': 1, 'proposed': 1, 'rejected': 1, 'superseded': 1}
enumerated retrieval-result.schema.json 11 {'approved': 1, 'authoritative': 1, 'confidential': 1, 'draft': 1, 'inferred': 1, 'internal': 1, 'proposed': 1, 'public': 1, 'restricted': 1, 'reviewed': 1, 'unverified': 1}
key-closure knowledge-status-response.schema.json 3 {'approved': 1, 'draft': 1, 'proposed': 1}
non-closing project-config.schema.json 1 {'approved': 1}
overlap review-findings-response.schema.json 1 {'security': 1}
overlap review-generate-knowledge-candidate-input.schema.json 2 {'known-exception': 1, 'rejected-approach': 1}
pattern project-config.schema.json 1 {'architecture': 1}
property-name project-config.schema.json 1 {'security': 1}
migration 61 {'enumerated': 57, 'non-closing': 2, 'property-name': 2}
published 26 {'enumerated': 17, 'key-closure': 3, 'non-closing': 1, 'overlap': 3, 'pattern': 1, 'property-name': 1}
```
  *Amended in Amendment 6 (#1034):* the script's `GOVERNED` lists seven
  classes; with `enums.TraceNodeType` added, it prints Amendment 6's run.

The MCP input schemas `knowledge-propose-change-input` and
`review-generate-knowledge-candidate-input` type `kind` as a string (and the
first types `trustLevel` and `sensitivity` as string or null), and
`knowledge-generate-migration-draft-input` constrains no `op`. The schemas do
hold an enum on a property named `kind` — `review-search-response`'s
`records.items.kind`, `pull-request`, `review-submission` and `review-thread`,
the kind of a review record and not `KnowledgeKind` — and none of its values
spells a member, so the scan reports nothing there.

Values still travel, un-enumerated, in two response fields, neither under a
response schema: `knowledge.get` publishes each visible relation's
`relationType` (`mcp/tools.py:2434`), and `knowledge.generateMigrationDraft`
publishes the drafted document's operation names as `operations`
(`_drafted_migration_payload`, `mcp/tools.py:1365`). A client meets a member it
does not know there as an unrecognised string. The key was
`git grep -n -E '"operations"|"relationType"|\.value for ' -- packages/theurian-core/src/theurian/mcp`,
whose other hits sit on refusal paths, `_closed_value`'s among them, which lists
`kind`'s members in its message (`mcp/tools.py:1263`). No MCP response publishes a
`KnowledgeKind`: under `mcp/`, it appears only as the two `_closed_value`
inputs above, and the one `.kind` published is the review record's
(`mcp/review_search.py:523`).
  *Amended in Amendment 5 (#1034):* `knowledge.trace` publishes a
  `relationType` in two more fields, under a response schema that does not
  enumerate it. Amendment 5 gives them.

**`status`, `sensitivity` and `trustLevel` are enumerated on the wire.**
`knowledge-search-response`
types each result by `$ref` to `schemas/knowledge/retrieval-result.schema.json`,
which enumerates `status` as the three surfaceable members (`approved`, `draft`,
`proposed`), `trustLevel` (4) and `sensitivity` (4); `mcp/results.py:95-97`
publishes all three on every result. `status` is closed a second time, in a
second tool: `knowledge-status-response.schema.json`'s `itemsByStatus` closes
its property names to the same three through `properties` and
`additionalProperties: false`, which is `knowledge.status`'s published T-17
contract (the schema's own `itemCount` and `itemsByStatus` descriptions), and
its counts come from `count_surfaceable_by_status`, which reads
`SURFACEABLE_STATUSES` directly (`infrastructure/sqlite/store.py:752`, `:834`).
Measured: that object schema refuses `{"superseded": 1}` and accepts
`{"approved": 1}`.

`plugins/` uses a member in two places and parses none: three operation names in
the prose of `plugins/claude-code/commands/index.md:47-49`, and
`--kind architecture` in the example invocation at `commands/propose.md:51`. The
key is all 39 `kind`, `relationType` and `op` values, as whole words:

```sh
python3 -c 'import json; d = json.load(open("schemas/migrations/migration.schema.json"))["$defs"]; print("\n".join(d["kind"]["enum"] + d["relationType"]["enum"] + [d[r["$ref"].split("/")[-1]]["properties"]["op"]["const"] for r in d["operation"]["oneOf"]]))' \
  | git grep -n -w -F -f - -- plugins
```

It prints 37 lines, all in Markdown. The 33 besides those four use the word for
something else: `decision`, `operations`, `incident`, `rejects` and
`architecture` as English, `security` in paths and configuration keys
(`security/project_config.py`, `security.secretScan`), `architecture` inside an
example item id, and `api` inside an example URL.

### Applied migrations are frozen, and a fresh clone has applied nothing

ADR-0005 rule 2 and FR-K5: `verify_no_applied_migration_changed`
(`application/migration_engine.py:168`) refuses an applied migration whose
checksum moved, and `verify_no_applied_migration_removed` (`:194`,
[#116](https://github.com/theurian/theurian/issues/116)) one whose file is gone.
Both compare against `migration_history`, a table of the derived store
(`infrastructure/sqlite/schema.py:407`). FR-K4 rebuilds the canonical state from
an empty store, so on a fresh clone nothing is recorded as applied and every
committed document is replayed. A Core cannot tell a document written before a
change from one written after it.

## Decision

1. **The policy governs the eight entries of the table above, each in exactly
   one class**, because what a change puts at risk differs by class.
   *Vocabulary* — `kind`, `relationType` — is a value inside an operation shape
   that already exists. *Grammar* — the operation set — is the set of shapes the
   loader dispatches on. *Wire-enumerated* — `status`, `sensitivity`,
   `trustLevel` — is published as an `enum` on the `knowledge.search` wire
   (*Context*). Two of them are also *gate-feeding*: `status` feeds
   `may_surface` and `sensitivity` feeds `may_disclose` (`domain/enums.py:222`,
   `:269`). `trustLevel` feeds neither gate; it is a governance label all the
   same, which OKF import never copies from a bundle
   (`application/okf_import.py`'s module docstring, under ADR-0037 decision 1)
   and which import and candidate generation fix at `inferred`
   (`application/okf_import.py:180`, `domain/review.py:335`). *Retiring* —
   `SpecificationStatus` — leaves Core's writers with its entity under #841. The
   version constant, `apiVersion`, is what the other classes move or do not
   move.
   *Amended in Amendment 1 (ADR-0040):* nine entries — the eight in the table
   and `TraceNodeType`, a vocabulary set the migration format does not publish.
2. **Adding a vocabulary member is additive.** No `apiVersion` bump and no
   `protocolVersion` bump; it is a Core MINOR, recorded under the CHANGELOG's
   `Added` naming the first Core version that reads it. An older Core keeps
   refusing a document that names the member — fail-closed, unchanged — because
   its schema does not admit it. A version bump would buy no safety: the older
   Core refuses either way. What it would buy is a better message, and that
   message is owed without one: today's refusal cannot be told from a typo
   (*Context*), and a refusal naming the file, the field path and the value, and
   saying that a newer Core may define it, is the scope of #849. It and #853, the
   check at open that keeps an older Core from decoding a newer build's database
   row by row (*Context*, *The derived store*), are both due before the first
   `kind` or `relationType` member, whichever slice adds it. This takes roadmap
   §4's recommendation for the first two of its three clauses.
3. **Adding an operation keeps ADR-0005's rule: it bumps `apiVersion`.** This
   decision holds the bump's whole ledger; every other place in this record
   that mentions the bump defers to it. *What it buys:* no safety, since an
   older Core refuses an unknown operation at schema validation as it refuses
   an unknown `kind` (*Context*), but a clearer refusal. Under v1 an unknown
   operation is refused as `invalid migration at operations/0: does not satisfy
   'oneOf'` over a 524-character list of branches, while a document declaring
   the new version is refused as `invalid migration at apiVersion: does not
   satisfy 'const' (expected 'theurian.dev/v1'); the value there is
   'theurian.dev/v2'`, which names the version (measured by calling
   `validate_migration_document`). That advantage holds until #849 is merged,
   and #849 is due before the first `kind` or `relationType` member, not before
   the first operation; so decision 2's argument, that a bump buys only a
   message #849 provides, does not reach operations before #849 is merged.
   *What it costs:* one permanently read `apiVersion` per added operation, and
   building the multi-version read at the first bump. Dropping the bump would
   defer that read, and would save it only if no meaning change ever bumps
   `apiVersion` (decision 6). *Why it is kept:* by deference to ADR-0005's
   rule and roadmap Phase C's *Migration* row; weighing this ledger is left to
   a later slice (*Alternatives
   considered*). The Core that bumps reads every earlier `apiVersion` (decision
   5), and every document Core authors declares the **lowest** `apiVersion`
   whose grammar admits the document and under which it carries the meaning
   Core wrote, so a document that uses no new operation and no changed meaning
   stays readable by older Cores. Core authors documents in one place: the two
   lines under `packages/theurian-core/src` that stamp `apiVersion` are both in
   `application/proposal_service.py` (`:3813`, `:4393`), behind
   `theurian propose`, the MCP draft tools and OKF import.
4. **Removing or renaming a member or an operation takes it out of Core's own
   writers only. It never leaves the read grammar of the `apiVersion` that
   admitted it, and the removal by itself bumps neither `apiVersion` nor
   `protocolVersion`.** The reason is in the codebase, not in preference:
   applied migrations are frozen — an edited one is refused by
   `verify_no_applied_migration_changed`, a deleted one by
   `verify_no_applied_migration_removed` — and FR-K4 replays every committed
   document on a fresh clone, where nothing is recorded as applied, so a Core
   cannot tell an old document from a new one and must read both. An
   `apiVersion` bump for the removal would buy nothing: under decision 3's
   lowest-version rule no writer would declare it, and a Core that always
   declared it would lock out older Cores that read the document fine. OKF
   import is one of those writers —
   ADR-0037 decision 6 makes it an on-ramp to the existing write path, not a new
   source class — so after a removal a bundle concept naming the removed member
   is refused at import like any new draft, not admitted on the strength of the
   read grammar. After a removal the Python enum and the published schema, which
   are the read grammar, are wider than what Core writes, so every writer needs
   an explicit write set: the proposal service, whose validator is the published
   schema itself; the MCP `_closed_value` handlers; `propose --kind`; and OKF
   `_resolve_kind`. `V1_OPERATION_KINDS` is already that pattern for the
   operation set — enumerated rather than derived as
   `frozenset(OperationKind) - refused`, which would admit a new kind by omission
   (`application/proposal_service.py:327-351`). A rename is decision 2 or 3 for
   the new spelling plus this decision for the old one. A retiring set's
   read-side parse stays for the same reason: `SpecificationStatus` leaves
   Core's writers, and the loader's parse of a v1 `registerSpecification` keeps
   reading its `specId` and `status` (`infrastructure/filesystem/migration_loader.py:1714`,
   `:1718`; `domain/migration.py:272-287`), by these types or by a re-typed
   parse, which is #841's choice. This decision does not apply to the
   wire-enumerated sets (decision 8).
5. **Read support is permanent.** Every Core reads every `apiVersion` any
   released Core admitted, under that version's meaning.
6. **Changing what an existing member or operation means, under its existing
   spelling, bumps `apiVersion` for documents written under the new meaning;
   documents under the earlier version keep the earlier meaning.** That is
   ADR-0038 decision 5: no silent reinterpretation. A frozen document cannot
   acquire a new version signal. So **if a Core must change what an
   earlier-version document does** — #841's case, where the table the retired
   operations write goes away — the change bumps `MIGRATION_ENGINE_VERSION`,
   whose stated purpose is that "an engine change invalidates cached state
   instead of silently reinterpreting it" (ADR-0007), and it is permitted only
   with a recorded argument that no reader of the canonical state observes the
   difference. Otherwise the operation keeps its original effect. A reader of the
   canonical state is any site in `STATUS_GATE_CALL_SITES` or
   `DISCLOSURE_GATE_CALL_SITES`
   (`packages/theurian-core/tests/unit/test_gate_call_sites.py`) — the index
   builder, the withdrawal purge and the OKF export among them — plus
   `knowledge.status`'s counts, and #275's trace once it exists. The recorded
   argument is settled by measurement, not by reasoning. This decision states
   what the slice that invokes it must run; this pull request builds no
   harness. It needs a named corpus that exercises every operation whose effect
   changes, including planted inputs the old engine refused, and that holds a
   withheld row; a positive control showing that the comparison tells the two
   engines apart when one is perturbed; and a comparison of each migration's
   apply outcome and of the OKF export bundle, as well as of tool responses. For
   #841 that corpus has to be built: the dogfood corpus names neither retiring
   operation (`git grep -c -E 'registerSpecification|supersedeSpecification' -- .theurian/migrations/`
   prints nothing), the one committed document that does is the sample
   project's `registerSpecification`, and no tool reads the `specifications`
   table (ADR-0038, *Context*). A change whose effect reaches `status`,
   `sensitivity` or the withdrawal purge, or that moves which rows a gate reads
   — alias resolution (T-21), an item's `current_revision_id` and the
   served-content hash bound to it (`current_served_content_sha256`,
   GHSA-3f65), or relation rows — does not take this path; it takes decision
   8's ADR-first route. And the bump invalidates cached state on the build path
   only: nothing at open reads `engine_version` (*Context*, *The derived store*),
   and the serve-path check is #853's. This is where this ADR meets ADR-0038's
   rejected alternative (b), whose objection to an engine-version bump was that
   it "does not tell a reader of the document which meaning it carries". That
   objection is about documents that can still be
   written; for them this decision requires the `apiVersion` bump. It cannot
   apply to a frozen document, which carries the version it was written under
   and can carry no other, and the recorded argument is what establishes that
   there is no second meaning for a reader to be told about. This decision does
   not apply to the wire-enumerated sets (decision 8).
   *Amended in Amendment 9 (#853):* the open now reads `engine_version`, so a
   state another engine built is refused on the serve path too. Amendment 9
   gives the check.
7. **Reordering members is a reviewed diff, not a version event.** Values are
   strings, so a reorder changes no value's meaning and bumps nothing. The order
   is visible — the published schema's `enum` order is what a third party reads,
   and `packages/theurian-core/tests/unit/test_adr_0037_claims.py` holds
   `$defs/relationType` equal to `RelationType` as an ordered list because "a
   reorder is a diff its reviewer should see" — but neither it nor the order a
   refusal lists the valid values in is a contract.
8. **Wire-enumerated sets are outside the additive class.** Decision 2's "no
   `protocolVersion` bump" rests on decision 9's ground, that no schema outside
   the migration format closes a value or a key set to the set (*Context*'s
   scan). For these three it fails: `retrieval-result.schema.json` enumerates
   all three, and `knowledge-status-response.schema.json`'s `itemsByStatus`
   closes its property names to three `status` members, so a change to one can
   move a published `enum` or key set, and `protocolVersion` is a live question
   rather than a formality. Any change to `status`, `sensitivity` or
   `trustLevel` is therefore written as its own ADR, which decides its effect on
   `apiVersion`, on `protocolVersion`, on the Core version and on the
   CHANGELOG. For the two gate-feeding sets, `status` and `sensitivity`, that
   ADR is also written first, before implementation, under roadmap §6 principle
   3. `trustLevel` feeds no gate; the governance ground in decision 1 is why its
   ADR still gets the same care. A change to `status` moves, besides
   `retrieval-result.schema.json`'s `status` enum: `itemsByStatus`, whose key
   set is exactly `SURFACEABLE_STATUSES` and is `knowledge.status`'s published
   T-17 contract, a second tool's; and `project-config.schema.json`'s
   `retrieval.includeStatuses`, which lists all six members, a published
   configuration schema rather than the wire. The same ADR answers for each. A
   change that adds a `status`, `sensitivity` or `trustLevel` member also opens
   the decode-before-gate bit #853's faces carry: `_item_from_row` decodes all
   three (`infrastructure/sqlite/store.py:1682`, `:1685`, `:1686`), and at each
   of those faces that reads an item row — `knowledge.get`,
   `_relation_is_visible`, the write tools' `current_item` (`current_revision`
   at `f0e4d754`, renamed in 0.5.1) and `CanonicalVisibility._may_surface` —
   that decode runs before the caller's gate. A caller that gates in SQL first is not one of them:
   `knowledge.search`'s `_scan` passes the statuses it has already resolved to
   `list_items_by_status`, and a `rejected` row carrying an unknown `trustLevel`
   member is filtered out there and never decoded (measured by calling
   `list_items_by_status` and `get_item_metadata` on one such row; the second
   refuses it). So the ADR for that set also answers #853, and #853 is due
   before that member too. The concrete case is roadmap §9 candidate 2, whose
   change to `SURFACEABLE_STATUSES` would move the three-member `status` enum
   `retrieval-result.schema.json` publishes and `itemsByStatus`'s key set.
   *Amended in Amendment 7 (#273):* candidate 2's ADR, ADR-0042, leaves
   `SURFACEABLE_STATUSES` unchanged, so it moves neither. Amendment 7 gives the
   reasoning.
9. **No change to `kind`, `relationType` or the operation set bumps
   `protocolVersion`**, because *Context*'s scan finds no occurrence of their
   members outside the migration format that closes a value or a key set to one
   of them: the occurrences there are `KnowledgeKind` members in two overlaps
   (`category`, `reviewer`), in a pattern over another vocabulary
   (`traceabilityPolicy`) and in one property name (`security`), and no
   `relationType` or operation member occurs at all. The scan reports every new
   occurrence within its reach and a person classifies it; what lies outside
   that reach is *Context*'s "What the scan cannot report". A member a client
   does not know reaches it as an unrecognised string, in the two response
   fields that publish any of the three: a `relationType` in `knowledge.get`'s
   `relations`, and an operation
   name in `knowledge.generateMigrationDraft`'s `operations`. A later change that
   publishes one of them as a wire `enum` re-opens this decision.
   *Amended in Amendment 5 (#1034):* four fields, with `knowledge.trace`'s
   two. Amendment 5 gives them.
10. **`theurian compat check` does not surface an enum mismatch, and roadmap §4's
    third clause — "make `compat check` detect it" — is declined.** `compat
    check` is the plugin-to-Core axis and reads no project (*Context*). An enum
    mismatch is between a project's documents and a Core, and it surfaces
    wherever migrations load — every command that calls `load_migrations`,
    `theurian migrate validate` among them — in the form #849 specifies.

### The matrix

Core versions follow
[`plugin-core-compatibility.md`](../protocol/plugin-core-compatibility.md):
pre-1.0 a MINOR may break, post-1.0 a break is a MAJOR. A change that stops a
Core writer accepting input it accepted is a break for that writer's callers
and is marked `BREAKING` in the CHANGELOG.

| Change | `apiVersion` | `protocolVersion` | Core version | CHANGELOG | An older Core reading a newer document | A newer Core reading an older (frozen) document | An MCP client against a Core | An older Core importing a newer Core's OKF bundle |
| :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- |
| **C1** Add a `kind` or `relationType` member (decision 2) | Unchanged | Unchanged (decision 9) | MINOR, pre- and post-1.0 | `Added`, naming the first Core that reads it | Refuses the whole document at schema validation, today with the undiagnosable message and after #849 with a diagnosable one | Reads it; every earlier member stays | The write tools admit a new `kind` only against a Core that has it; an older Core's `_closed_value` refuses it, listing its own set. A new `relationType` reaches an older client as an unrecognised string in `knowledge.get`'s `relations` | A concept of the new `kind` is refused on its own (`unrecognized type`); a relation of the new type fails the one relations draft, dropping every relation in the bundle |
| **C2** Add an operation (decision 3) | Bumped; Core writes the lowest version whose grammar admits the document and under which it carries the meaning Core wrote | Unchanged (decision 9) | MINOR, pre- and post-1.0: no document an earlier Core read stops loading (decision 5) | `Added`, naming the new `apiVersion` and the first Core that reads it | Refuses a document declaring the new version at the schema `const`; a document using no new operation keeps the earlier version and loads | Reads it under its own version's grammar (decision 5) | `knowledge.generateMigrationDraft` carries the operation only once `V1_OPERATION_KINDS`, or its successor, admits it by a deliberate edit; an older Core's draft path refuses it at validation | Not reached: a bundle carries concepts and relation entries, not operations |
| **C3** Remove a member or an operation (decision 4) | Unchanged; the member stays in the read grammar of every version that admitted it | Unchanged (decision 9) | A break for Core's writers: MINOR pre-1.0, MAJOR post-1.0 | `Changed`, `BREAKING`, naming the writers that stop accepting it and stating that documents naming it still load | Unaffected: it still has the member | Reads it (decision 4); what it then does is decision 6's | Writers refuse it against their explicit write sets; a stored relation of a removed type is still published. The removal updates the examples that advertise a member: `plugins/claude-code/commands/propose.md:51` (`--kind architecture`), and the `kind` descriptions of `knowledge-propose-change-input` ("e.g. architecture, decision, security") and `review-generate-knowledge-candidate-input` ("e.g. convention, architecture, security") | Unaffected. The reverse direction — a newer Core importing a bundle naming it — refuses it at import |
| **C4** Rename a member or an operation (decision 4) | As C1 for a member, as C2 for an operation; the old spelling stays readable | Unchanged (decision 9) | As C3: MINOR pre-1.0, MAJOR post-1.0 | `Added` for the new spelling and `Changed`, `BREAKING`, for the old | As C1 or C2 for the new spelling | Reads the old spelling | As C1 or C2 for the new spelling, as C3 for the old | As C1 for the new spelling |
| **C5** Reorder members (decision 7) | Unchanged | Unchanged | No version event | None required; the diff is reviewed | No effect | No effect | No effect: values are strings, and the order a refusal lists them in is not a contract | No effect |
| **C6** Change what a member or operation means (decision 6) | Bumped for documents under the new meaning, and Core writes such a document at the version that carries that meaning, never at an earlier one whose grammar also admits it (decision 3); earlier versions keep the earlier meaning. Where a Core must change what an earlier document does, `MIGRATION_ENGINE_VERSION` is bumped instead, only with a recorded argument, settled by replay, that no reader observes the difference | Unchanged (decision 9) | MINOR, pre- and post-1.0: no document changes meaning for any reader | `Changed`, naming the `apiVersion`, or the engine version, under which the new meaning applies | Refuses a document declaring the new version | Earlier meaning; under the engine-version path, a different effect no reader of the canonical state observes | No effect by itself | No effect: a bundle carries values, not a migration `apiVersion` |
| **C7** Any of C1–C6 on `status`, `sensitivity` or `trustLevel` (decision 8) | Decided by the change's own ADR | Decided by that ADR: all three are enumerated on the wire | Decided by that ADR | Decided by that ADR | Decided by that ADR; until one exists, an unknown value is refused at schema validation like any other | Decided by that ADR | Decided by that ADR; today `_closed_value` refuses an unknown `trustLevel` or `sensitivity`, `retrieval-result.schema.json` enumerates all three, and `itemsByStatus` closes its keys to three `status` members | Decided by that ADR |
| **C8** `SpecificationStatus`, which leaves with the entity (#841) | Unchanged by its removal (decision 4); `$defs/opRegisterSpecification/properties/status` stays in the v1 read grammar. No member is added: nothing new is built on the entity (ADR-0038 decision 3) | Unchanged: it appears on no wire schema | As C3, in #841's release | As C3, in #841's entry | Unaffected | Reads a v1 `registerSpecification` naming it; what that operation then does is decision 6's, in #841 | Not published | Not reached: the OKF export does not read the `specifications` table (ADR-0038, *Context*) |

## Consequences

### Positive

- **Phase C's new kinds land without breaking a document.** `requirement` and
  `specification` (roadmap §4, item 1) are C1: a Core MINOR, readable by that
  Core and every later one, refused by earlier ones exactly as today.
- **No committed document becomes unreadable under this policy.** Decisions 4
  and 5 together mean FR-K4's replay holds on every Core that ships under it.
- **`apiVersion` moves only for grammar and for meaning.** For meaning it is the
  one signal a reader of the document has (decision 6). For grammar it is kept
  per decision 3.

### Negative

- **Until #849 is merged, an older Core's refusal of a new `kind` or
  `relationType` member is undiagnosable.** Decision 2 keeps fail-closed, and
  fail-closed with a message that names the operation index, reports `oneOf`,
  and can lose the value to truncation reads like a typo (*Context*). A new
  operation's refusal is decision 3's, which holds the operation bump's ledger.
  The additive class depends on #849 to be usable, which is why
  #849, with #853, is due before the first `kind` or `relationType` member,
  whichever slice adds it.
- **The read grammar only grows.** A removed operation keeps its `$defs` branch
  and its loader path for good, and a hand-written document can still name it:
  the schema cannot tell an old document from a new one, which is decision 4's
  premise. What Core no longer does is write it.
- **Every writer carries a write set the enum no longer states.** After the
  first removal, a writer that validates against the Python enum or the schema
  admits the removed member. Of the writers decision 4 names, only the proposal
  service's operation gate has an explicit set today.
- **Decision 6's engine-version path rests on a recorded replay, not a standing
  check.** Each use runs its own replay over a named corpus, with the positive
  control decision 6 requires; nothing re-runs it afterwards, and nothing at
  open reads the engine version.
  *Amended in Amendment 9 (#853):* the last clause no longer holds: the open
  now reads the engine version and refuses a mismatch. The rest of the item
  stands.
- **ADR-0037 is moved by decision 2, prospectively.** It states `RelationType`'s
  fourteen members in decision 4, the *Consequences*, the alternatives table and
  *Compliance*, and `packages/theurian-core/tests/unit/test_adr_0037_claims.py`
  asserts `len(RelationType) == 14`, so it fails on a fifteenth member. Under
  decision 2 the first `relationType` addition is additive, and the slice that
  makes it owes ADR-0037's amendment. ADR-0037's
  sentences saying candidate 3 is not decided there stay true — they say
  ADR-0037 did not decide it — as does ADR-0027's.
- **Decisions 3 and 5 are not implemented, because no second `apiVersion`
  exists.** The schema's `const` and both equality checks read one version; the
  slice that first bumps it builds the multi-version read and the lowest-version
  write.

### Neutral

- **`schemas/config/project-config.schema.json` carries its own `apiVersion`
  const with the same spelling, `theurian.dev/v1`.** It is a different document
  format; this ADR's `apiVersion` rules govern the migration format only.
- **`MIGRATION_ENGINE_VERSION` keeps its meaning.** It still describes the
  engine, not the format; decision 6 names the one case in which a format
  concern reaches it.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **Bump `apiVersion` for every new vocabulary member** | The older Core refuses the document either way: its schema does not admit the member. The bump would add a version every Core must read for good (decision 5) and buy only a clearer refusal, which #849 provides without one. |
| **A tolerant reader: an older Core admits an unknown member as opaque, or skips the operation** | Identical documents would produce different canonical states on different Cores, which FR-K4's replay and the state hash exist to rule out, and a skipped `addRelation` is a silently missing edge. Fail-closed is kept. |
| **Removal as a version event: drop the member from a new `apiVersion`'s read grammar** | A frozen document cannot move to the new version (FR-K5), and a fresh clone replays it (FR-K4), so every Core must still read the old version and the member with it. Under decision 3 no writer would declare the new version, and one that always did would lock out older Cores that read the document fine (decision 4). |
| **Make `theurian compat check` detect an enum mismatch** (roadmap §4's third clause) | It compares a plugin declaration with the running Core and reads no project. The mismatch is between a project's documents and a Core, and it already surfaces at every migration load; the form it surfaces in is #849's (decision 10). |
| **Bump `protocolVersion` for a vocabulary or grammar change** | *Context*'s scan finds no file under `schemas/` outside the migration format that closes a value or a key set to `kind`, `relationType` or the operation set, so, as far as the scan reaches, no client validating against one of those files validates against their membership (decision 9); a schema served from outside `schemas/` is beyond it (#856). The scan reports every new occurrence within its reach (*Context*'s "What the scan cannot report") for a person to classify. The wire-enumerated sets are left to their own ADRs (decision 8). |
| **Stop bumping `apiVersion` for operations too** | Declined here, not refuted: the bump is kept per decision 3, which holds its ledger, and weighing that ledger is left to a later slice. It stays the named option for that slice. |

## Compliance

**This ADR ships no behaviour.** Its enforcement is a claims pin over the
repository facts it states, plus the obligations below.

Landing with this pull request:

- **`packages/theurian-core/tests/unit/test_adr_0039_claims.py`, the claims
  pin.** It is owed both directions for each fact this record states about the
  codebase: a prose side that fails when this record drifts from what it says,
  and a fact side derived from live source that fails when the codebase moves
  and this record must move with it — an occurrence of a governed member added
  to or removed from either population of *Context*'s scan, a cross-file `$ref`
  in its canonical spelling added under `schemas/`, a parameter added to
  `resolve_compatibility`, a matrix row gained or lost. Its reach is stated in
  its module docstring.

Rests on enforcement that already holds:

- **Fail-closed at the schema.** The loader refuses an unknown value in every
  set *Context* measured it on, and `validate_migration_document` shares its
  validation seam; decision 2 keeps that.
- **The freeze.** `verify_no_applied_migration_changed` and
  `verify_no_applied_migration_removed` (FR-K5), on which decision 4 rests.
- **The operation write set.** `V1_OPERATION_KINDS` is enumerated, and
  `test_the_v1_operation_set_partitions_operation_kind` fails when an
  `OperationKind` is routed nowhere.
- **The `RelationType` mirror.** `test_adr_0037_claims.py` holds the enum at
  fourteen members and `$defs/relationType` equal to it in order.

Still owed, with the issue or slice that will satisfy it:

1. **[#849](https://github.com/theurian/theurian/issues/849)**, due before the
   first `kind` or `relationType` member, whichever slice adds it: the loader's
   and `validate_migration_document`'s
   refusal names the file, the field path and the unknown value, and says a
   newer Core may define it (decision 2). The value it names stays bounded by
   `MAX_ECHOED_VALUE` and escaped by `repr`, because an author, an agent or an
   imported bundle chose it.
2. **[#841](https://github.com/theurian/theurian/issues/841), the retirement.**
   An explicit write set at each writer decision 4 names; the two
   operations and `SpecificationStatus` kept in the v1 schema and loader; and
   either the recorded argument decision 6 requires, with the
   `MIGRATION_ENGINE_VERSION` bump, or the operations' original effect kept.
3. **[#853](https://github.com/theurian/theurian/issues/853), what an older
   Core does with a state database a newer build wrote**, due before the first
   `kind` or `relationType` member, whichever slice adds it. It is decided per
   database, at open, before any row is decoded. A per-row refusal of any
   wording carries a withheld-versus-absent bit: a withheld row naming a member
   the Core lacks is refused as an unreadable database before the gate runs,
   where an absent id is answered as absent. Its faces are keyed on the gate
   register decision 6 uses, `STATUS_GATE_CALL_SITES` and
   `DISCLOSURE_GATE_CALL_SITES`: every gate site that decodes a row before it
   judges it. Three are established. `knowledge.get`'s `get_item_metadata` and
   `list_relations` decode ahead of its gate (*Context*), and a known-type edge
   from a visible item to a withheld neighbour carrying an unknown member
   raises through `_relation_is_visible` → `get_item_exact_metadata` →
   `_item_from_row` (`mcp/tools.py:1190`), measured in PR #852's round-two
   security review and recorded on the tracker. The write tools'
   `current_item` (`current_revision` at `f0e4d754`, renamed in 0.5.1;
   `mcp/tools.py:1937`) and `CanonicalVisibility.item`
   (`application/visibility.py:372`) decode before their gates too, read from
   source. Its acceptance is a two-corpora test, a withheld row carrying an
   unknown member against an absent id with identical responses, and a
   visible-neighbour probe: a visible item whose edge points at such a withheld
   row answers as it does when the neighbour is absent. The serve-path engine
   check decision 6 names is part of it.
   *Amended in Amendment 4 (#1034):* the registered site for `knowledge.get`'s
   item and a relation's endpoints is now `_readable_row`, which decodes no
   row, so the key is the read of the function that hands a site its row. The
   `:1190` read is now in `_gated_endpoint`.
   *Amended in Amendment 9 (#853):* the serve-path engine check is in place.
   Amendment 9 says which face of the item it does not reach.

   > **Corrected at the 0.5.1 cut.** This item cited `mcp/tools.py:1191` and
   > `:1942`, the lines of those two reads at this record's merge, `e5f8f64f`.
   > At its anchor, `f0e4d754`, they are `:1190` and `:1937`, which the item
   > now gives. The write tools' closure was renamed from `current_revision` to
   > `current_item` in 0.5.1, by GHSA-v2qg-23fc-7fqp.
4. **The slice that first bumps `apiVersion`** — Phase C's edge operation, if
   [#275](https://github.com/theurian/theurian/issues/275)'s representation
   needs one: the multi-version read (decision 5) in the schema, the loader and
   the proposal service's check, and the lowest-version write (decision 3).
5. **The slice that adds the first `relationType` member**: ADR-0037's
   amendment, for the four places it states the count.
6. **Roadmap §9 candidate 2's ADR**: its effect on `protocolVersion`, since the
   `status` enum it would move and `itemsByStatus`'s key set are published
   (decision 8).

## Amendment 1 — `TraceNodeType` is a ninth governed set (2026-10-28, ADR-0040, PR #1036)

> **This is an append-only amendment.**
> [ADR-0040](0040-traceability-representation-and-edge-sources.md) decision 8
> adds `TraceNodeType` (12 members at `5ad30799`) as a vocabulary set, because
> #1034 makes it wire-visible and #1033 stores it in the derived state. So
> decision 1's "eight entries of the table above" are nine; the table is
> unchanged, since it lists the closed sets the v1 format publishes and the
> format publishes no node type. Decision 2's additive rule, decision 7 and
> decision 9's ground apply to it; decisions 3 and 5 do not, since no migration
> names a node type; and #853 is due before its first new member. Decision 9's
> ground for it is not yet measured: *Context*'s scan lists seven classes in
> `GOVERNED`, not `TraceNodeType`, and #1034 adds it. *Context*'s
> construction-site population is keyed on "the three classes the additive
> policy governs", four with `TraceNodeType`, whose sites it does not hold;
> ADR-0040 decision 9's row 9 holds its decode-before-gate face.

## Amendment 2 — `_edge_from_row` is a fourth derived-store row decoder (2026-11-09, ADR-0040, #1033)

> **This is an append-only amendment.** #1033's SQLite adapter adds
> `_edge_from_row`, the row decoder of `list_traceability_edges`, which
> constructs `RelationType(row["relation_type"])`. *Context*'s console block,
> one run at `f0e4d754`, and its *Derived store row decoders* row are each one
> short, and neither is edited. ADR-0040's claims pin holds *Context*
> append-only against `5ad30799`, by the key its module docstring states under
> *Append-only* (`packages/theurian-core/tests/unit/test_adr_0040_claims.py`).
> The three commands, re-run on 2026-11-09 at
> `eac5cd19`, a commit on the branch of #1033's edge-adapter pull request:

```console
$ git grep -n -E 'KnowledgeKind\(|RelationType\(|OperationKind\(' -- packages/theurian-core/src
packages/theurian-core/src/theurian/application/okf_import.py:288:        return KnowledgeKind(concept.kind)
packages/theurian-core/src/theurian/application/proposal_service.py:4074:            kind = OperationKind(raw)
packages/theurian-core/src/theurian/domain/enums.py:57:class KnowledgeKind(StrEnum):
packages/theurian-core/src/theurian/domain/enums.py:73:class RelationType(StrEnum):
packages/theurian-core/src/theurian/domain/migration.py:51:class OperationKind(StrEnum):
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1670:                kind_=KnowledgeKind(payload["kind"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1690:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1697:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1899:            kind=KnowledgeKind(metadata["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1769:        kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1795:            kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1872:        relation_type=RelationType(row["relation_type"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1884:        relation_type=RelationType(row["relation_type"]),
$ git grep -n -E '_closed_value\((KnowledgeKind|RelationType|OperationKind),' -- packages/theurian-core/src
packages/theurian-core/src/theurian/mcp/tools.py:3398:                kind=_closed_value(KnowledgeKind, kind, "kind"),
packages/theurian-core/src/theurian/mcp/tools.py:3558:                    kind=_closed_value(KnowledgeKind, kind, "kind"),
$ git grep -n -E '^[[:space:]]+(KnowledgeKind|RelationType|OperationKind)( \| None)?,' -- packages/theurian-core/src/theurian/cli
packages/theurian-core/src/theurian/cli/propose_commands.py:152:        KnowledgeKind | None, typer.Option("--kind", help="What sort of knowledge (required).")
```

> Of the first command's thirteen lines, three are class statements and four
> the loader's constructions, as at `f0e4d754`; the six construction sites
> left are `okf_import.py:288`, `proposal_service.py:4074` and the store's
> `:1769`, `:1795`, `:1872` and `:1884`, the last `_edge_from_row`'s. It meets
> an unknown value as the row's three decoders do:
> `list_traceability_edges` hands it to `_read_all`, which maps every row inside
> `_reading()`, and that re-raises its `ValueError` as
> `StateDatabaseUnreadableError`, naming only the exception type.
> `test_a_store_row_naming_an_unknown_member_reads_as_an_unreadable_database[edge]`
> decodes a row with an unknown `relation_type` inside `_reading()` and gets that
> error, the value absent from its message;
> `test_every_store_read_decodes_its_row_inside_the_reading_guard` is the
> second, by the key in its own body. Nothing under
> `packages/theurian-core/src` calls `list_traceability_edges` yet, and the
> decoder's two `TraceNodeType` constructions are outside the key (Amendment 1).

## Amendment 3 — typer 0.29 changed the `propose --kind` refusal's message and method (2026-11-18, #1084)

> **This is an append-only amendment.** #1084 bumps typer from 0.27.3 to 0.29.1.
> Typer 0.29.0 validates parameters with Pydantic. Its
> [release notes](https://github.com/fastapi/typer/blob/0.29.1/docs/release-notes.md),
> under 0.29.0 as clarified in 0.29.1, say that "Some validation error messages,
> help text, and usage output have changed" and that "Callback parameter objects
> no longer expose Click's `.type`, `.make_metavar()`, `.human_readable_name`, or
> `.type_cast_value()`". Both sentences are absent from the file at tag 0.29.0,
> whose entry says only that "Some validation error messages have changed". Two
> cells of *Context*'s `theurian propose --kind` row are retracted. The row's
> line is not edited, since ADR-0040's claims pin holds every line this record
> had at `5ad30799` in place (Amendment 2); the note under that table replaces
> them.
>
> - The message `'requirement' is not one of 'architecture', ..., 'known-exception'.`
>   is now the same text behind a `Value error, ` prefix, quoted in full in the
>   note.
> - The method "the option's own type converted the value on the built command;
>   the command was not invoked" reads the option's `.type`. On 0.29.1 the built
>   command's `kind` option, a `typer.core.TyperOption`, has no such attribute,
>   and reading it raises `AttributeError`. The note's `CliRunner` invocation of
>   `propose_app` replaces it.
>
> Both were re-measured at `d97c48c3`, a commit on the branch of #1084. The
> rest of the row holds: the message names the value and the valid set, and
> the value is still refused at option parsing. On the note's `CliRunner`
> invocation, the refusal's traceback passes through Click's
> `handle_parse_result` into `_TyperParameter.process_value` at
> `typer/core.py:109` in typer 0.29.1, which the test does not assert.
>
> The note's `cli/propose_commands.py:151-153` is a separate, pre-existing
> line drift, not a typer change. The row's `:148-150`, in its first cell, are
> the `kind` parameter's lines at this record's anchor, `f0e4d754`, and they
> were already `:151-153` at `abe80186`, #1084's base on `main`. That cell is
> not retracted: the note gives the new lines only because it re-anchors the
> row's measurement at the commit it names, and so cites that commit's lines.
> *Context*'s other cites stay dated to `f0e4d754`.

## Amendment 4 — `knowledge.get` judges its item in `_readable_row` (2026-12-07, #1034)

> **This is an append-only amendment.** #1034's traversal engine stage moves
> one sentence of *Context*. That line is not edited, since ADR-0040's claims
> pin holds every line this record had at `5ad30799` in place (Amendment 2);
> it carries a marker pointing here. The lines this amendment gives as
> current are read at `07904139`, a commit on the branch of #1034's engine
> pull request.
>
> - **The *Derived store row decoders* row** says `knowledge.get`'s first store
>   read, `get_item_metadata` → `_item_from_row`, comes "before its
>   `may_surface`/`may_disclose` gate (`:2351-2352`)". `knowledge_get` no longer
>   calls either gate. It and `_gated_endpoint` each held a copy of one
>   judgement, refusing a missing, revisionless or withheld row, and #1034
>   moved it into one function that both call: `_readable_row`
>   (`mcp/tools.py:1160`). It returns `None` for a missing row or one with no
>   current revision, and otherwise calls `may_surface`, then `may_disclose`,
>   returning `None` if either refuses (`:1171-1175`). `knowledge_get` hands it
>   the row `get_item_metadata` returns, and `_gated_endpoint` the row
>   `get_item_exact_metadata` returns. The row's order still holds:
>   `get_item_metadata` (`:2465`) runs before `_readable_row` (`:2472`), which
>   runs before `current_revision` (`:2483`), and `list_relations` (`:2490`)
>   runs before `_relation_is_visible` (`:2501`). The row's own `mcp/tools.py`
>   cites, `:2343`, `:2351-2352`, `:2397` and `:2415`, were right at this
>   record's anchor, `f0e4d754`, and had already drifted by `82762e2e`;
>   *Context*'s other cites stay dated to `f0e4d754`.
>   `test_knowledge_get_decodes_its_item_and_relations_before_the_gate_the_revision_after`
>   (`test_adr_0039_populations.py`) follows `knowledge_get`'s calls into
>   `_readable_row` and asserts that `get_item_metadata` runs before
>   `may_surface`, `may_surface` before `current_revision`, and
>   `list_relations` before `_relation_is_visible`. It does not place
>   `may_disclose`.
> - **Compliance, *Still owed* item 3** keys its faces on the gate register as
>   "every gate site that decodes a row before it judges it". The register
>   now names `_readable_row` where it named `register.knowledge_get` and
>   `_gated_endpoint`, in `STATUS_GATE_CALL_SITES` and
>   `DISCLOSURE_GATE_CALL_SITES` both, and `_readable_row` decodes nothing: it
>   judges the row its caller read. The key is therefore the read of the
>   function that hands a registered site its row, and a face is that read
>   running before the site's judgement. For `current_item` and
>   `CanonicalVisibility._may_surface` that function is the site itself; for
>   `_readable_row` it is `knowledge_get`, through `get_item_metadata` (the
>   first bullet), and `_gated_endpoint`, through `get_item_exact_metadata`.
>   `test_three_more_registered_gate_sites_decode_a_row_before_they_judge_it`
>   (`test_adr_0039_populations.py`) asserts that `_readable_row`,
>   `current_item` and `CanonicalVisibility._may_surface` are in
>   `STATUS_GATE_CALL_SITES`; that `get_item_exact_metadata`, which decodes
>   through `_item_from_row`, runs before `may_surface` in `_gated_endpoint`,
>   following its call into `_readable_row`; that `get_item_metadata` runs
>   before `may_surface` in `current_item`; and that `item`, which reaches
>   `get_item_metadata` through `_lookup`, runs before it in `_may_surface`. It
>   reads no other register and places no `may_disclose` call. The item's
>   `mcp/tools.py:1190` is `get_item_exact_metadata`'s call in
>   `_relation_is_visible` at `f0e4d754`. PR #1131 (`82762e2e`) moved that read
>   into `_gated_endpoint`, so the neighbour face now raises through
>   `_relation_is_visible` → `_gated_endpoint` → `get_item_exact_metadata` →
>   `_item_from_row`, the read at `:1154`. The item's other cites stay dated to
>   `f0e4d754`, as its 0.5.1 correction gives them.

## Amendment 5 — `knowledge.trace` is registered: an entry point, a cross-file `$ref` and two published fields (2026-12-08, #1034)

> **This is an append-only amendment.** Registering `knowledge.trace` moves
> four things *Context* and decision 9 state. None of their lines is edited,
> since ADR-0040's claims pin holds every line this record had at `5ad30799` in
> place (Amendment 2); each carries a marker pointing here. What this amendment
> gives as current is read at `74a8d5a4`, a commit on the branch of #1034's
> registration pull request.
>
> - **MCP `knowledge.trace`, its `edgeType`, through `_closed_value`** is an
>   entry point the table does not hold. The input schema checks the value's
>   type and length and publishes no `enum` for it (ADR-0040 decision 8), so an
>   unknown member reaches the handler, which bounds it at 200 characters
>   (`bounded`) and then calls `_closed_value(RelationType, …, "edgeType")`
>   (`mcp/tools.py:2600-2602`). The refusal is a `ToolError`, as for the `kind`
>   row's tools:
>   `` `edgeType` must be one of: implements, implemented_by, supersedes, superseded_by, depends_on, constrained_by, verified_by, reviewed_by, contradicts, related_to, derived_from, evidenced_by, rejects, exception_to. ``
>   It names the field and the valid set, not the value. Measured: `_closed_value`
>   called with `traces_to`; `related_to` accepted.
>   `test_a_value_outside_a_vocabulary_is_refused_naming_the_vocabulary[edgeType]`
>   (`test_knowledge_trace.py`) calls `knowledge.trace` with an `edgeType` that
>   is no member and asserts that message, behind the SDK's
>   `Error executing tool knowledge.trace: ` prefix. The same handler parses
>   `startType` into `TraceNodeType`, which is outside *Context*'s key
>   (Amendment 1).
> - **The pasted run.** *Context*'s second command finds a `_closed_value` call
>   only when the call and its class share a line. `knowledge.trace`'s call
>   wraps, leaving the class on the continuation line, so the command as written
>   prints only the two calls Amendment 2's run printed. The run below widens
>   it by one alternative, a line opening with one of the three classes and a
>   comma, and prints the three calls the claims pin's key finds; the other two
>   commands are run as written. Re-run on 2026-12-08 at the same commit,
>   `74a8d5a4`, on the branch of #1034's registration pull request:

```console
$ git grep -n -E 'KnowledgeKind\(|RelationType\(|OperationKind\(' -- packages/theurian-core/src
packages/theurian-core/src/theurian/application/okf_import.py:288:        return KnowledgeKind(concept.kind)
packages/theurian-core/src/theurian/application/proposal_service.py:4074:            kind = OperationKind(raw)
packages/theurian-core/src/theurian/domain/enums.py:57:class KnowledgeKind(StrEnum):
packages/theurian-core/src/theurian/domain/enums.py:73:class RelationType(StrEnum):
packages/theurian-core/src/theurian/domain/migration.py:51:class OperationKind(StrEnum):
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1670:                kind_=KnowledgeKind(payload["kind"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1690:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1697:                relation_type=RelationType(payload["relationType"]),
packages/theurian-core/src/theurian/infrastructure/filesystem/migration_loader.py:1899:            kind=KnowledgeKind(metadata["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1828:        kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1854:            kind=KnowledgeKind(row["kind"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1931:        relation_type=RelationType(row["relation_type"]),
packages/theurian-core/src/theurian/infrastructure/sqlite/store.py:1966:        relation_type=RelationType(row["relation_type"]),
$ git grep -n -E '_closed_value\((KnowledgeKind|RelationType|OperationKind),|^[[:space:]]+(KnowledgeKind|RelationType|OperationKind), ' -- packages/theurian-core/src
packages/theurian-core/src/theurian/mcp/tools.py:2601:                RelationType, bounded("edgeType", edgeType, MAX_VOCABULARY_CHARS), "edgeType"
packages/theurian-core/src/theurian/mcp/tools.py:3566:                kind=_closed_value(KnowledgeKind, kind, "kind"),
packages/theurian-core/src/theurian/mcp/tools.py:3726:                    kind=_closed_value(KnowledgeKind, kind, "kind"),
$ git grep -n -E '^[[:space:]]+(KnowledgeKind|RelationType|OperationKind)( \| None)?,' -- packages/theurian-core/src/theurian/cli
packages/theurian-core/src/theurian/cli/propose_commands.py:152:        KnowledgeKind | None, typer.Option("--kind", help="What sort of knowledge (required).")
```

> Of the first command's thirteen lines, three are class statements and four
> the loader's constructions, as in Amendment 2's run; the six construction
> sites left are `okf_import.py:288`, `proposal_service.py:4074` and the
> store's `:1828`, `:1854`, `:1931` and `:1966`, the last `_edge_from_row`'s.
> Amendment 2 closes by saying nothing under `packages/theurian-core/src`
> calls `list_traceability_edges` yet. That was already false at `d162aead`,
> the merge of the traversal engine in #1136: `_Walk._edges_at` in
> `mcp/trace.py` calls it, and `knowledge.trace` now reaches that call.
>
> - **The cross-file `$ref` count.** *What the scan cannot report* says
>   `git grep -n -E '"\$ref": *"[^#"]' -- schemas` prints 10. It prints 11; the
>   eleventh is `knowledge-trace-input.schema.json`'s `allOf` to
>   `tool-context`. The targets are still `tool-context`, `retrieval-result`
>   and `retrieval-metadata`, so none points into `migration.schema.json`.
>   `test_the_cross_file_ref_population_is_held_exact`
>   (`test_adr_0039_schemas.py`) holds the eleven (file, target) pairs, each
>   once.
> - **Values in response fields.** *Context* says values travel un-enumerated
>   in two response fields, neither under a response schema, and decision 9
>   names the same two. `knowledge.trace` publishes a `relationType` in two
>   more, on each `edges` entry and each `relations` entry
>   (`mcp/trace.py:138`, `:242`), both under
>   `knowledge-trace-response.schema.json`, which types each as a string with
>   no `enum`. A client meets a member it does not know there as an
>   unrecognised string, as in the other two, and *Context*'s key,
>   `git grep -n -E '"operations"|"relationType"|\.value for ' -- packages/theurian-core/src/theurian/mcp`,
>   now also prints those two lines.
>   `test_a_governed_value_is_published_only_in_the_pinned_unenumerated_response_fields`
>   (`test_adr_0039_wire.py`) holds the dict literals under `mcp/` that publish a
>   `relationType` or `operations` key as exactly four, in `knowledge_get`,
>   `_drafted_migration_payload`, and `mcp/trace.py`'s `_edge_payload` and
>   `expand`, and the trace response schema's two `relationType` fields as a
>   string with no `enum`. *Context*'s scan still finds no
>   `relationType` member outside the migration schema, so decision 9's ground
>   holds as far as that scan reaches. Under `mcp/`, `KnowledgeKind` still
>   appears only as the two `_closed_value` inputs, so no MCP response
>   publishes one.

## Amendment 6 — `TraceNodeType` joins the schema scan: four occurrences, none closing (2026-12-16, #1034)

> **This is an append-only amendment.** Amendment 1 says *Context*'s scan lists
> seven classes in `GOVERNED`, not `TraceNodeType`, and that #1034 adds it.
> #1034's C3b pull request,
> [#1154](https://github.com/theurian/theurian/pull/1154), adds it to `GOVERNED`
> and to `ADDITIVE` in `packages/theurian-core/tests/adr_0039_support.py`. That
> makes Amendment 1's sentence true, and measures decision 9's ground for
> `TraceNodeType`, which Amendment 1 recorded as not yet measured. *Context*'s
> run, its class table and its sentence that `definition-name` does not occur
> are not edited, since ADR-0040's claims pin holds every line this record had
> at `5ad307999ee1` in place (Amendment 2); a marker after the run and one after
> that sentence point here.
> The run is read at `7349367222b3`, a commit on the branch of #1154.

### What the wire carries, with TraceNodeType governed

> *Context*'s script, with `enums.TraceNodeType,` added as the last entry of
> its `GOVERNED`, run from the repository root at that commit, prints:

```text
definition-name project-config.schema.json 1 {'requirement': 1}
enumerated project-config.schema.json 6 {'approved': 1, 'deprecated': 1, 'draft': 1, 'proposed': 1, 'rejected': 1, 'superseded': 1}
enumerated retrieval-result.schema.json 11 {'approved': 1, 'authoritative': 1, 'confidential': 1, 'draft': 1, 'inferred': 1, 'internal': 1, 'proposed': 1, 'public': 1, 'restricted': 1, 'reviewed': 1, 'unverified': 1}
key-closure knowledge-status-response.schema.json 3 {'approved': 1, 'draft': 1, 'proposed': 1}
non-closing project-config.schema.json 1 {'approved': 1}
overlap review-findings-response.schema.json 1 {'security': 1}
overlap review-generate-knowledge-candidate-input.schema.json 2 {'known-exception': 1, 'rejected-approach': 1}
pattern project-config.schema.json 1 {'architecture': 1}
property-name project-config.schema.json 4 {'issue': 1, 'security': 1, 'specification': 1, 'test': 1}
migration 61 {'enumerated': 57, 'non-closing': 2, 'property-name': 2}
published 30 {'definition-name': 1, 'enumerated': 17, 'key-closure': 3, 'non-closing': 1, 'overlap': 3, 'pattern': 1, 'property-name': 4}
```

> `test_the_adrs_pasted_scan_output_is_the_live_scan`
> (`test_adr_0039_schemas.py`) builds the same lines from
> `adr_0039_support.occurrences` over every schema under `schemas/` and
> compares them with this block. Each class, with this run's count:

| Class | The occurrence is | Outside the migration schema | Where |
| :-- | :-- | --: | :-- |
| enumerated | a value of a closing construct contained in one governed set | 17 | `retrieval-result.schema.json`'s `status` (3), `trustLevel` (4) and `sensitivity` (4); `project-config.schema.json`'s `retrieval.includeStatuses` (6) |
| key-closure | a property name of an object that closes its property names to names contained in one governed set | 3 | `knowledge-status-response.schema.json`'s `itemsByStatus`: `approved`, `draft`, `proposed` |
| overlap | a value of a closing construct contained in no governed set | 3 | `review-generate-knowledge-candidate-input`'s `category`: `rejected-approach` and `known-exception` (`domain/enums.py:69-70` against `:133-134`); `review-findings-response`'s `reviewer`: `security` (`domain/enums.py:64` against `domain/review_finding.py:65`) |
| pattern | a member spelled in a `pattern` value or a `patternProperties` key | 1 | `project-config.schema.json`'s `traceabilityPolicy` key pattern `^(domain-behavior\|architecture\|bug-fix\|refactoring\|formatting)$`, with `additionalProperties: false`: it closes the policy's keys to a change-category vocabulary that shares `architecture` with `KnowledgeKind`, and its `domain-behavior` is not `domain` |
| property-name | a property-name occurrence: a property name, or a `required` entry, in an object that does not close its names to a governed set | 4 | `project-config.schema.json`'s `security` section; and `specification`, `test` and `issue`, `TraceNodeType` members, among the eight property names of the per-change-type object at `#/properties/traceabilityPolicy/patternProperties/^(domain-behavior\|architecture\|bug-fix\|refactoring\|formatting)$`. That object has `additionalProperties: false`, but its names are in no one governed set, so it is not a key-closure |
| definition-name | a key under `$defs` or `definitions` | 1 | `project-config.schema.json`'s `$defs/requirement`, at `#`: the level a change type requires (`required`, `optional`, `none`), spelled as `TraceNodeType`'s `requirement` |
| non-closing | a `default` or `examples` value | 1 | `includeStatuses`' `default`, `["approved"]` |
| unclassified | none of the above | 0 | — |

> The `overlap` row's line cites are *Context*'s, measured at `f0e4d754d8b1`; they
> hold at `7349367222b3`, a commit on the branch of #1154.
>
> **What moved against *Context*'s run.** Four occurrences, all in
> `project-config.schema.json`, each a member only `TraceNodeType` holds:
> `requirement`, the name of the `$defs` entry at `#`, as `definition-name`;
> and `specification`, `test` and `issue`, property names of the object at
> `#/properties/traceabilityPolicy/patternProperties/^(domain-behavior|architecture|bug-fix|refactoring|formatting)$`,
> as `property-name`. The published population is 30, from 26; the migration
> schema's is 61, unchanged. *Context* says neither `definition-name` nor
> `custom-key` occurs; `definition-name` now occurs once, and `custom-key`
> still does not.
>
> **Decision 9's ground holds for `TraceNodeType`, as far as the scan
> reaches.** None of the four closes a value or a key set to it: the
> `traceabilityPolicy` object closes its names, but they are in no one
> governed set, and a `$defs` key names a definition. Every `enumerated` and
> `key-closure` occurrence is still a `status`, `trustLevel` or `sensitivity`
> member, and those three sets share no member with `TraceNodeType`.
> `test_no_published_occurrence_closes_a_value_to_kind_relation_type_or_the_operation_set`
> asserts that subset, and that no `overlap` construct contains a whole
> governed set, `TraceNodeType` now among them; its third assertion is keyed
> on `kind`, `relationType` and the operation set and does not read
> `TraceNodeType`. `test_each_published_occurrence_sits_where_the_class_table_says`
> holds every published occurrence by class, file, pointer and member against
> its module's own `WHERE`, which names both new sites.
> `test_the_class_table_counts_each_class_the_published_scan_finds` compares
> the table's header, and its third column for the eight classes, with the
> live counts; it does not read the *Where* column.
>
> **`ADDITIVE`, and the entry-point population it does not widen.** With
> `TraceNodeType` in `ADDITIVE`,
> `test_the_additive_classes_define_their_members_and_nothing_else`
> (`test_adr_0039_populations.py`) requires one undecorated
> `class TraceNodeType(StrEnum):` whose body past its docstring is member
> assignments alone. *Context*'s entry-point population stays keyed on the
> three classes, as the claims module's *Reach* states and Amendment 1 records,
> so four `TraceNodeType` sites stay outside that pin: the class statement
> (`domain/enums.py:160`), `_edge_from_row`'s two `TraceNodeType(row[...])`
> constructions (`infrastructure/sqlite/store.py:1965`, `:1967`), and
> `knowledge_trace`'s `_closed_value` call for `startType`
> (`mcp/tools.py:2592-2594`). ADR-0040 decision 9's row 9 holds the
> decode-before-gate face of the store's two, as Amendment 1 says.

## Amendment 7 — Roadmap §9 candidate 2 is decided without moving `status` (2026-12-21, ADR-0042, #273)

> **This is an append-only amendment.**
> [ADR-0042](0042-opt-in-historical-access-along-the-supersedes-chain.md),
> accepted, is roadmap §9 candidate 2's ADR. Two passages of this record
> expected it to change `SURFACEABLE_STATUSES`. It does not, and both keep
> their sentences; decision 8's carries a marker pointing here, and
> *Compliance* item 6, the last line this record had at `5ad30799`, can take
> none, since ADR-0040's claims pin admits nothing after that line but an
> amendment.
>
> **Decision 8's last sentence** names candidate 2 as the concrete case of a
> `status` change, one that "would move the three-member `status` enum
> `retrieval-result.schema.json` publishes and `itemsByStatus`'s key set".
> ADR-0042's decision 1 leaves `SURFACEABLE_STATUSES` and `may_surface`
> unchanged and adds a separate history predicate, consulted only by
> `knowledge.get` and `knowledge.trace` under `includeSuperseded`. So neither
> published set moves, and no `status` member is added, which leaves the
> decode-before-gate clause decision 8 attaches to a new member out of play.
> Decision 8's route was taken all the same: ADR-0042 is the ADR, written
> before implementation, and its decision 3.9 sends any later change to its
> own value set, `{disclosable}`, down that route.
>
> ***Compliance* item 6 is discharged.** ADR-0042 states the effect on
> `protocolVersion`: none. Its decision 4 publishes a history row's `status`
> as a string, in no closing construct, leaves `retrieval-result.schema.json`'s
> `status` enum and `itemsByStatus`'s keys as they are, and makes
> `includeSuperseded` an optional input field, additive under
> `docs/protocol/mcp-tools.md`'s *Changing this contract*. Its decision 3.9
> applies decision 9's test to the new migration field: no schema outside the
> migration format closes a value set to `{disclosable}`. Both are decisions.
> D2c implements them, and the schema changes that make them true of the wire
> are listed in ADR-0042's *Compliance* item 3.

## Amendment 8 — a refused migration operation names its field (2026-12-24, #849, PR #1325)

> **Amended, 2026-12-24 ([#849](https://github.com/theurian/theurian/issues/849)).**
> This record describes the state before #849, and quotes the `oneOf` refusal as
> current, in the loader and validator rows of the refusal table, decision 2
> ("today's refusal cannot be told from a typo"), decision 3 ("That advantage
> holds until #849 is merged"), decision 10, the matrix's C1 row ("today with
> the undiagnosable message"), the first *Negative* item and *Compliance*
> item 1. Each keeps its sentence. `_operation_rejection` now reports the error of
> the branch the operation's `op` selects, not the whole `oneOf`: the first
> error, `(and N more)` for what it left unnamed, and, for an unknown property
> or a value outside an `enum` or `const`, `this build's '<op>' does not know
> it; a newer Theurian Core may define it`. An unknown or non-string `op` reads
> `<value> is not an operation this build knows`. Measured on 2026-12-24 by a
> real CLI run, for `historyDisclosure` on a `deprecateItem`: `<file> is invalid
> at operations/5: has the unexpected property 'historyDisclosure'; this build's
> 'deprecateItem' does not know it; a newer Theurian Core may define it`.
>
> The legal-note truncation residual recorded in the loader row is closed: the
> refusal names the field whether or not the echoed value survives
> `MAX_ECHOED_VALUE`
> (`test_adr_0039_refusals.py::test_a_legal_note_no_longer_truncates_the_unknown_relation_type_out_of_the_refusal`).

## Amendment 9 — the open refuses a state another engine built (2026-12-25, #853, PR #1329)

> **Amended, 2026-12-25 ([#853](https://github.com/theurian/theurian/issues/853)).**
> *Context*'s *The derived store* ("Nothing at open checks which engine built
> the database"), decision 6 ("nothing at open reads `engine_version`") and the
> fourth *Negative* item's last clause describe the state before #853. Each
> keeps its sentence and carries a marker pointing here, as does *Compliance*
> item 3, whose last sentence names this check. `_assert_schema_version`, which
> `_prepare` runs for both openers, now reads `schema_metadata.engine_version`
> after the schema check and refuses a mismatch with
> `EngineVersionMismatchError`, a subclass of `SchemaVersionMismatchError`, so a
> state another engine built is refused at open instead of served. The check
> compares version numbers only, so it does not reach item 3's other face: a
> row naming a member this build lacks, in a database whose two versions match
> this build's.
>
> One reader skips the engine check. `read_migration_history` calls `_prepare`
> with `engine=False` and selects only `migration_id` and `checksum` from
> `migration_history`: the schema version alone fixes that table's form, and
> FR-K5's check of applied migrations has to read across an engine change. The
> connection never leaves the function. Its one caller,
> `store.applied_migrations_of_any_engine`, is called from `cli/commands.py`'s
> `_applied_migration_ids` and `_verify_history`, each inside
> `except EngineVersionMismatchError`.
>
> `packages/theurian-core/tests/integration/test_engine_version_at_open.py`
> holds the behaviour. Both openers refuse a database created at another engine
> version (`test_a_database_another_engine_wrote_is_refused_at_open_by_both_openers`).
> `knowledge.search` on both retrieval paths, `knowledge.get`,
> `knowledge.trace`, `knowledge.status` and `knowledge.proposeChange` each
> answer a state whose stored engine version is another with an engine refusal
> carrying neither the item's title nor its body
> (`test_no_tool_serves_from_a_state_another_engine_built`), and
> `knowledge.get` answers a withheld id and an absent id identically there
> (`test_a_withheld_id_and_an_absent_id_are_refused_identically_on_a_mismatched_state`).
> `theurian migrate apply` replaces a state another engine built with a new
> database, from which the item is served again
> (`test_apply_replaces_a_state_another_engine_built_and_the_item_is_served_again`),
> and still refuses an edited applied migration across the engine change, with
> a checksum error and no new database
> (`test_apply_still_refuses_an_edited_applied_migration_across_an_engine_change`).
> `test_adr_0040_claims.py::test_only_the_migration_history_read_skips_the_engine_check`
> holds the skip: `read_migration_history` makes the one call passing a literal
> `engine=False`, and `applied_migrations_of_any_engine` is called from those two
> functions only.

## Amendment 10 — the engine version is 2 (2026-12-30, #272, PR #1344)

> **Amended, 2026-12-30 ([#272](https://github.com/theurian/theurian/issues/272)).**
> *Context*'s `MIGRATION_ENGINE_VERSION = 1` carries a marker pointing here:
> [ADR-0041](0041-the-status-transition-graph-enforced-at-apply.md) decision 4
> bumped it to 2, which `test_adr_0039_claims.py` asserts.
