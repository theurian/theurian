# ADR-0042: Opt-in historical access along the supersedes chain, declared at supersede time

- Status: proposed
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
`schemas/` or `packages/` are from the repository root.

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
`deprecateItem` withholds all of them".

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
  prints nothing. An item is `superseded` only when an `upsertRevision`
  re-declares it so, in place: the same revision id with only `status` changed
  (`application/migration_body_guards.py:102-106`, ADR-0024 decision 5).
  `addRelation` writes any relation, `supersedes` included, reading neither
  endpoint's status (`migration_engine.py:537-547`;
  `infrastructure/sqlite/store.py:1400-1412`).
- **No date marks a retirement.** `_set_status` writes the status and nothing
  else (`migration_engine.py:721-734`), and the `supersedes` relation's
  `created_at` is the applying process's clock (`:528`): when this clone applied
  the migration, not when it was written. A revision's `created_at` is its
  migration's `createdAt` (`:677`), which every document carries.
- **The format.** `opDeprecateItem` is `{op, itemId, reason?, supersededBy?}`,
  requires `op` and `itemId`, and is `additionalProperties: false`
  (`schemas/migrations/migration.schema.json:242-252`).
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
  edits none of those definitions or calls, and the predicate's own call sites
  are pinned beside `STATUS_GATE_CALL_SITES` (*Compliance*). What the structure
  is meant to buy — a default response, a `search` response, an index, an
  export and an `expected_surfaceable_count` that no declaration moves — D2b
  checks 1 and 7 measure.
- **This departs from `docs/roadmap.md:886`**, which called the disclosure
  change "a change to the semantics of `SURFACEABLE_STATUSES` and
  `may_surface`". This pull request amends that row. The rejected reading is
  alternative (a).

### 2. Reach

1. **The predicate admits one status, `deprecated`**, and only on a row with a
   current revision, a live declaration (decision 3) and a sensitivity the
   caller's grant permits (decision 5). It is keyed on status, so it admits no
   `rejected` row whatever chain that row sits in (D2b row d). Chain membership
   could not carry that: an item can join a chain while `approved` and then be
   re-declared `rejected` in place (ADR-0024 decision 5), a move *into*
   `rejected`, and `addRelation` writes a `supersedes` relation to any item.
   ADR-0041 is cited for one rule alone: once D1b enforces it, no move leaves
   `rejected`, so a `rejected` item never becomes `deprecated` and never takes a
   declaration.
2. **`superseded` is never admitted under this record** (D2b row e). Only an
   in-place `upsertRevision` writes it (*Context*), and an `upsertRevision` ends
   any declaration (decision 3), so none can cover a `superseded` row. An author
   who wants one readable as history deprecates it with the declaration.
3. **Chain-only.** B *succeeds* A when a `supersedes` relation runs from B to A,
   stored either way. A history row is reachable when a path of successor steps
   leads from it to a *head*, an item the call's existing gate admits, through
   rows the history predicate admits (D2b row c). A history row counts as a
   visible endpoint for a `supersedes` relation alone; every other relation and
   every recorded traceability edge touching it stays withheld, as today (D2b
   row i).
4. **A bare retirement stays unreachable** (D2b row b). A declared row with no
   successor has no path. That is T-15's retire remedy, and #273's framing keeps
   it closed.
5. **Bounded.** The walk toward a head stops at a limit D2c records, as
   `MAX_NODES` bounds a trace (`mcp/trace.py:32`), and terminates on a cycle,
   which a state built before INV-6's enforcement may hold. A row whose head lies
   past the limit answers as absent (D2b check 6).
6. **Current revisions only.** `knowledge.get` serves an item's current revision
   and `knowledge.trace` serves no body, so a non-current revision, where T-15's
   redaction remedy leaves a removed secret, is reached by no path, the opt-in
   included (D2b row h).

### 3. The declaration

1. **`deprecateItem` gains one optional field, `historyDisclosure`, whose only
   value is `disclosable`.** Absence means not disclosable. No other operation
   carries it.
2. **It lives from the `deprecateItem` that carries it to the item's next status
   or revision write**, by whichever operation: a `deprecateItem` without it, a
   `restoreItem`, or an `upsertRevision`, in place included. It therefore covers
   the body that was current when the author made it, and a later
   `deprecateItem` without the field withdraws it: the remedy when a declared
   body turns out to hold a secret (D2b rows g and h, check 8).
