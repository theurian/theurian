# ADR-0038: The Specification entity folds into a knowledge `kind`

- Status: accepted
- Date: 2026-09-29
- Deciders: Theurian maintainers
- Requirements: FR-T1, FR-T2, FR-T3
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 6 — whether
  the `Specification` entity folds into a knowledge `kind`
  ([#277](https://github.com/theurian/theurian/issues/277))
- Situates against [ADR-0005](0005-yaml-knowledge-migrations.md) (the closed
  operation set the retirement changes) and
  [ADR-0010](0010-three-layer-knowledge-model.md) (a structured source is
  preserved, never converted)

**This ADR records a decision and ships no code.** No enum member, operation,
schema or table moves here. It is Phase C slice C1; the closed-enum
extension-compatibility policy
([#274](https://github.com/theurian/theurian/issues/274), roadmap §9 candidate
3) is slice C2, and the traceability representation
([#275](https://github.com/theurian/theurian/issues/275), candidate 4) is C3.

**Every repository fact below was measured on 2026-09-29 against `origin/main`
at `855ebd87`.** Source paths are relative to
`packages/theurian-core/src/theurian/`; paths beginning `packages/`, `schemas/`,
`examples/` or `.theurian/` are from the repository root.

> **Amended on 2026-09-30, by [ADR-0039](0039-closed-set-extension-compatibility.md)
> ([#274](https://github.com/theurian/theurian/issues/274)), the policy decision 4
> waited for.** It moves this record in the places listed below. The block sits
> here, above *Context*, because those places span *Decision*, *Negative*,
> *Alternatives considered* and *Compliance*, and this is where a reader of any of
> them enters the record.
>
> - ***Negative*, first item, "Both halves of the fold are protocol changes".**
>   Under ADR-0039 the `kind` half is additive: no `apiVersion` or
>   `protocolVersion` bump, a Core MINOR (its decision 2). The operation half is a
>   removal from Core's writers only, which by itself bumps neither `apiVersion`
>   nor `protocolVersion` (its decision 4); what a committed v1
>   `registerSpecification` or `supersedeSpecification` does once the
>   `specifications` table goes is its decision 6's. That item's sentence that
>   ADR-0005 "says nothing of removing one" was true when measured and is not
>   now: ADR-0005 carries an amendment pointing to ADR-0039.
> - **Decision 4's precondition is met**: #274's policy is accepted, as ADR-0039.
> - **Decision 5 and rejected alternative (b) are narrowed by ADR-0039 decision
>   6.** A frozen v1 document's effect may change only under that decision's
>   engine-version path: a `MIGRATION_ENGINE_VERSION` bump with the recorded
>   replay that decision requires, and never for an effect that reaches
>   `status`, `sensitivity` or the withdrawal purge, or that moves which rows a
>   gate reads. Every other change of meaning takes a new `apiVersion`, as
>   decision 5 says.
> - ***Compliance*, Still owed item 1, is discharged** by ADR-0039.
> - ***Compliance*, Still owed item 2, is narrowed** by ADR-0039 decisions 4 and
>   6, in five places. Its "remove `registerSpecification` and
>   `supersedeSpecification` from `OperationKind`, the migration schema, the
>   loader and `V1_OPERATION_KINDS`" becomes: remove them from Core's writers —
>   `V1_OPERATION_KINDS` and the propose paths; `OperationKind`, the migration
>   schema and the loader keep reading both operations, and with them the
>   `status` values `$defs/opRegisterSpecification` admits. Its "remove … `SpecId`,
>   `SpecificationStatus`" becomes: the loader's parse of a v1
>   `registerSpecification` keeps reading its `specId` and `status`
>   (`infrastructure/filesystem/migration_loader.py:1714`, `:1718`;
>   `domain/migration.py:272-287`), by these types or by a re-typed parse, which
>   is #841's choice. Its "amend ADR-0005's operation list" becomes: record the
>   two operations as outside Core's writers; ADR-0005's list stays the permanent
>   v1 read grammar. Its "move every committed document and fixture that names
>   either operation …, the sample project's migration among them" becomes:
>   committed documents that name either operation stay as written, since they
>   are frozen history (ADR-0039 decision 4), and fixtures that exercise the v1
>   read of both operations are kept. And its removal of the `specifications`
>   table is conditional on ADR-0039 decision 6's engine-version path: without
>   that path's recorded replay, the operations keep their original effect and
>   the table they write stays.

## Context

Two representations of a specification coexist. The uniform model —
`KnowledgeItem`, `KnowledgeRevision`, the closed `KnowledgeKind`, typed
`KnowledgeRelation`s — carries every governed item. Beside it,
`domain/specification.py` declares a `Specification` entity with its own table
(`CREATE TABLE specifications` in `infrastructure/sqlite/schema.py`), its own
identifier (`SpecId`), its own status vocabulary (`SpecificationStatus`) and two
migration operations, `registerSpecification` and `supersedeSpecification`.
Phase C is to build traceability edges (FR-T2) and the queries over them (FR-T3)
on one of the two. #277 states why the choice is made now: it is expensive to
reverse once edges point at ids. No edge exists yet: `traceability_edges` is
declared in `schema.py`, and `CanonicalStore.add_traceability_edge` and
`list_traceability_edges` are declared on `domain/ports/canonical_store.py` with
no implementation and no caller.

**The entity is a reference from a knowledge item to a separate document,
pinned at one revision of that item.**
`application/migration_engine.py`'s `_register_specification` looks up the
operation's `itemId`, refuses when that item has no current revision, and
constructs a `Specification` whose `revision_id` is the item's
`current_revision_id` and whose `title` is the spec id's own string; it passes
no `structured` and no `anchors`. The entity has no item field, so that
revision is its only link to the item. The document is elsewhere: the one
committed `registerSpecification`, the sample project's (*Negative*), registers
`spec.order-cancellation` against `domain.order-cancellation`, a `kind: domain`
item with a `text/markdown` revision, while its `sourceUri` and
`format: application/yaml` name a different tracked file,
`examples/sample-project/.theurian/specifications/order-cancellation.yaml`.
Only a registration writes `revision_id` (an upsert, so re-registering the spec
id re-pins it); a later revision of the item leaves it, since the only other
statement that updates the table, `supersede_specification`, sets `status` and
`superseded_by`. The table's `revision_id` is a foreign key to
`knowledge_revisions(revision_id)`; the table has no `anchors` column and no
`sensitivity` column.
`infrastructure/sqlite/store.py`'s `_specification_from_row` builds a
`Specification` without `anchors`, so a stored specification always reads back
with `anchors=()`.

**Its readers are implemented and never called.** `store.py` implements two
readers, `get_specification` and `list_specifications`, and they hold the only
`FROM specifications` SQL in `packages/theurian-core/src`. No call of
`.get_specification(` or `.list_specifications(` exists anywhere in the
repository. The only calls into the store's specification methods are the two
writes in `migration_engine.py`, `register_specification` and
`supersede_specification`. The OKF export (`application/okf_export.py`) walks
knowledge items, revisions and relations and never the `specifications` table,
so today no export carries a specification's row or the document its
`source_uri` names; the item it was registered against is exported as any item
is.

**Neither side persists a parsed payload.** `Specification.structured` defaults
to an empty dict, and `_register_specification` never sets it.
`KnowledgeRevision.structured` is declared, stored
(`knowledge_revisions.structured`) and published by `knowledge.get`
(`mcp/tools.py`), but no construction of a `KnowledgeRevision` in
`packages/theurian-core/src` other than the store's row decoder passes
`structured`: the migration engine's does not, and `KnowledgeRevision.create`
has no caller there. The parsers under `infrastructure/filesystem/parsers/` do
produce a parsed form, and `application/ingestion_service.py` carries it into
`IngestedDocument.structured`, whose only reader is the `theurian ingest`
report. What FR-T1 asks for — a specification registered in its native format
without forcing Markdown — is met today only by the row's pointer: `source_uri`
and `content_format` name the native document and its media type, and no stored
content holds that document; neither `structured` field contributes to it.

**The roadmap recommends the fold and does not state its constraint.** Roadmap
§4 ("Four additions", item 1) recommends the unified form: spec-as-knowledge in
`kind`, the machine-readable payload in `structured`. §9 candidate 6 only poses
the question. Both halves of that fold move a closed set — a new `kind` member,
and two operations leaving ADR-0005's closed operation set — and the policy for
moving a closed set is candidate 3, #274. The roadmap lists candidates 3 and 6 as owed "before
Phase C" and candidate 4, #275, as Phase C's own.

**Why a decision record precedes Phase C's implementation.** §6 principle 3 ("A
disclosure change is ADR-first") names Phase D's history access as its most
direct case, and the README marks only Phase D ADR-first. Phase C's own
Security row nevertheless opens "A graph response is a new disclosure family",
and this ADR was written first on that row's strength. Whether the roadmap
should label Phase C ADR-first too is a question about the roadmap and is not
settled here.

## Decision

1. **A specification is a knowledge item of `kind: specification`.** The item
   is the specification's *document* — the file a registration's `sourceUri`
   names — not the item it is registered against. Its revision body is to be
   that document in its native format under its own `contentType` (ADR-0010);
   its parsed form — which the structured and OpenAPI parsers under
   `infrastructure/filesystem/parsers/` already produce at ingestion, and which
   goes no further today than `IngestedDocument.structured` (*Context*) —
   belongs in that revision's `KnowledgeRevision.structured`, whose persistence
   is owed (*Compliance*, item 4). The link from the governing item
   is to become a typed relation between the two items, its `RelationType` left
   to [#841](https://github.com/theurian/theurian/issues/841) or #275, and
   supersession a `supersedes` relation between specification items; only the
   revision pin will have no item-level home (table below). `KnowledgeKind` has
   no `specification` member today, and this ADR does not add one — decision 4
   says when it lands.
2. **Traceability will address a specification by its knowledge item id, from
   its first edge.** A `TraceNode` whose `node_type` is
   `TraceNodeType.SPECIFICATION` is to carry a knowledge item id: the node type
   names the role, and the id space is the knowledge item id space. A spec id
   an edge source names — [`traceability.md`](../architecture/traceability.md)
   draws a commit trailer, `Refs: spec.order-cancellation` — must be resolved
   to its knowledge item id when the edge is populated (reachability), never
   inside a hop's authority read (T-21). This composes with decision 4 because
   `kind` rides on the revision: `KnowledgeItem.with_revision` adopts
   `kind=revision.metadata.kind` (`domain/knowledge.py`), so an item entered
   before `kind: specification` exists can be retyped by a later revision
   without changing the id its edges address. How an edge is represented is
   #275's and is not decided here.
   *Amended in Amendment 1 (ADR-0040):* for a `Refs:` trailer, the trailer
   names the item id itself, so nothing is resolved at population.
3. **Nothing new is built on the entity.** No new code reads or writes the
   `Specification` entity, the `specifications` table, `SpecId`,
   `SpecificationStatus`, `registerSpecification` or `supersedeSpecification`.
   They stay in the tree, unchanged, until the retirement slice removes them.
4. **The retirement is sequenced after #274.** Neither the `kind` member nor the
   removal of the two operations lands before #274's policy is accepted,
   because each changes a closed set that policy governs (*Negative*, first
   item).
5. **The two operations are not retired by reinterpreting them under
   `theurian.dev/v1`.** Reading `registerSpecification` as an `addAlias` from
   the spec id to the item, or `supersedeSpecification` as a `supersedes`
   relation, under the same `apiVersion` is rejected (*Alternatives
   considered*). A translation layer, if the retirement has one, is something
   #274's policy may choose under a new version; v1 does not silently acquire
   it.

### Where each `Specification` field lands

| `Specification` (`domain/specification.py`) | Where it lands |
| :-- | :-- |
| `spec_id` | The specification item's id. A spec id such as `spec.order-cancellation` may serve as that id or be carried as an alias of it, since `SpecId` shares `ItemId`'s grammar (*Neutral*): reachability may resolve an alias, authority must not (T-21) |
| `project_id` | The specification item's `KnowledgeItem.project_id` / `KnowledgeRevision.project_id` |
| `revision_id` | Split in two, since it is the entity's only link to its governing item (*Context*). **The link** is to become a typed relation from the governing item to the specification item (decision 1). **The pin** — which of the governing item's revisions was current at registration — will **not be carried**: a `KnowledgeRelation` names two items and no revision. Whether an edge or relation carries a revision or commit pin is #275's to decide (roadmap §4 item 2's `source_commit` pinning), and a commit pin would not substitute like-for-like: `revision_id` names which stored revision of the governing item was current, while a commit — that `source_commit`, `KnowledgeRevision.source_commit`, a `SourceAnchor`'s `commit_sha` — names the tree something was measured against, so the choice changes meaning rather than relocating the pin; until then the fold leaves the pin unrepresented |
| `title` | The specification item's `KnowledgeRevision.title`; the entity's is the spec id's own string (*Context*) |
| `status` (`SpecificationStatus`) | The specification item's `KnowledgeStatus` — **not a rename**; see *Negative* |
| `content_format` | The specification item's `KnowledgeRevision.content_type` — the document's media type (`application/yaml` in the sample), not the governing item's (`text/markdown` there) |
| `source_uri` | The specification item's revision body: the document it names is what that revision is to hold (decision 1). The locator string itself is to be carried as a `SourceAnchor` (`source_uri`, plus `file_path` for a tracked file) in that revision's `KnowledgeRevision.source_anchors`, which the migration engine already populates on apply |
| `validity` | The specification item's `KnowledgeRevision.validity` |
| `structured` | The specification item's `KnowledgeRevision.structured`. The payload's home moves from a column that exists, `specifications.structured TEXT NOT NULL DEFAULT '{}'`, to a field whose writer is owed (*Compliance*, item 4); neither holds a payload today (*Context*) |
| `anchors` | The specification item's `KnowledgeRevision.source_anchors` |
| the table's `superseded_by` column, set by `supersedeSpecification` | A `supersedes` relation between two specification items, which `deprecateItem`'s `supersededBy` already writes and which `ACYCLIC_RELATIONS` declares acyclic (INV-6). `KnowledgeRelation.must_be_acyclic` has no caller in `packages/theurian-core/src`; apply-time enforcement is Phase C's Schema row. Mapped onto governing items instead, two specifications registered against one item would be a self-relation, which `KnowledgeRelation` refuses |

## Consequences

### Positive

- **Specification endpoints will land in the id space the existing gate
  already reads.** `mcp/tools.py`'s `_relation_is_visible` checks both
  endpoints of a relation, each read by the id it literally names through
  `CanonicalReadSession.get_item_exact_metadata`, which does not resolve an
  alias, against `may_surface` and `may_disclose`. Keeping the entity would put
  specification endpoints in a second id space with its own status vocabulary
  and no sensitivity column — a second gate to build. **This decision settles
  the id space, not the gate:** Phase C's Security row requires the per-hop
  gate in T-21's corrected form ("a traversal hop must not resolve an alias
  when deciding authority"), and this ADR neither implements nor weakens it.
  Whatever reads a specification endpoint on a hop owes at least both of the
  existing gate's read properties: it does not resolve an alias (T-21), and it
  reads the endpoint's metadata, never its body — the joined `get_item_exact`
  materialised a withheld endpoint's body before withholding it, so a refusal's
  duration carried the body's size, which is
  [T-26](../security/threat-model.md), closed in 0.2.3 by the metadata form.
  A hop read through `get_item_exact` keeps the first property and drops the
  second. It also owes the gate's others: both endpoints judged on status and
  sensitivity (`may_surface`, `may_disclose`), with no direction inference; a
  missing endpoint withheld; and the read scoped to the project, as
  `_ITEM_METADATA_SQL`'s `project_id` scopes it and a `TraceNode`, which carries
  no project, cannot.
  *Amended 2026-12-04: and an endpoint with no current revision withheld, as a
  missing one is (Amendment 5).*
- **A specification item will get the governance every item has.** Status,
  sensitivity, ownership, aliases, relations and supersession are the knowledge
  model's, so none of them needs building a second time for specifications.

### Negative

- **Both halves of the fold are protocol changes, and neither can land before
  #274.**
  - *The `kind` member.* `KnowledgeKind.SPECIFICATION` would extend the closed
    `kind` set. `schemas/migrations/migration.schema.json` publishes it as
    `$defs/kind`. The MCP input schemas
    `schemas/mcp/knowledge-propose-change-input.schema.json` and
    `schemas/mcp/review-generate-knowledge-candidate-input.schema.json` type
    `kind` as a string whose description names `KnowledgeKind` as the closed
    set their handlers refuse against. A new member would change what a v1
    migration and both of those tools admit.
  - *The retiring operations.* `registerSpecification` and
    `supersedeSpecification` are members of ADR-0005's closed operation set.
    ADR-0005 makes *adding* an operation "a protocol change" requiring an
    `apiVersion` bump and says nothing of removing one — the stronger break,
    since committed documents already name the removed kind. Both are in
    `schemas/migrations/migration.schema.json` (`$defs/opRegisterSpecification`,
    `$defs/opSupersedeSpecification`) and in `application/proposal_service.py`'s
    `V1_OPERATION_KINDS`, the set `knowledge.generateMigrationDraft` admits
    ([ADR-0032](0032-the-write-intent-mcp-tool-surface.md) decision 3), so the
    write-intent path can author both today.
  - *The version check has no window.* The published schema pins `apiVersion`
    with `"const": "theurian.dev/v1"`, and two compiled checks refuse on exact
    equality against `MIGRATION_API_VERSION` (`"theurian.dev/v1"`,
    `domain/migration.py`): `infrastructure/filesystem/migration_loader.py`
    (`if document["apiVersion"] != MIGRATION_API_VERSION:`) and
    `application/proposal_service.py`
    (`if document.get("apiVersion") != MIGRATION_API_VERSION:`). A bump with no
    dual-acceptance window refuses every committed v1 document.
  - *What is committed, measured 2026-09-29 at `855ebd87`.* The dogfood corpus
    holds 49 migrations
    (`git ls-tree -r --name-only HEAD .theurian/migrations/ | grep -c '\.yaml$'`),
    all `apiVersion: theurian.dev/v1`
    (`git grep -h '^apiVersion' -- .theurian/migrations/ | sort | uniq -c`
    prints `49 apiVersion: theurian.dev/v1`), and none names either operation
    (`git grep -c -E 'registerSpecification|supersedeSpecification' -- .theurian/migrations/`
    prints nothing). Across every committed `.yaml` and `.yml` file, the one
    naming either operation is the sample project's
    `examples/sample-project/.theurian/migrations/01K1DEFABC01234567890ABCDE-add-order-cancellation.yaml`
    (`git grep -l -E 'registerSpecification|supersedeSpecification' -- '*.yaml' '*.yml'`).
    Migrations in other repositories cannot be measured from here, so the
    retirement cannot assume that none of them names either operation.
- **`SpecificationStatus` does not survive as a rename.** It holds `draft`,
  `active`, `superseded` and `retired`; `KnowledgeStatus` holds `draft`,
  `proposed`, `approved`, `deprecated`, `superseded` and `rejected`. The obvious
  starting correspondence — `draft`→`draft`, `active`→`approved`,
  `superseded`→`superseded`, `retired`→`deprecated` — is a candidate, not a
  decision: `active` says a specification is in force where `approved` says an
  item passed review, `proposed` and `rejected` have no specification
  counterpart, and whichever mapping is chosen decides what `may_surface` does
  with a specification. The retirement slice owes it.
- **The fold will drop the revision pin until #275 decides whether an edge
  carries one** (the field table): the relation will keep which item a
  specification governs and lose which of that item's revisions was current at
  registration. Nothing reads the pin today (*Context*).
- **Until the retirement lands, the old path stays open.** A v1 document may
  still carry `registerSpecification`, including one drafted through
  `knowledge.generateMigrationDraft`, and it writes a row that no caller reads.

### Neutral

- **Existing `specifications` rows are not migrated.** The canonical store is
  derived ([ADR-0004](0004-sqlite-is-a-derived-artifact.md);
  `infrastructure/sqlite/schema.py`'s module docstring: every byte is
  reconstructible by replaying the Git-tracked migrations into an empty file),
  so the rows will stop being produced when the operations retire. How a
  committed v1 document that names a retired operation is then read is #274's
  to decide, under a version signal.
- **`SpecId` and `ItemId` are separate namespaces by name only.** Both subclass
  `_DottedId` (`domain/identifiers.py`), and the migration schema types `specId`
  and `supersededBy` as `$defs/itemId`. So a spec id can serve as the
  specification item's own id. Carried as an alias instead, it meets the alias
  collision guard only as an `addAlias` (*Compliance*, Still owed item 2).
- **`SpecificationProvider` is not retired here.** The port
  (`domain/ports/specification_provider.py`) has no implementation — no
  `def discover` exists under `packages/` outside it — and its `discover`
  returns `tuple[Specification, ...]`. Under the fold that return type must
  move with the entity; the port itself is a discovery concern
  ([ADR-0003](0003-ports-and-adapters.md)) and stays.
- **`UNPOPULATED_TABLES` does not move.**
  `packages/theurian-core/tests/integration/test_canonical_store_corruption.py`
  excludes `traceability_edges`, and only that table, from its
  every-table-holds-a-row check. A change to that set belongs to the slice that
  populates the table.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **Keep `Specification` a separate entity and bridge it to knowledge by relations or traceability edges** | It doubles every future surface: a second id space for trace endpoints; a second status vocabulary that `may_surface` does not read; no sensitivity axis, since the table has no `sensitivity` column; a second supersede mechanism beside the `supersedes` relation, which INV-6 requires to be acyclic; and a second population for every walker — the index build, `knowledge.get`'s relations, the OKF export — none of which reads the `specifications` table today. It keeps a table whose one field the knowledge side lacks is the revision pin (the field table) — a question #275 owns for every edge, not a reason for a second entity — and whose readers are never called (*Context*). And #277's reason to decide now cuts this way: no edge points at a spec id yet, so this is the cheap moment to keep one from ever doing so. |
| **Retire the two operations now by reinterpreting them under `theurian.dev/v1`** — `registerSpecification` read as `addAlias` from the spec id to the item, `supersedeSpecification` as a `supersedes` relation | Checked against source; it fails four ways. **(a)** The published v1 schema admits both as their own shapes (`$defs/opRegisterSpecification`, `$defs/opSupersedeSpecification`) and the loader parses them into their own operation classes (`RegisterSpecification`, `SupersedeSpecification`), so the reinterpretation changes what v1 means with no version signal. **(b)** Identical v1 documents would yield different canonical states on builds either side of the change. `MIGRATION_ENGINE_VERSION` (`domain/migration.py`) is hashed into the state hash "so an engine change invalidates cached state instead of silently reinterpreting it (ADR-0007)"; it keeps a cache from being trusted across the change, and does not tell a reader of the document which meaning it carries. Saying that a format changed is `apiVersion`'s job. **(c)** The operations do not behave like their proposed readings. The alias collision guard in `application/migration_alias_guards.py` reads `addAlias` and `removeAlias` and never `registerSpecification`, so committed documents could meet a refusal they were validated without; and `supersedeSpecification` is an `UPDATE` of one `specifications` row — nothing when no row matches — where `addRelation` is an `INSERT OR IGNORE` into `knowledge_relations`, so replay and idempotency differ. **(d)** An alias from the spec id to the governing item would make the specification that item, which it is not: the document it names is a different file (*Context*). |
| **Defer this decision until #274 is accepted, and decide both together** | The questions separate, and only one of them blocks Phase C. The id space (decision 2) depends on nothing #274 decides, and the population slice needs it before its first edge; what depends on #274 is how the entity leaves (decisions 4 and 5). Deferring would leave that slice to choose an id space by default. |

## Compliance

**This ADR ships no behaviour.** Its enforcement is a claims pin over the
repository facts it states, plus the obligations below.

Landing with this pull request:

- **`packages/theurian-core/tests/unit/test_adr_0038_claims.py`, the claims
  pin.** It is owed both directions for each fact this record states about the
  codebase: a prose side that reddens when this record drifts back from what it
  says, and a fact side derived from live source that reddens when the codebase
  moves and this record must move with it — a call of a specification reader
  (which is also how a breach of decision 3 shows), a `specification` member in
  `KnowledgeKind`, a third compiled `apiVersion` comparison. Its reach is stated
  in the module docstring of `packages/theurian-core/tests/adr_0038_support.py`,
  which holds the readers it shares with its `test_adr_0038_*.py` siblings.

Rests on enforcement that already holds:

- **The one-hop visibility gate.** `mcp/tools.py`'s `_relation_is_visible`
  reads both endpoints of a `KnowledgeRelation`, each by its literal id through
  `get_item_exact_metadata` (*Positive*, first item). No traceability read path
  exists for it to gate — `knowledge.trace` is not registered,
  `system.capabilities` publishes `traceability: false`, and `TraceNode.node_id`
  is a free string — so a gate over specification endpoints is owed (item 3).
  *Amended in Amendment 6 (#1034):* `knowledge.trace` is registered and
  `traceability` reads `true`; Amendment 6 says what that read path gates.
- **The alias collision guard** (`application/migration_alias_guards.py`, T-21's
  write side): `refuse_alias_item_id_collision` refuses an `addAlias` key equal
  to the id of a live, non-deprecated item. It takes alias keys from `addAlias`
  and `removeAlias` alone, so a spec id reaches it only as an `addAlias`
  (item 2).

Still owed, with the issue or slice that will satisfy it:

1. **[#274](https://github.com/theurian/theurian/issues/274)'s policy, accepted
   before any code of the fold lands** (decision 4): whether a `kind` member is
   additive, how an operation leaves the closed set, and how a committed v1
   document that names a retired operation is read.
2. **[#841](https://github.com/theurian/theurian/issues/841), the retirement
   slice, after #274.** Add `KnowledgeKind.SPECIFICATION` and its `$defs/kind`
   member; enter each specification document as its own item and its link as a
   relation (decision 1); remove `registerSpecification` and
   `supersedeSpecification` from `OperationKind`, the migration schema, the
   loader and `V1_OPERATION_KINDS`; remove the entity, the `specifications`
   table (a DDL change, so a `SCHEMA_VERSION` bump), `SpecId`,
   `SpecificationStatus` and their store and port methods — but not
   `TraceNode`, `TraceabilityEdge`, `TraceabilityRule` or `TraceabilityPolicy`,
   which stay in `domain/specification.py`; decide the `SpecificationStatus`
   correspondence (*Negative*); move `SpecificationProvider.discover`'s return
   type; amend ADR-0005's operation list and ADR-0032 decision 3's v1 set;
   author any spec-id alias it produces as an `addAlias`, since an alias from
   any other producer reaches `refuse_alias_item_id_collision` only once
   `_final_alias_targets` is extended to read it (T-21); and move every
   committed document and fixture that names either operation
   (`git grep -l -E 'registerSpecification|supersedeSpecification'`), the
   sample project's migration among them.
3. **[#275](https://github.com/theurian/theurian/issues/275)'s edge
   representation**: how a `SPECIFICATION`-typed `TraceNode` carries its
   knowledge item id (decision 2); whether an edge or relation carries the
   revision pin the fold will drop; and the per-hop gate, which does not exist
   yet.
   It owes T-21's corrected form and T-26's body-free read — each hop endpoint
   read through `get_item_exact_metadata` or an equivalent that neither
   resolves an alias nor reads the body, never the joined `get_item_exact` —
   and the further properties *Positive* lists; Phase C's Security row puts the
   two-corpora equality test for trace responses in the same change.
   *Amended in Amendment 1 (ADR-0040):* decided there; #1034 builds it.
   *Amended 2026-12-16 (#1034):* the per-hop gate is built, by #1131, #1136
   and #1140, and recorded as discharged, with the tests that hold it, in
   [ADR-0040](0040-traceability-representation-and-edge-sources.md)
   *Compliance* item 2.
4. **[#834](https://github.com/theurian/theurian/issues/834)'s resolution of
   `KnowledgeRevision.structured`.** Owed under either alternative, since
   neither side persists a parsed payload (*Context*), and due before anything
   reads a specification's parsed form, as
   [`traceability.md`](../architecture/traceability.md)'s `spec.getCoverage`
   would. This ADR does not choose between the closure options #834 records.
   The `structured` half of roadmap §4 item 1's recommendation is owed to #834,
   not shipped.

## Amendment 1 — decision 2's resolution at population, narrowed for the `Refs:` trailer (2026-10-28, ADR-0040, PR #1036)

> **This is an append-only amendment**, and the amendment above *Context*, by
> ADR-0039, is unchanged. Decision 2 says a spec id an edge source names "must
> be resolved to its knowledge item id when the edge is populated
> (reachability), never inside a hop's authority read (T-21)". [ADR-0040](0040-traceability-representation-and-edge-sources.md)
> decision 3 narrows it for the source decision 2's example draws, a `Refs:`
> commit trailer: the trailer names the item id itself, so nothing is resolved
> at population, and `Refs: spec.order-cancellation` names the item id
> `spec.order-cancellation`. Its endpoint is a `KNOWLEDGE` node whatever the
> item's `kind` (ADR-0040 decision 1), so decision 2's rule for a
> `SPECIFICATION`-typed node stands for the first source that writes one.
>
> *Compliance*, Still owed item 3, is decided by ADR-0040 — the endpoint's id
> (its decisions 1 and 3), the revision pin, which an edge does not carry (its
> decision 4 and *Neutral*), and the per-hop gate (its decision 6) — and
> [#1034](https://github.com/theurian/theurian/issues/1034) builds it.

## Amendment 2 — INV-6 has its caller (2026-11-05, ADR-0040, PR #1059)

> **This is an append-only amendment.** The field table's `superseded_by` row
> says "`KnowledgeRelation.must_be_acyclic` has no caller in
> `packages/theurian-core/src`; apply-time enforcement is Phase C's Schema
> row", which was true when measured and is not now.
> [ADR-0040](0040-traceability-representation-and-edge-sources.md) decision 5
> is that enforcement, and
> [#1033](https://github.com/theurian/theurian/issues/1033) builds it: the guard
> in `application/migration_relation_guards.py` calls it from
> `MigrationEngine.apply` on every apply, over every relation row of the
> project, so a `supersedes` cycle between specification items is refused with
> `RelationCycleError`.

## Amendment 3 — the edge port has an implementation and still no caller (2026-11-09, ADR-0040, #1033)

> **This is an append-only amendment.** *Context* says
> `CanonicalStore.add_traceability_edge` and `list_traceability_edges` are
> declared on the port "with no implementation and no caller". "No
> implementation" was true when measured and is not now:
> [#1033](https://github.com/theurian/theurian/issues/1033) implements both on
> SQLite, as `SqliteWriter.add_traceability_edge` and
> `SqliteCanonicalStore.list_traceability_edges` in
> `infrastructure/sqlite/store.py`, carrying the `source_commit` and the
> `RelationType` that
> [ADR-0040](0040-traceability-representation-and-edge-sources.md) decision 4
> adds. "No caller" still holds, and so does "No edge exists yet": nothing
> under `packages/theurian-core/src` calls either method yet.
> `test_the_traceability_edge_methods_are_defined_on_the_port_and_store_and_only_tested`
> holds both halves over every tracked Python file outside ADR-0038's own pins:
> each method is defined in the port and in `store.py` only, and no file but
> `packages/theurian-core/tests/integration/test_canonical_store.py` spells
> either one as an attribute, a bare name or a whole string constant.

## Amendment 4 — edges exist, and the port's two methods still have no caller (2026-11-24, ADR-0040, #1033)

> **This is an append-only amendment.** Amendment 3 says "No edge exists yet"
> still holds, as *Context* does, and *Neutral* says `UNPOPULATED_TABLES`
> excludes `traceability_edges`. Both were true when measured and are not now.
> Since [#1097](https://github.com/theurian/theurian/pull/1097) every
> `migrate apply` writes the project's edges through
> `SqliteWriter.replace_traceability_edges`, called from
> `cli/migration_pipeline.py` with `record_walk` and
> `count_edges_naming_no_item`, and `UNPOPULATED_TABLES` is empty. None of the
> three is on the port, so "No caller" still holds for `add_traceability_edge`
> and `list_traceability_edges`. Amendment 3's pin, renamed in #1097, is
> `test_the_traceability_edge_methods_are_referenced_by_the_collector_and_tests_alone`:
> it holds the same two sets for the port's methods, and admits
> `cli/migration_pipeline.py` and one named test file for each new one.
>
> *Amended 2026-12-02:* "every `migrate apply` writes the project's edges"
> excepts an apply that keeps a concurrent apply's walk
> ([ADR-0040](0040-traceability-representation-and-edge-sources.md), "Amended
> 2026-12-02", item 1).
>
> *Amended in Amendment 6 (#1034):* `list_traceability_edges` has a caller;
> Amendment 6 gives it.

## Amendment 5 — the gate withholds an endpoint with no current revision (2026-12-04, #1034)

> **This is an append-only amendment.** *Positive* lists the existing gate's
> properties a hop read must keep: two read properties, then "both endpoints
> judged on status and sensitivity (`may_surface`, `may_disclose`), with no
> direction inference; a missing endpoint withheld; and the read scoped to the
> project". That list was complete when written and is not now. Since
> [#1034](https://github.com/theurian/theurian/issues/1034), `_gated_endpoint`
> in `mcp/tools.py`, which `_relation_is_visible` asks about both endpoints of a
> relation, withholds an endpoint whose row has no current revision exactly as
> it withholds a missing one. The list gains that property: **an endpoint with
> no current revision is withheld, as a missing one is.** The read stays
> body-free: `current_revision_id` is a column of the row
> `get_item_exact_metadata` returns.
>
> **Why.** An item exists before its first revision is upserted, and
> `createItem` followed by `restoreItem` leaves one `approved` with no
> revision. `knowledge.get` refused that item's own id as not present, yet
> published a relation to it, with the relation's `note`, on a visible item's
> response. A far end with no revision has nothing a reader can open, and one
> predicate, both filters cleared and a current revision, now holds wherever an
> endpoint is judged: the serve gate, the index build's relation-note scan
> (`visible` in `application/index_builder.py`), and the OKF export (`exported`
> in `application/okf_export.py`), which already judged it. PR
> [#524](https://github.com/theurian/theurian/pull/524) recorded the wider set
> as the build's because serve published an edge to such an item, and PR
> [#809](https://github.com/theurian/theurian/pull/809) called it correct for
> the build and for serve for the same reason. That was alignment with serve,
> not a finding that such an item can be opened, and alignment holds under the
> narrower predicate.
>
> `test_get_publishes_no_relation_to_a_revisionless_item`
> (`packages/theurian-core/tests/integration/test_revisionless_endpoint.py`)
> asks `knowledge.get` for one item in two corpora that differ only in whether
> the far end of one of its relations has a row, approved with no revision, and
> holds that `relations` names only the item's other, revisioned peer and that
> the two responses are the same text. In the same file,
> `test_the_endpoint_gate_withholds_a_row_with_no_current_revision` calls
> `_gated_endpoint` with every sensitivity, parametrised over
> `include_unapproved=True` and `include_unapproved=False`, and holds that it returns nothing for that row and the row for the peer.

## Amendment 6 — `knowledge.trace` is registered (2026-12-08, #1034)

> **This is an append-only amendment.** *Compliance* says "No traceability
> read path exists for it to gate — `knowledge.trace` is not registered,
> `system.capabilities` publishes `traceability: false`, and `TraceNode.node_id`
> is a free string". The first two clauses were true when measured and are not
> now: #1034 registers `knowledge.trace`, and `system.capabilities` publishes
> `traceability: true`. The third still holds.
> `test_the_one_traceability_tool_is_knowledge_trace_and_capabilities_publish_it_true`
> (`test_adr_0038_model.py`, formerly
> `test_no_traceability_tool_is_registered_and_capabilities_publish_it_false`)
> reads `mcp/tools.py` and asserts that the one registered tool name containing
> `trace` is `knowledge.trace` and that `system.capabilities` writes
> `traceability` as `True`.
>
> What that read path gates: every `KNOWLEDGE`-typed endpoint of a hop, and a
> `knowledge` start, is read by `_gated_endpoint` as the row its id literally
> names, through `get_item_exact_metadata`, and judged as *Positive* lists. A
> specification item, being a knowledge item (decision 1), is gated like any
> other. A `SPECIFICATION`-typed `TraceNode` is not judged: the walk gates only
> `KNOWLEDGE` endpoints, and walks an edge only when at least one end is one
> (`_Walk._edge_passes`, `mcp/trace.py`). No source in this build writes a
> `SPECIFICATION` node: `git grep -n -E 'TraceabilityEdge\(' -- packages/theurian-core/src`
> prints two construction sites, the store's row decoder and the `Refs:`
> trailer's `_edge` (`domain/refs_trailer.py`), which writes a `CODE` source and
> a `KNOWLEDGE` target. So decision 2's rule for such a node stands for the
> first source that writes one, as Amendment 1 says.
>
> Amendment 4 says "No caller" still holds for `add_traceability_edge` and
> `list_traceability_edges`. For `list_traceability_edges` it has not held
> since `d162aead`, the merge of the traversal engine in #1136:
> `_Walk._edges_at` in `mcp/trace.py` calls it, and `knowledge.trace` now
> reaches that call. `add_traceability_edge` still has no caller under
> `packages/theurian-core/src`. Amendment 4's pin is now
> `test_the_traceability_edge_methods_are_referenced_by_the_collector_trace_and_tests_alone`
> (`test_adr_0038_populations.py`). It holds that the files referencing
> `list_traceability_edges`, apart from the port and the store that define it,
> are `mcp/trace.py` and three named test files, and that those referencing
> `add_traceability_edge` are test files alone.
> *Amended 2026-12-16 (#1034):* true when written, and not now. #1155 added a
> test file to each set, and #1154 added
> `tools/measure/trace_two_corpora_timing.py`, which is not a test file, to
> both. The pin's `expected` dict is the record of the two sets, not this
> sentence; under `packages/theurian-core/src` they still hold `mcp/trace.py`
> alone for `list_traceability_edges` and no file for `add_traceability_edge`.
>
> This amendment does not move *Compliance*, *Still owed* item 3, whose
> per-hop gate is the one above. Recording it as landed, with the tests that
> hold it, is ADR-0040's *Compliance* for #1034, which this change does not
> edit.
