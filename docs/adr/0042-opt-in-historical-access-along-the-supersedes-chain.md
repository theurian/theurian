# ADR-0042: Opt-in historical access along the supersedes chain, declared by an explicit, reviewed write

- Status: accepted
- Date: 2026-12-20
- Deciders: Theurian maintainers
- Requirements: FR-K3, FR-K10, SEC-11, SEC-13, SEC-15
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 2 — historical
  disclosure of `superseded` and `deprecated`
  ([#273](https://github.com/theurian/theurian/issues/273))
- Situates against [ADR-0041](0041-the-status-transition-graph-enforced-at-apply.md)
  (`rejected` is terminal), [ADR-0039](0039-closed-set-extension-compatibility.md)
  (how a closed set changes; this answers its *Compliance* item 6) and
  [ADR-0024](0024-a-purge-is-a-build.md) decision 5 (the in-place status change)

**This ADR records a decision and ships no code.** Its implementation is three
slices of the Phase D plan: D2b, the equality battery *Compliance* specifies,
written RED first; D2c, the field, the predicate and the opt-in; and D2d, the
evolution-query benchmark.

**Source facts were read at `origin/main` `724c2e7a`.** Source paths are
relative to `packages/theurian-core/src/theurian/`; paths beginning `docs/`,
`schemas/`, `packages/`, `tests/`, `tools/` or `examples/`, and `SECURITY.md`,
are from the repository root.

## Context

### The threat framing

#273 sets it, and this record adopts it verbatim: "**design on the assumption
that superseded bodies contain secrets** — T-15 records supersede-or-retire as
*the* procedure for removing a secret that got in, so that is where removed
secrets collect by design, and T-17 records that performing that remediation is
what re-opened a read-back channel. Supersede-time disclosability metadata is
mandatory, not contingent."

The landed-secret remedy (`application/index_secret_scan.py:90-104`) names the
ways out: a new `upsertRevision` for a finding in a body, a title or an anchor;
`removeRelation` for one in a relation note; and "retiring the item with
`deprecateItem` withholds all of them". It is printed only beside findings of
`index build`'s scan (`:184-185`; `cli/index_commands.py:315-319`).

### What the code does

- **One gate.** `SURFACEABLE_STATUSES` is `{approved, draft, proposed}`
  (`domain/enums.py:213`), and `may_surface` returns `False` outside it before
  it reads `include_unapproved` (`:281`), so no flag reaches `deprecated`,
  `superseded` or `rejected`. It is called from the ten functions
  `STATUS_GATE_CALL_SITES` enumerates
  (`packages/theurian-core/tests/unit/test_gate_call_sites.py:239`), five of
  them writers: the index builder, the withdrawal purge, the OKF export, the
  accept floor and the permissive-move report. Four functions read the set
  directly, outside `may_surface`; #1266 (`724c2e7a`) classified them as
  `SURFACEABLE_DIRECT_READERS` (`:647`), and one,
  `record_expected_surfaceable_count`, persists
  `project_integrity.expected_surfaceable_count`.
- **How history is written.** `deprecateItem` writes `deprecated` and, with
  `supersededBy: B`, a `supersedes` relation from B to the item, its `reason` as
  the note (`application/migration_engine.py:516-531`). No code path names the
  other two retired statuses:
  `git grep -n -P 'KnowledgeStatus\.(SUPERSEDED|REJECTED)' 724c2e7a -- packages/theurian-core/src`
  prints nothing. An item becomes `superseded` only through an `upsertRevision`
  that declares it so, by either route. One re-declares the current revision in
  place, the same revision id with only `status` changed
  (`application/migration_body_guards.py:102-106`, ADR-0024 decision 5). The
  other lands a new revision:
  `tests/fixtures/eval/migrations/01M9EV0000000000000000M027-supersede-session-token-ttl-v1.yaml`
  writes a new `revisionId` with `expectedRevision` and `status: superseded`,
  then an `addRelation` `supersedes`, as M028 and M036 do. `addRelation` writes
  any relation, `supersedes` included, reading neither endpoint's status
  (`migration_engine.py:537-547`; `infrastructure/sqlite/store.py:1400-1412`).
- **No date marks a retirement.** `_set_status` writes the status and nothing
  else (`migration_engine.py:721-734`), and the `supersedes` relation's
  `created_at` is the applying process's clock (`:528`): when this clone applied
  the migration, not when it was written. A revision's `created_at` is its
  migration's `createdAt` (`:677`), which every document carries.
- **What the two secret-scan controls read.** `propose accept` scans every body
  it would land and the document's author-written fields (T-15; landed by #336), and a
  `deprecateItem` lands no body. A migration written into
  `.theurian/migrations/` by hand never passes `accept`, and `index build` scans
  only what it indexes, so no retired body is scanned (`SECURITY.md:516-528`).
- **The format.** `opDeprecateItem` is `{op, itemId, reason?, supersededBy?}`,
  with no `expectedRevision`, requires `op` and `itemId`, and is
  `additionalProperties: false`
  (`schemas/migrations/migration.schema.json:242-252`); so is
  `opUpsertRevision` (`:221-224`). A property neither lists is refused whole.
  Calling `validate_migration_document` on the sample project's
  `01K1DEFABC01234567890ABCDE-add-order-cancellation.yaml` with
  `historyDisclosure: disclosable` added to an appended `deprecateItem` gives
  `invalid migration at operations/5: does not satisfy 'oneOf' (expected […] (524 characters in all)); the value there is {…}`:
  the property appears only inside the echoed operation, unmarked, and nothing
  says why it failed. The same document without the property validates. The
  loader's own refusal opens `<file> is invalid at operations/<N>:` instead
  (`infrastructure/filesystem/migration_loader.py:1609`). The elided branch
  list is 524 characters in all; the whole message's length depends on the
  operation it echoes.
- **Replay order differs between clones.** `plan` applies the migrations a
  clone has not recorded after the ones it has (`migration_engine.py:407-422`),
  while a fresh clone, which has recorded nothing, applies the whole set in
  replay order.

  > **Amended at acceptance, 2026-12-21
  > ([#273](https://github.com/theurian/theurian/issues/273)).** The bullet
  > above is false, and a measurement refuted it: replay order does not differ
  > between clones. Source read at `ef0b9102`:
  >
  > - The state database is keyed on the set's hash. `compute_state_hash`
  >   (`domain/state.py:89`) is a sha256 over the set's sorted migration ids
  >   and checksums, its content checksums, and the schema and engine
  >   versions; `resolve_state_hash` (`application/project_service.py:2584`)
  >   computes it for the loaded set, and `database_for` (`:2111`) names the
  >   database file after it.
  > - `engine.apply` has one caller, `cli/migration_pipeline.py:188`:
  >   `git grep -n -P '\.apply\(' ef0b9102 -- packages/theurian-core/src`
  >   prints that line alone, and the same key prints `engine.apply(`,
  >   `plant.apply(` and bare `.apply(` calls under
  >   `packages/theurian-core/tests`.
  > - So a set changed at any migration id names a different database, one
  >   only that set is applied into, and a new one receives the whole set in
  >   the set's one application order: `dependsOn` first, the migration id as
  >   the tie-break (`domain/migration.py:426`). `plan`'s branch that applies
  >   unrecorded migrations after recorded ones meets only a same-set resume,
  >   a re-apply into the database that set already built.
  >
  > Measured by a scratch probe kept outside this repository, first run on the
  > branch of [PR #1287](https://github.com/theurian/theurian/pull/1287) and
  > re-run at `ef0b9102`. Migration 1 approves an item, migration 3 deprecates
  > it and migration 2 restores it; an existing clone applies 1 and 3, then
  > receives 2. Its second `migrate apply` reported `databaseCreated: true`
  > and applied all three in id order. A fresh clone given all three reported
  > the same `stateHash` as that apply, and both clones ended with the item
  > `deprecated`. Decision 3.2 gave this bullet as its reason, and its
  > amendment re-grounds the requirement.
  >
  > The probe itself stays outside this repository, but its recipe is in it as
  > `packages/theurian-core/tests/integration/test_history_replay_order.py::test_an_existing_clone_given_an_earlier_id_replays_the_set_as_a_fresh_clone_does`,
  > which asserts each of those results.

- **No opt-in exists.** `git grep -n includeSuperseded 724c2e7a` prints three
  lines, `docs/roadmap.md:513`, `:517` and `:887`, and none under
  `packages/theurian-core/src` or `schemas/`.
- **The shipped trace walks no chain.** Addendum 1 B of the Phase D scoping
  census (`lane-records/phase-d/census-phase-d-2026-12-19.md`, kept outside
  this repository) measured it at `e11ece59`
  (`git diff --stat e11ece59 724c2e7a -- packages/theurian-core/src schemas`
  prints nothing). The re-check: three approved items, then A deprecated with
  `supersededBy` B, then B with `supersededBy` C; a trace from C at `depth=4`,
  `direction=both`, with `edgeType` unset, `supersedes` or `superseded_by`,
  returned `nodes=[arch.c]`, `edges=[]`, `relations=[]`, and from A or B the
  absent-id refusal. An `edgeType` filter of one relation type and `depth` 1 to
  4 exist (`schemas/mcp/knowledge-trace-input.schema.json`).

## Decision

### 1. Mechanism: a separate history predicate

- **`SURFACEABLE_STATUSES` and `may_surface` do not change, nor do the ten call
  sites' calls or the four direct readers.** A new predicate, the *history
  predicate*, is consulted by two paths alone: `knowledge.get` and
  `knowledge.trace` when the caller passes `includeSuperseded: true`, and there
  only for an endpoint of a `supersedes` relation (decision 2).
  `knowledge.search` gains no parameter and never consults it.
- **"Unchanged by construction" names a structure, not a result.** D2c's diff
  edits none of those definitions or calls. The tests that already pass hold
  less: the set's membership, `may_surface`'s verdict, and which functions call
  it or read the set (*Compliance*), so an edit inside a listed function passes
  them. What the structure is meant to buy — a default response, a `search`
  response, an index, an export and an `expected_surfaceable_count` that no
  declaration moves — D2b checks 1 and 7 measure, and D2c owes a pin over the
  gated call expressions.
- **This departs from `docs/roadmap.md:886`**, which called the disclosure
  change "a change to the semantics of `SURFACEABLE_STATUSES` and
  `may_surface`". This pull request amends that row. The rejected reading is
  alternative (a).

### 2. Reach

1. **The predicate admits two statuses, `deprecated` and `superseded`**, and
   only on a row with a current revision, a live declaration (decision 3) and a
   sensitivity the caller's grant permits (decision 5). It is keyed on status,
   so it admits no `rejected` row whatever chain that row sits in (D2b row d).
   Chain membership could not carry that: an item can join a chain while
   `approved` and then be re-declared `rejected` in place (ADR-0024 decision 5),
   a move *into* `rejected`, and `addRelation` writes a `supersedes` relation to
   any item. ADR-0041 is cited for one rule alone: once D1b enforces it, no move
   leaves `rejected`, so a `rejected` item never becomes `deprecated` or
   `superseded` and never takes a declaration.
2. **Chain-only.** B *succeeds* A when a `supersedes` relation runs from B to A,
   stored either way. A history row is reachable when a path of successor steps
   leads from it to a *head*, an item the call's existing gate admits, through
   rows the history predicate admits (D2b row c). A history row counts as a
   visible endpoint for a `supersedes` relation alone; every other relation and
   every recorded traceability edge touching it stays withheld, as today (D2b
   row i).
3. **A bare retirement stays unreachable** (D2b row b). A declared row with no
   successor has no path. That is T-15's retire remedy, and #273's framing keeps
   it closed.
4. **Bounded.** The walk toward a head stops at a limit D2c records, as
   `MAX_NODES` bounds a trace (`mcp/trace.py:32`), and terminates on a cycle,
   which a state built before INV-6's enforcement may hold. The limit counts
   path steps through admitted rows only, never the withheld rows read on the
   way, so where it stops depends on nothing the caller may not read (D2b rows j
   and k). The withheld rows a walk reads are bounded by the relations of the
   rows it visits, which authors set and no caller can grow (D2b check 6). A row
   whose head lies past the limit answers as absent.
5. **Current revisions only.** `knowledge.get` serves an item's current revision
   and `knowledge.trace` serves no body, so a non-current revision, where T-15's
   redaction remedy leaves a removed secret, is reached by no path, the opt-in
   included (D2b row h). A later write can make an older revision current again
   by naming it, since the store admits re-appending an identical revision
   (`infrastructure/sqlite/store.py:1180-1200`); it is then the current body
   under the ordinary rules, and as a revision write it ends any declaration it
   does not carry.

### 3. The declaration

1. **`deprecateItem` and `upsertRevision` each gain one optional field,
   `historyDisclosure`, whose only value is `disclosable`.** Absence means not
   disclosable. Any such write that lands `deprecated` or `superseded` and
   carries it declares, a self-transition included: a new migration whose one
   `deprecateItem` carries it over an item already `deprecated` declares that
   item's landed history (D2b check 8). On `deprecateItem` it covers the body
   current when it applies; on `upsertRevision`, the body that write lands.
   Beside any other status it is inert: the item reaches `deprecated` or
   `superseded` only through a later status or revision write, which ends it.
2. **A declaring `deprecateItem` names the revision it covers.** D2c requires
   `expectedRevision` on any `deprecateItem` that carries the field, and refuses
   a mismatch as `upsertRevision` does (`RevisionConflictError`,
   `application/migration_engine.py:719`). Without it, the replay-order
   difference in *Context* lets a declaration cover a revision that neither the
   consenting reviewer nor the accept scan saw: an existing clone applies a
   newly merged declaration after a revision it already holds, while a fresh
   clone may apply the declaration first and the revision write then ends it.
   With it, the first refuses and the second ends the declaration, so both
   clones agree that nothing is disclosable (D2b row g). An `upsertRevision`
   already names the revision it replaces, and its declaration covers the body
   it lands.

   > **Amended at acceptance, 2026-12-21
   > ([#273](https://github.com/theurian/theurian/issues/273)).** The reason
   > above rests on *Context*'s replay-order bullet, which its amendment
   > records as false: every clone replays a set in one order, so no two
   > clones disagree. The requirement stands; its reason is the ordering shape
   > alone. Absent a `dependsOn` between them, a revision write whose
   > migration id sorts before the declaration's, but which merges after it,
   > replays before the declaration on every clone. The declaration then
   > covers that write's body, which the consenting reviewer never saw. With
   > `expectedRevision` naming the revision the reviewer saw, that replay
   > refuses with `RevisionConflictError`, as a mismatched `upsertRevision`
   > does. The check is D2c's to build (*Compliance* item 3): today
   > `opDeprecateItem` takes no `expectedRevision` (*Context*). A revision
   > write whose id sorts after the declaration's ends it on every clone
   > (decision 3.3).

3. **It lives until the item's next status or revision write**, by whichever
   operation: a `deprecateItem` or `upsertRevision` without it, a `restoreItem`,
   or an in-place re-declaration without it. A later write that carries it
   renews it, covering that write's body and dated by that write's migration
   (decision 4). A `deprecateItem` without the field withdraws it: the remedy
   when a declared body turns out to hold a secret (D2b rows g and h, check 8).
4. **A write that is neither leaves it standing, by design** (D2b check 8). A
   `changeSensitivity` lowering widens who may read the row, as it would for an
   approved item, since the read-time ceiling applies to history as to current
   content (decision 5). An `addRelation` that puts a declared row on a chain to
   a head makes it reachable: the declaration consents to the body, and
   reachability is the chain's. A `removeRelation` can cut that chain and make
   it unreachable. An `addAlias` gives `knowledge.get` another id that resolves
   to it (decision 5). A re-added relation's note is scanned at its own
   `accept`, since `note` is one of the author-written fields `accept` scans
   (`application/proposal_service.py:4459-4471`). These are examples, not a
   closed list: any operation that writes neither status nor revision leaves a
   declaration standing.
5. **Landed history stays closed until an explicit, reviewed write declares
   it.** Every `deprecateItem` and `upsertRevision` already in a migration set
   omits the field, so D2c alone makes no landed history readable (D2b row a),
   and a state built before D2c records no declaration. The dogfood corpus holds
   no retirement at all:
   `git grep -n -P 'status: (?!approved)|op: (deprecateItem|restoreItem)' 724c2e7a -- .theurian/migrations`
   prints nothing.
6. **No drafting tool adds it of its own accord.** Every drafting entry point
   reaches `ProposalService.draft` or `draft_from_document`:
   `cli/propose_commands.py:848`, `mcp/tools.py:3592` (`knowledge.proposeChange`)
   and `:3637` (`knowledge.generateMigrationDraft`),
   `application/candidate_generation.py:237`, and `application/okf_import.py:780`
   and `:853`
   (`git grep -n -E '\.draft\(|\.draft_from_document\(' -- packages/theurian-core/src`).
   D2c pins `draft`, whose `upsertRevision` is written at `status: approved`
   (`application/proposal_service.py:5184-5207`), never to emit the field, and
   `draft_from_document` to emit it only where its caller's document carries
   it. Drafters emit documents, not domain objects, so a declaration exists
   only if a document carries it.
7. **The declared content is scanned at both of SEC-11's controls.** At
   consent, `propose accept` scans the body, title and source anchors of every
   item a declaring operation covers, and the note of every `supersedes`
   relation that item has at accept, in either direction, although a
   `deprecateItem` lands no body. At build, the scan `index build` runs extends
   its population to the history rows reachable from every surfaceable head —
   declared and in ceiling, by the history predicate, whatever the build's own
   flavor, since the default build indexes no unapproved head
   (`cli/index_commands.py:118-124`) — and to the notes published beside them.
   Its findings count reaches only `index build`'s own report
   (`cli/index_commands.py:315-319`) and `theurian doctor`
   (`cli/setup_commands.py:415`), never an MCP response (D2b check 9). The
   second control reaches hand-written migrations, which never pass `accept`.
8. **"Mandatory, not contingent" is held by the predicate, not the schema.** No
   row is served as history without the declaration, which is the author's
   explicit act in an explicit, reviewed write. A *required* field would refuse
   every landed retirement when a fresh clone replays it (FR-K4, FR-K5).
9. **Additive: no `apiVersion` or `protocolVersion` bump.** ADR-0039's matrix
   has no row for a new optional field on an existing operation, so the ground
   is stated here, for the field and for `expectedRevision` on `deprecateItem`
   alike, and for `apiVersion` it is the fail-closed ground alone. A Core
   without them refuses at schema validation every document that uses one
   (*Context*), and `load_migrations` stops at the first document it refuses
   (`infrastructure/filesystem/migration_loader.py:1293-1295`), so such a Core
   replays none of the set: a downgrade makes the whole migration set
   unreplayable, not just the field unread. That refusal is today's `oneOf`
   message (*Context*), which marks neither the property nor the reason. A
   refusal naming both — an unknown property on a known operation, an extension
   of [#849](https://github.com/theurian/theurian/issues/849)'s scope, which
   covers closed-set values — is a precondition of D2c beside D1b; the
   orchestrator records it on #849. For `protocolVersion`, ADR-0039 decision
   9's test: no schema outside the migration format closes a value set to
   `{disclosable}`, and the labels (decision 4) do not publish it. No document
   that omits the field changes meaning, since every Core before D2c reads
   every retirement as undeclared, so ADR-0039 decision 6's meaning-change path
   is not invoked. The value set feeds a gate, as `status` and `sensitivity` do,
   so a later change to its members takes ADR-0039 decision 8's route: its own
   ADR, written first.

   > **Amended, 2026-12-24 ([#849](https://github.com/theurian/theurian/issues/849)).**
   > The refusal precondition above is discharged by #849 in PR #1325. A
   > migration operation that fails its schema is now refused with the error
   > of the branch its `op` selects, so "today's `oneOf` message" no longer
   > holds. Measured on 2026-12-24, for `historyDisclosure` on a
   > `deprecateItem`: `<file> is invalid at operations/5: has the unexpected
   > property 'historyDisclosure'; this build's 'deprecateItem' does not know
   > it; a newer Theurian Core may define it`.

### 4. Labels

Every history row a response carries is labelled with its status, its successor
and its dates. That is the Phase D exit criterion: "An evolution-shaped query is
answerable from the supersedes chain with dates" (`docs/roadmap.md:892`).

- **Status:** the item's, `deprecated` or `superseded`.
- **Successor:** each item that succeeds it and that the call admits.
- **Dates:** its revision's `createdAt`, which `knowledge.get` already publishes
  as `freshness.revisionCreatedAt` (`mcp/results.py:99`), and the `createdAt` of
  the migration whose write made the live declaration, which D2c records with
  it; a renewal re-dates it (decision 3). Both come from migration documents.
  The `supersedes` relation's `created_at` is not published: it records when a
  clone applied the set (*Context*).

`status` is published as a string, never in a closing construct:
`knowledge-trace-response.schema.json` publishes no vocabulary as an `enum`, and
no schema under `schemas/` describes `knowledge.get`'s response. The `status`
enum of `retrieval-result.schema.json` and the `itemsByStatus` keys are
`search`'s and `knowledge.status`'s, which do not move (decision 1; D2b check
7), so a history result from `knowledge.get` does not conform to
`retrieval-result.schema.json`, as D2c's documentation says. This answers
ADR-0039's *Compliance* item 6: no `protocolVersion` bump; `includeSuperseded`
is an optional input field, additive under `docs/protocol/mcp-tools.md:1179-1180`.

### 5. Composition

1. **The sensitivity ceiling applies to history exactly as it applies to current
   content.** The predicate calls `may_disclose` against the grant's set, as
   `_readable_row` does (`mcp/tools.py:1186`), and an above-ceiling history row
   answers as an absent id. This is an invariant; D2b check 2, row f, holds it.
2. **`includeUnapproved` admits no row the history predicate has not admitted;
   it changes only which rows are heads** (D2b checks 1 and 2 run it both ways).
   `knowledge.get` judges the head under the caller's value, and
   `knowledge.trace`, which takes no `includeUnapproved`, builds its gates with
   `include_unapproved=False` (`mcp/tools.py:1283`, `:1293`).
3. **Aliases.** `knowledge.get` resolves its start's alias as it does today;
   every hop reads the row its id literally names, as `_gated_endpoint` does
   (T-21).

### 6. The D2b battery's specification

*Compliance* item 1: the corpus pair, the calls, the checks and the families.

### 7. What the threat model requires of the opt-in channel

| Entry | Grade | What it requires here | Held by |
| :-- | :-- | :-- | :-- |
| T-15 | High | Removed secrets collect in retired bodies and beside them, in titles, source anchors and relation notes. Nothing is served without a declaration, a non-current revision is never served, and a declaration can be withdrawn (decisions 2 and 3). Every declared body, title, anchor and `supersedes` note is scanned at `accept` and at `index build` (decision 3). `LANDED_SECRET_REMEDY`'s "retiring the item with `deprecateItem` withholds all of them" holds only without the field, and D2c amends it | D2b checks 1–3 and 9; D2c |
| T-17 | Critical | No value either tool publishes on the opt-in path is computed over a row the caller may not read, the walk limit included, and `search` reaches no history | D2b checks 1, 2, 5 and 7 |
| T-17a | High | Its class is *the index still holds the withdrawn rows*. The opt-in reads no index, and the builder and the withdrawal purge keep their `may_surface` calls, so no index holds a history row | D2b check 7 |
| T-26 | High | The verdict reads the pointer row and the declaration before any body: D2c stores the declaration where the verdict reads it without joining a revision | D2b check 4 |

The new threat-model entry for the opt-in channel is D2c's to file. This record
does not edit the threat model.

## Consequences

### Positive

- **An evolution query becomes answerable** without moving the definition any
  default path reads.
- **Landed history stays closed until an explicit, reviewed write declares
  it**, and a later write without the field withdraws the declaration.

### Negative

- **A second rule on a disclosure surface.** `may_surface`'s docstring calls an
  inlined copy of its rule "one copy of a security rule too many"
  (`domain/enums.py:274-275`). The history predicate is a second rule by design,
  bounded by pinning its call sites and call expressions to the two opt-in
  paths.
- **A downgrade cannot replay a set that declares** (decision 3).
- **D2c waits on D1b and on the unknown-property refusal.** Until ADR-0041's
  rule ships, `deprecateItem` moves a `rejected` item to `deprecated` (#272's
  second face), and the field would declare it; until the refusal names the
  property, an older Core's refusal of a declaring document reads like any
  malformed operation.
- **Reach is bounded.** History past the walk limit, or past `knowledge.trace`'s
  depth of 4 from its start, takes another call.

### Neutral

- **ADR-0037's export keeps `stable` as the only status it emits.**
  `OkfExporter._walk` keeps its `may_surface` call, so the reserved `deprecated`
  mapping stays reserved. ADR-0037 expected candidate 2 to change the constant
  (its `:683-684`); this record does not.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **(a) Widen `SURFACEABLE_STATUSES`**, as `docs/roadmap.md:886` worded it | It changes the meaning at all ten `may_surface` call sites and at the four classified direct readers, the persisted `expected_surfaceable_count` among them, which goes stale until `migrate apply` recomputes it. It moves `retrieval-result.schema.json`'s `status` enum and `itemsByStatus`'s keys (ADR-0039 decision 8). "Never on `search`" would then be held by an exception, not by construction |
| **Key the predicate on chain membership** | An item joins a chain while `approved` and is then re-declared `rejected` in place, and `addRelation` writes a `supersedes` relation to any item (decision 2) |
| **Reach a bare retirement too** | It is T-15's retire remedy for a secret |
| **Make the field required** | Every landed retirement would be refused on a fresh clone's replay (decision 3) |
| **Self-transitions are inert**, so only a write that moves the status declares | Declaring landed history would then take a `restoreItem` and a re-deprecation, which passes through `approved` and briefly readmits the item as current content (decision 3) |
| **`deprecated` only**, this record's first draft, which never admitted `superseded` and put the field on `deprecateItem` alone | It cannot meet the exit criterion. `q-hist-ttl-evolution` (`tests/fixtures/eval/queries.yaml:190`) is judged on `domain.session-token-ttl` and its `-v2` and `-v1` predecessors (`tests/fixtures/eval/judgements.yaml:194-198`), and M027 and M028 write both predecessors `superseded` through `upsertRevision`. Meeting it otherwise means bending the golden instrument ADR-0036 governs |

## Compliance

**This ADR ships no behaviour.** It rests on the three tests below that already
pass; everything else is owed.

Rests on enforcement that already holds:

- **The set and its verdict.**
  `packages/theurian-core/tests/unit/test_adr_0037_claims.py::test_the_default_channel_admits_approved_alone_out_of_the_surfaceable_set`
  asserts the set equals `{approved, draft, proposed}`, that `may_surface` with
  `include_unapproved=False` admits `approved` alone over every
  `KnowledgeStatus`, and that with `True` it admits the set.
- **The functions that call the gate or read the set.** In
  `packages/theurian-core/tests/unit/test_gate_call_sites.py`,
  `test_every_place_the_product_consults_the_status_gate_is_enumerated` asserts
  that the `may_surface` call sites its scanner finds in the shipped tree equal
  `STATUS_GATE_CALL_SITES`, and
  `test_every_direct_reader_of_the_surfaceable_set_is_classified` that the
  direct readers of the set it finds equal `SURFACEABLE_DIRECT_READERS`.
- **What none of the three holds: a call expression.** They hold the set's
  membership and the function-level sets, so a default-gate widening inside a
  pinned call site leaves all three green; behavioural tests catch it instead.
  Measured by perturbation at `724c2e7a` in PR #1269's round one: with
  `_readable_row` admitting `deprecated` beside `may_surface`, the full suite
  reports `23 failed, 11464 passed, 1 xfailed`, among them
  `packages/theurian-core/tests/integration/test_absence_proof.py::test_a_withheld_item_is_refused_by_the_same_words_that_refuse_an_absent_one`
  and
  `packages/theurian-core/tests/integration/test_pre_gate_body_materialization.py::test_the_real_knowledge_get_handler_reads_no_body_when_it_withholds`.
  D2c still owes the call-expression pin (item 3).

Still owed, with the slice that will satisfy it:

1. **D2b, the battery, RED before D2c.** Corpus H holds a declared chain A → B →
   C — A `deprecated` by a declaring `deprecateItem`, B `superseded` by a
   declaring `upsertRevision` with a new revision, as M027 writes it, C
   `approved` — and these rows, which the opt-in must never serve:
   (a) `deprecated` with no declaration, on a chain — the shape of all landed
   history; (b) declared, with no successor; (c) declared, whose only path to a
   head passes through (a); (d) `rejected` on a chain, both ways it gets there —
   re-declared in place, with the field, after joining while `approved`, and
   named by an `addRelation` `supersedes` relation; (e) `superseded` with no
   declaration, on a chain, by each route; (f) declared, above the deployment's
   ceiling; (g) declared, then ended by a `deprecateItem` or `upsertRevision`
   without the field, by a `restoreItem`, and by an in-place re-declaration
   without it, and the reordered pair of decision 3, where an existing clone
   and a fresh clone must agree on what is disclosable; (h) a non-current
   revision of A; (i) declared, joined to C only by another relation type and
   by a recorded traceability edge. Two shapes sit around rows both corpora
   serve: (j) withheld successors W1 to W(L+1) of A or of B, for a walk limit
   L, placed before the admitted successor in the walk's listing order; (k) for
   `knowledge.trace`, an admitted set that fills `MAX_NODES` or `MAX_EDGES`
   with withheld rows interleaved, a limit lowered through a seam serving.
   Today's trace counts only admitted units (`mcp/trace.py:269-281`), so (k)
   has a baseline. Corpus E is H without rows (a) to (i), without (j)'s and
   (k)'s withheld rows, and without every relation naming them; it keeps A, B
   and (k)'s admitted set. The calls: `knowledge.get` on
   every id either corpus holds, on one neither holds, and on an alias that names
   a withheld history row against an id that names nothing, with
   `includeSuperseded` and `includeUnapproved` each both ways;
   `knowledge.trace` from the same ids with `includeSuperseded` both ways,
   `edgeType` unset, `supersedes` and `superseded_by`, and `depth` 1 to 4;
   `knowledge.search` under every flag; `knowledge.status`; the published
   index; the OKF export; and the seven other registered tools —
   `knowledge.proposeChange` and `knowledge.generateMigrationDraft` naming each
   id (their `current_item`), `review.findings`, `review.search`,
   `review.generateKnowledgeCandidate`, `project.list` and
   `system.capabilities`. *Alike* means byte-identical outside these fields,
   which name the state, commit, build, location or draft a response came from
   and differ between any two corpora: `knowledge.status`'s `stateHash` and
   `appliedMigrations`; `knowledge.search`'s `retrieval.snapshotId` and
   `retrieval.indexBuildId`; `knowledge.trace`'s `recordedEdgesCommit`;
   `project.list`'s `rootPath`; and the identifiers and paths a drafting tool
   generates, `proposalId`, `proposalDirectory`, `migrationId`,
   `migrationFile`, `revisionId`, `bodyFile`, `evidenceFile`, `contentFile` and
   `bodyDestination` (`mcp/tools.py:1477-1517`). Every other field is compared,
   including `itemCount`, `itemsByStatus`, `integrity`, `count`, `usedTokens`,
   `truncated` and the other six `recordedEdges*` fields. `freshness.ageDays`
   and `freshness.isWithinValidity` are computed against `datetime.now(UTC)`
   (`mcp/results.py:100-101`, `mcp/tools.py:2559`), so D2b fixes the clock and
   compares them under it. The checks:
   1. **Default unchanged.** Every call without `includeSuperseded` answers
      alike on H, on E, and on H with every declaration removed.
   2. **Opt-in, two corpora.** Every call with it answers alike on H and on E.
   3. **Positive control.** On both, the opt-in serves A and B with decision 4's
      labels and the default serves neither; without it, checks 1 and 2 pass on
      an opt-in that serves nothing.
   4. **Read discipline.** Judging a row it then withholds, the opt-in path
      reads that row's pointer row and declaration and at most relation
      listings, never a revision, counted as
      `packages/theurian-core/tests/integration/test_knowledge_trace.py::test_every_endpoint_is_read_once_through_the_literal_metadata_read`
      counts four item reads per id.
   5. **Duration.** `tools/measure/trace_two_corpora_timing.py`'s method over H
      and E on the opt-in path, and over H and H without declarations on the
      default path, with its results recorded. A separable difference is a
      finding to grade, not a pass.
   6. **Resource.** Rows read per call stay within decision 2's bound on a chain
      longer than the limit, on row j, and on a cycle, and so do
      `knowledge.trace`'s per-endpoint reach walks, of which there can be up to
      `MAX_NODES`, memoised or bounded.
   7. **No other tool moves.** On H, on E and on H with every declaration
      removed, `knowledge.search`, `knowledge.status` and the seven other tools
      answer alike, and the published index, `expected_surfaceable_count` and
      the OKF export hold the same items and revisions.
   8. **Lifecycle,** each between two requests: a declaration ended is withheld
      from the second; a `changeSensitivity` lowering a declared row into the
      ceiling serves it in the second; an `addRelation` giving a declared bare
      retirement a successor serves it in the second; a new migration whose one
      `deprecateItem` carries the field over an item already `deprecated`, a
      self-transition, serves it in the second; a second declaring write makes
      the label carry that write's migration `createdAt`.
   9. **Secret scan.** With secret-shaped strings planted in every row of (a)
      to (i) and in (j)'s and (k)'s withheld rows: `index build`'s findings
      count is equal on H and on E, so it scans no withheld row; and on H it
      exceeds the count on H without declarations by exactly the findings
      planted in A's and B's bodies, titles and anchors and in the B→A and C→B
      `supersedes` notes. The positive control is at `accept`, under `block`:
      a declaring `deprecateItem` is refused when its covered body, or one of
      its item's existing `supersedes` notes, carries a secret-shaped string.

   The closure argument: H and E answer the default call and the opt-in call
   alike, so no family below carries a bit about a row the opt-in withholds.

   | Family | On the opt-in path | Checks |
   | :-- | :-- | :-- |
   | A published field | each field of both responses, the labels, `truncated`, `recordedEdgesWalked` | 1, 2 |
   | Which rows, or which part of a row, reached a field | which rows fill `knowledge.trace`'s 100 node and 500 edge-and-relation slots, where the walk limit stops (rows j and k), which successor a label names, which notes are published | 2, 3 |
   | A duration | reading a withheld row to judge it; a declaration on the default path | 5 |
   | A statistic over rows the caller may not see | none published today; a count of predecessors would be one | 1, 2 |
   | An error that fires for one input and not another | a withheld history id or alias against an absent one, under every flag | 1, 2 |
   | A resource the query consumes | the walk toward a head | 6 |
   | Another tool reaching the same content | `search`, `knowledge.get`, `knowledge.trace`, `knowledge.status`, the export and the seven other registered tools | 2, 7 |
   | State, lifecycle and concurrency artefacts | the index build and its secret scan, the purge, the persisted count, check 8's changes between requests | 7, 8, 9 |

   > **Amended at acceptance, 2026-12-21
   > ([#273](https://github.com/theurian/theurian/issues/273)).** Three
   > corrections to this item, each met while D2b built the battery.
   >
   > **Row (g).** A `restoreItem` lands `approved`, and so does an ending
   > `upsertRevision` written at `status: approved`. Left there, H serves the
   > item by default and E does not hold it, so check 1 fails for a reason
   > that is not history. Each `restoreItem` or `approved` ending is therefore
   > built as declare → end → retire without the field: the declaring write,
   > then the ending, then a `deprecateItem` that does not carry the field.
   > The row the opt-in must never serve is the declaration that ending closed
   > (decision 3.3). The battery builds both endings so, as
   > [PR #1282](https://github.com/theurian/theurian/pull/1282) landed them.
   > The reordered pair stays a row, as a declaration whose migration id sorts
   > before the revision write that ends it; an existing and a fresh clone
   > agree on it by construction (*Context*'s amendment).
   >
   > **The calls.** `knowledge.trace` also starts from the code node that row
   > (i)'s recorded traceability edge names, with `startType: code`, under
   > each `direction`, `outgoing`, `incoming` and `both`, and with the edge
   > types and depths above. The id starts take `direction`'s default, `both`.
   >
   > Also excluded at acceptance: `knowledge.search`'s `retrieval.stale`, and
   > its `retrieval.note` only where that note equals `_ranked_note(stale=True)`
   > or `_ranked_note(stale=False)` (`mcp/search.py:898`).
   > Derivation, at `ef0b9102`: `hybrid_answer` sets
   > `current_state_hash = str(state.state_hash)` and then
   > `stale = published.state_hash != current_state_hash`
   > (`mcp/search.py:655-656`). The first operand is what
   > `retrieval.snapshotId` publishes, equal to `knowledge.status`'s
   > `stateHash`, and both are excluded above. The second is the published
   > index's build-time state hash: it names the state a build came from, the
   > class `retrieval.indexBuildId` is in, and no response publishes it on its
   > own. On the ranked path the note is `_ranked_note(stale=stale)` (`:898`),
   > a function of `stale` alone, whose two texts are at `:942-953`. So both
   > fields read state hashes and nothing else; an operand that read anything
   > else would make this a T-17 face to fix, not a field to exclude. The
   > substring fallback's note, `note=fallback.note` (`:1004`), is not a
   > function of `stale` and the derivation does not cover it, so a note
   > equal to neither ranked text stays compared. `retrieval.staleAgainst` is
   > the constant `builtState`, or null on the unranked path
   > (`schemas/mcp/retrieval-metadata.schema.json`), so it is alike on both
   > corpora and stays compared.
   >
   > **The stale bit's readers.** On `mcp/search.py`'s ranked path `stale` had
   > three readers: `retrieval.stale` and the ranked note, both set by
   > `_index_report`, and the envelope price `hybrid_answer` reserves from
   > `maxTokens` through `_envelope_tokens`. That price read the note as sent,
   > 95 characters when stale and 304 when fresh, so at a boundary budget a
   > stale index fitted different `results`, `count`, `usedTokens` and
   > `droppedForBudget`, which the exclusion leaves compared. The third reader
   > now prices both envelopes `stale` can produce and reserves the dearer:
   > `hybrid_answer` builds them and the report it sends from one `partial`
   > of `_index_report`, whose one `stale` argument sets both the field and
   > the note. So the reservation never varies with `stale` and is never under
   > the price of the envelope either value produces, and only the two
   > excluded fields carry the bit to the response. That holds by
   > construction, for every query and budget.
   > `packages/theurian-core/tests/integration/test_history_two_corpora.py::test_knowledge_search_answers_alike_at_every_budget_across_the_result_boundary`
   > checks it for one query: under the battery's `built_after_shared` order,
   > where `stale` differs, both corpora answer alike at every `maxTokens`
   > from 100 to 2,400 in steps of 20, the sweep reaches every result count
   > from one to six and no other, and it goes RED when the price is taken on
   > the envelope as sent. The check for the operand condition is the same
   > module's
   > `test_stale_compares_the_published_build_state_with_the_canonical_state`:
   > on both corpora, under all three build orders, `retrieval.stale` equals
   > whether the active index pointer's `stateHash` differs from
   > `knowledge.status`'s.

2. **D2b, a claims pin for this record**, both directions: a prose side that
   fails when *Context* or a decision drifts, and a fact side derived from
   `opDeprecateItem`'s and `opUpsertRevision`'s `properties`,
   `SURFACEABLE_STATUSES` and `STATUS_GATE_CALL_SITES` that fails when the field
   lands or the set moves.

   > **Amended at acceptance, 2026-12-21
   > ([#273](https://github.com/theurian/theurian/issues/273)).** The pin
   > landed in [PR #1280](https://github.com/theurian/theurian/pull/1280) as
   > `packages/theurian-core/tests/unit/test_adr_0042_claims.py`, and its fact
   > side reads more than the sentence above names: `opDeprecateItem`'s key
   > set, its `required` set and its `additionalProperties`;
   > `opUpsertRevision`'s `additionalProperties`; `STATUS_GATE_CALL_SITES` by
   > value; and the count of `SURFACEABLE_DIRECT_READERS`, four, though not
   > their classification.

3. **D2c, after D1b ships ADR-0041's rule and after the unknown-property refusal
   decision 3 names:** the field on both operations in the schema, the loader
   and the engine, and its storage with its migration's id and `createdAt`;
   `expectedRevision` on `opDeprecateItem`, required beside the field and
   checked as `upsertRevision`'s is; the predicate, its call sites pinned
   beside `STATUS_GATE_CALL_SITES` and its gated call expressions pinned too;
   the two scan extensions; the no-emit pin on `ProposalService.draft` and
   `draft_from_document`, which every drafting entry point reaches (decision
   3); `includeSuperseded` and the labels in both tools'
   schemas, whose descriptions now say retired knowledge is reached by no path
   (`knowledge-get-input`'s `includeUnapproved`, `knowledge-trace-response`'s
   gate); the walk limit; an ADR-0039 amendment naming the field's value set as
   a governed set; `LANDED_SECRET_REMEDY`; `SECURITY.md:522-528`, which says no
   superseded revision is scanned; the threat-model entry; and the CHANGELOG
   under `Added`.
4. **The records this one contradicts.** Done in this pull request, in the
   Phase D table: `docs/roadmap.md:885`, which now names the declaration
   (decisions 2 and 3), and `:888`, which read "None; semantics only" (decision
   3), beside `:886` (decision 1). `:673` and the `:986` title name `superseded`
   as history to be reached, which decision 2 keeps true. Owed to the slice that
   moves this record to accepted: those saying candidate 2 changes
   `SURFACEABLE_STATUSES` (`docs/roadmap.md:512-518`, `:889` and `:988`; ADR-0037
   `:683-684`; ADR-0039 decision 8's last sentence), and ADR-0039's *Compliance*
   item 6, answered by decision 4. The docstring of the test in the first bullet
   above (lines 97-103) names candidate 2 as the change that should turn it red;
   it is the tests specialist's to amend.

   > **Amended at acceptance, 2026-12-21
   > ([#273](https://github.com/theurian/theurian/issues/273)).** Landed in
   > the pull request that moves this record to accepted: each roadmap
   > sentence and the ADR-0037 sentence named above carries an amendment that
   > names this record, and ADR-0039 carries Amendment 7, for decision 8's last
   > sentence and for its *Compliance* item 6. Every original sentence is kept.
   > The roadmap's four citations of this record as proposed now read
   > accepted. The test docstring is the tests specialist's, in the same pull
   > request.

5. **D2d**: add `historyDisclosure: disclosable` to the `upsertRevision` of M027
   and of M028, one field each, enable `q-hist-ttl-evolution`
   (`tests/fixtures/eval/queries.yaml:190`) and record its baseline.