3. **Fail-closed for what has landed.** Every `deprecateItem` already in a
   migration set omits the field, so no landed history becomes readable (D2b
   row a), and a state built before D2c records no declaration. The dogfood
   corpus holds no `deprecateItem` at all:
   `git grep -n 'op: deprecateItem' 724c2e7a -- .theurian/migrations` prints
   nothing.
4. **"Mandatory, not contingent" is held by the predicate, not the schema.** No
   row is served as history without the declaration, which is the author's
   explicit act at the operation that retires the item. A *required* field would
   refuse every landed `deprecateItem` when a fresh clone replays it (FR-K4,
   FR-K5).
5. **ADR-0039 applies to the field's value set, and the change is additive**: a
   Core MINOR under `Added`, with no `apiVersion` and no `protocolVersion` bump.
   ADR-0039's matrix has no row for a new optional field on an existing
   operation, so the ground is stated here. *`apiVersion`:* `opDeprecateItem`
   is `additionalProperties: false`, so a Core without the field refuses a
   document using it at schema validation, ADR-0039 decision 2's fail-closed
   case, where a bump buys only the clearer message #849 owes; a document
   omitting it keeps its meaning, since every Core before D2c reads every
   deprecation as undeclared, so ADR-0039 decision 6's path is not invoked.
   *`protocolVersion`:* ADR-0039 decision 9's test; no schema outside the
   migration format closes a value set to `{disclosable}`, and the labels
   (decision 4) do not publish it. *Its class:* the set feeds a gate, as
   `status` and `sensitivity` do, so a later change to its members takes
   ADR-0039 decision 8's route, its own ADR, written first.

### 4. Labels

Every history row a response carries is labelled with its status, its successor
and its dates. That is the Phase D exit criterion: "An evolution-shaped query is
answerable from the supersedes chain with dates" (`docs/roadmap.md:892`).

- **Status:** the item's, so `deprecated`.
- **Successor:** each item that succeeds it and that the call admits.
- **Dates:** its revision's `createdAt`, which `knowledge.get` already publishes
  as `freshness.revisionCreatedAt` (`mcp/results.py:99`), and the `createdAt` of
  the migration whose `deprecateItem` made the declaration, which D2c records
  with it. Both come from migration documents. The `supersedes` relation's
  `created_at` is not published: it records when a clone applied the set
  (*Context*).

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
2. **`includeUnapproved` reaches history only through the head.** It widens
   `may_surface`, which the history predicate never consults, so it admits no
   history row (D2b checks 1 and 2 run it both ways). It decides which items
   are heads as it decides what else a call admits: `knowledge.get` judges the
   head under the caller's value, and `knowledge.trace`, which takes no
   `includeUnapproved`, builds its gates with `include_unapproved=False`
   (`mcp/tools.py:1283`, `:1293`).
3. **Aliases.** `knowledge.get` resolves its start's alias as it does today;
   every hop reads the row its id literally names, as `_gated_endpoint` does
   (T-21).

### 6. The D2b battery's specification

*Compliance* item 1: the corpus pair, the calls, the checks and the families.

### 7. What the threat model requires of the opt-in channel

| Entry | Grade | What it requires here | Held by |
| :-- | :-- | :-- | :-- |
| T-15 | High | Removed secrets collect in retired bodies. Nothing is served without a declaration, a non-current revision is never served, and a declaration can be withdrawn (decisions 2 and 3). The builder gates on `may_surface`, so the index build's secret scan never reads a history body and a declared body is outside SEC-11's second control: D2c's entry records that residual or extends the scan. `LANDED_SECRET_REMEDY`'s "retiring the item with `deprecateItem` withholds all of them" holds only without the field, and D2c amends it | D2b checks 1–3; D2c |
| T-17 | Critical | No value either tool publishes on the opt-in path is computed over a row the caller may not read, and `search` reaches no history | D2b checks 1, 2, 5 and 7 |
| T-17a | High | Its class is *the index still holds the withdrawn rows*. The opt-in reads no index, and the builder and the withdrawal purge keep their `may_surface` calls, so no index holds a history row | D2b check 7 |
| T-26 | High | The verdict reads the pointer row and the declaration before any body: D2c stores the declaration where the verdict reads it without joining a revision | D2b check 4 |

The new threat-model entry for the opt-in channel is D2c's to file. This record
does not edit the threat model.

## Consequences

### Positive

- **An evolution query becomes answerable** without moving the definition any
  default path reads.
- **Landed history stays closed.** Disclosure is the author's explicit act, at
  the operation that retires the item, and withdrawable by the same operation.

### Negative

- **A second rule on a disclosure surface.** `may_surface`'s docstring calls an
  inlined copy of its rule "one copy of a security rule too many"
  (`domain/enums.py:274-275`). The history predicate is a second rule by design,
  bounded by pinning its call sites to the two opt-in paths.
- **`superseded` is never readable as history** (decision 2), which narrows
  `docs/roadmap.md:885`, a row that named both statuses; this pull request
  amends it. An author deprecates instead.
- **A declared body is outside the index-build secret scan** until D2c's entry
  decides (decision 7, T-15).
- **D2c waits on D1b.** Until ADR-0041's check ships, `deprecateItem` moves a
  `rejected` item to `deprecated` (#272's second face), and the field would
  declare it.
- **Reach is bounded.** History past the walk limit, or past `knowledge.trace`'s
  depth of 4 from its start, takes another call.

### Neutral

- **ADR-0037's export keeps `stable` as the only status it emits.**
  `OkfExporter._walk` keeps its `may_surface` call, so the reserved `deprecated`
  mapping stays reserved. ADR-0037 expected candidate 2 to change the constant
  (`0037-okf-is-the-knowledge-layer-interchange.md:683-684`); this record does
  not.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **(a) Widen `SURFACEABLE_STATUSES`**, as `docs/roadmap.md:886` worded it | It changes the meaning at all ten `may_surface` call sites and at the four classified direct readers, the persisted `expected_surfaceable_count` among them, which goes stale until `migrate apply` recomputes it. It moves `retrieval-result.schema.json`'s `status` enum and `itemsByStatus`'s keys (ADR-0039 decision 8). "Never on `search`" would then be held by an exception, not by construction |
| **Key the predicate on chain membership** | An item joins a chain while `approved` and is then re-declared `rejected` in place, and `addRelation` writes a `supersedes` relation to any item (decision 2) |
| **Reach a bare retirement too** | It is T-15's retire remedy for a secret |
| **Make the field required** | Every landed `deprecateItem` would be refused on a fresh clone's replay (decision 3) |
| **A declaration on `upsertRevision`, so `superseded` can be declared** | A second route into the same gate, for a status only an in-place re-declaration writes and the dogfood corpus never holds |

## Compliance

**This ADR ships no behaviour.** It rests on the three tests below that already
pass; everything else is owed.

Rests on enforcement that already holds:

- **The set and its verdict.**
  `packages/theurian-core/tests/unit/test_adr_0037_claims.py::test_the_default_channel_admits_approved_alone_out_of_the_surfaceable_set`
  asserts the set equals `{approved, draft, proposed}`, that `may_surface` with
  `include_unapproved=False` admits `approved` alone over every
  `KnowledgeStatus`, and that with `True` it admits the set.
- **The call sites and the direct readers.** In
  `packages/theurian-core/tests/unit/test_gate_call_sites.py`,
  `test_every_place_the_product_consults_the_status_gate_is_enumerated` asserts
  that the `may_surface` call sites its scanner finds in the shipped tree equal
  `STATUS_GATE_CALL_SITES`, and
  `test_every_direct_reader_of_the_surfaceable_set_is_classified` that the
  direct readers of the set it finds equal `SURFACEABLE_DIRECT_READERS`.

Still owed, with the slice that will satisfy it:

1. **D2b, the battery, RED before D2c.** Corpus H holds a declared chain A → B →
   C (A and B `deprecated` with the declaration, C `approved`) and these rows,
   which the opt-in must never serve:
   (a) `deprecated` with no declaration, on a chain — the shape of all landed
   history; (b) declared, with no successor; (c) declared, whose only path to a
   head passes through (a); (d) `rejected` on a chain, both ways it gets there —
   re-declared in place after joining while `approved`, and named by an
   `addRelation` `supersedes` relation; (e) `superseded` in place, on a chain;
   (f) declared, above the deployment's ceiling; (g) declared, then ended by a
   `deprecateItem` without the field, by a `restoreItem`, and by a new revision;
   (h) a non-current revision of A; (i) declared, joined to C only by another
   relation type and by a recorded traceability edge. Corpus E is H without
   those rows and every relation naming them. The calls: `knowledge.get` on every
   id either corpus holds and on one neither holds, with `includeSuperseded` and
   `includeUnapproved` each both ways; `knowledge.trace` from the same ids with
   `includeSuperseded` both ways, `edgeType` unset, `supersedes` and
   `superseded_by`, and `depth` 1 to 4; `knowledge.search` under every flag;
   `knowledge.status`; the published index; and the OKF export. *Alike* means
   byte-identical outside the fields that name the state, commit or index build
   a response was read from, which move for any migration — `knowledge.status`'s
   `stateHash` and `appliedMigrations` and `search`'s `snapshotId` and
   `indexBuildId` among them. The checks:
   1. **Default unchanged.** Every call without `includeSuperseded` answers
      alike on H, on E, and on H with every declaration removed.
   2. **Opt-in, two corpora.** Every call with it answers alike on H and on E.
   3. **Positive control.** On both, the opt-in serves A and B with decision 4's
      labels and the default serves neither; without it, checks 1 and 2 pass on
      an opt-in that serves nothing.
   4. **Read discipline.** For every row it withholds, the opt-in path makes
      pointer-row reads alone, counted as
      `test_knowledge_trace.py::test_every_endpoint_is_read_once_through_the_literal_metadata_read`
      counts four item reads per id and asserts a trace's.
   5. **Duration.** `tools/measure/trace_two_corpora_timing.py`'s method over H
      and E on the opt-in path, with its result recorded. A separable difference
      is a finding to grade, not a pass.
   6. **Resource.** Rows read per call stay within decision 2's limit on a chain
      longer than it, and on a cycle.
   7. **No other tool moves.** On H, on E and on H with every declaration
      removed, `knowledge.search` and `knowledge.status` answer alike, and the
      published index, `expected_surfaceable_count` and the OKF export hold the
      same items and revisions.
   8. **Lifecycle.** A declaration ended between two requests is withheld from
      the second.

   The closure argument: H and E answer the default call and the opt-in call
   alike, so no family below carries a bit about a row the opt-in withholds.

   | Family | On the opt-in path | Checks |
   | :-- | :-- | :-- |
   | A published field | each field of both responses, the labels, `truncated`, `recordedEdgesWalked` | 1, 2 |
   | Which rows, or which part of a row, reached a field | which rows fill `knowledge.trace`'s 100 node and 500 edge-and-relation slots, which successor a label names, which notes are published | 2, 3 |
   | A duration | reading a withheld row to judge it | 5 |
   | A statistic over rows the caller may not see | none published today; a count of predecessors would be one | 1, 2 |
   | An error that fires for one input and not another | a withheld history id against an absent one, under every flag | 1, 2 |
   | A resource the query consumes | the walk toward a head | 6 |
   | Another tool reaching the same content | `search`, `knowledge.get`, `knowledge.trace`, with `knowledge.status` and the export | 2, 7 |
   | State, lifecycle and concurrency artefacts | the index build, the purge, the persisted count, a declaration ended between requests | 7, 8 |

2. **D2b, a claims pin for this record**, both directions: a prose side that
   fails when *Context* or a decision drifts, and a fact side derived from
   `opDeprecateItem`'s `properties`, `SURFACEABLE_STATUSES` and
   `STATUS_GATE_CALL_SITES` that fails when the field lands or the set moves.
3. **D2c, after D1b ships ADR-0041's check:** the field in the schema, the
   loader and the engine, and its storage with its migration's id and
   `createdAt`; the predicate, its call sites pinned beside
   `STATUS_GATE_CALL_SITES`; `includeSuperseded` and the labels in both tools'
   schemas, whose descriptions now say retired knowledge is reached by no path
   (`knowledge-get-input`'s `includeUnapproved`, `knowledge-trace-response`'s
   gate); the walk limit; an ADR-0039 amendment naming the field's value set as
   a governed set; `LANDED_SECRET_REMEDY`; the threat-model entry; and the
   CHANGELOG under `Added`.
4. **The records this one contradicts.** Done in this pull request, in the
   Phase D table: `docs/roadmap.md:885`, which named `superseded` readable
   (decision 2), and `:888`, which read "None; semantics only" (decision 3),
   beside `:886` (decision 1). Owed to the slice that moves this record to
   accepted: those saying candidate 2 changes `SURFACEABLE_STATUSES`
   (`docs/roadmap.md:512-518`, `:889` and `:988`; ADR-0037 `:683-684`; ADR-0039
   decision 8's last sentence), and ADR-0039's *Compliance* item 6, answered by
   decision 4. The docstring of the test in the first bullet above (lines
   97-103) names candidate 2 as the change that should turn it red; it is the
   tests specialist's to amend.
5. **D2d**: enable `q-hist-ttl-evolution` (`tests/fixtures/eval/queries.yaml:190`)
   and record its baseline.
