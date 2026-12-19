# ADR-0041: The status-transition graph, enforced at migration apply

- Status: proposed
- Date: 2026-12-20
- Deciders: Theurian maintainers
- Requirements: FR-K2, FR-K3, FR-K4, FR-K5
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 1 — enforcing
  the status transition graph
  ([#272](https://github.com/theurian/theurian/issues/272))
- Situates against [ADR-0032](0032-the-write-intent-mcp-tool-surface.md) (the
  `restoreItem` readmission condition, and #272 named as the owner of its
  enforcement), [ADR-0024](0024-a-purge-is-a-build.md) decision 5 (the in-place
  status change), and [ADR-0039](0039-closed-set-extension-compatibility.md)
  decision 6 with [ADR-0040](0040-traceability-representation-and-edge-sources.md)
  decision 5 (an engine refusal over a replayed set)

**This ADR records a decision and ships no code.** Its implementation, called
D1b in the Phase D plan, lands after the core-v0.7.0 tag and closes #272
(*Compliance*).

**Source facts were read at `origin/main` `724c2e7a`**, whose
`packages/theurian-core/src/` and `.theurian/` equal `e11ece59`'s
(`git diff --stat e11ece59 724c2e7a` names one test file). Source paths are
relative to `packages/theurian-core/src/theurian/`.

## Context

### What the engine does

`KnowledgeStatus` has six members (`domain/enums.py:18-31`). No transition check
exists. `createItem` writes `draft` with no revision
(`application/migration_engine.py:619`). `_set_status` (`:721-734`) checks only
that the item exists, then writes
`deprecated` for `deprecateItem` (`:518`) or `approved` for `restoreItem`
(`:534`). `_upsert_revision` (`:629-698`) gives the item its revision's
`status`, whatever the item held; an `upsertRevision` that finds no item creates
one at that status (`:683-695`). The engine names no status but those three
(the third key below prints `:518`, `:534` and `:619`), so no operation but
`upsertRevision` writes `superseded` or `rejected`.

**The engine is the only writer of an item's status.** Every `put_item` call in
`src` is in `migration_engine.py`, and `put_item` is the store's only
`INSERT INTO knowledge_items` (`infrastructure/sqlite/store.py:1328`). Of the
five calls, `:572` and `:576` copy the status unchanged and `:626` creates at
`draft`, so two writers move an existing item's status: `_upsert_revision`
(`:697`) and `_set_status` (`:733`).

```sh
git grep -n -E '\.put_item\(|\.with_status\(' -- packages/theurian-core/src
git grep -n -i -E '(update|insert( or [a-z]+)? into) knowledge_items' -- packages/theurian-core/src
git grep -n -P 'KnowledgeStatus\.[A-Z]' -- packages/theurian-core/src/theurian/application/migration_engine.py
```

### #272's two faces

- **Face 1** ([comment of 2026-09-12](https://github.com/theurian/theurian/issues/272#issuecomment-5646294018)):
  `restoreItem` writes `approved` from any status, so a `rejected` item — the
  status `domain/enums.py:208-210` calls "also where a secret that caused the
  rejection still lives" — is served by default after one `restoreItem` line.
- **Face 2** ([comment of 2026-10-05](https://github.com/theurian/theurian/issues/272#issuecomment-5986567383)):
  `deprecateItem` takes a `rejected` item to `deprecated` and, with
  `supersededBy`, writes a `supersedes` relation naming it
  (`migration_engine.py:516-531`). The comment calls that `superseded`; the
  status written is `deprecated` either way. Once ② (#273) makes superseded
  history readable along a supersedes chain, that is a readmission through a tool
  never meant to readmit.

ADR-0032 already states the condition: "**A transition-aware refusal** — restore
admitted only over a `DEPRECATED` item"
(`0032-the-write-intent-mcp-tool-surface.md:1719-1720`), and names #272 "the
status-transition-graph ADR candidate that owns the enforcement" (`:1724-1726`).

### What was measured

**Every count of tests or status checks in this record is one measurement,
*the probe*, run at `e11ece59`**, and all but the table's last row are recorded
in Addendum 2 of the Phase D scoping census
(`lane-records/phase-d/census-phase-d-2026-12-19.md`, 2026-12-19, a lane record
kept outside this repository). Its recipe is the re-check:

1. Perturb `application/migration_engine.py` alone: `_set_status`, and
   `_upsert_revision` on an existing item, call one check with the prior
   status, the new one and a site, `upsert-first` when the item has no current
   revision. The check admits a move when no graph is set, when prior equals
   new, when the first-revision exemption is set and the site is
   `upsert-first`, or when the graph lists it; otherwise it raises
   `MigrationError`. It logs every call.
2. Choose the graph and the exemption through the environment, and run the
   population once per graph, in a fresh process, with
   `uv run pytest -q -m "not e2e" -n 4`. The population is the 69 test modules
   this key lists:
   `git grep -l -P 'deprecateItem|restoreItem|DeprecateItem|RestoreItem|with_status\(|status: (rejected|deprecated|superseded|draft|proposed)|KnowledgeStatus\.(REJECTED|DEPRECATED|SUPERSEDED)' e11ece59 -- ':(glob)**/test_*.py'`
3. Apply the dogfood corpus, `.theurian/migrations/`, under each graph.

The graphs: G-min makes `rejected` terminal; G-mid and G-strict are the graphs
behind *Alternatives* B and C; *-exempt* adds the first-revision exemption.

| Count | What it counts | Where in Addendum 2 |
| --: | :-- | :-- |
| 69 | test modules in the population | *Population* |
| 7,286 | status checks the unperturbed (control) run made | *One fact any graph must meet first* |
| 5,160 | of those, a first revision on a revisionless item that changed its status | census table, first row |
| 4 | tests failing under G-min, each on a move out of `rejected` | *Results*, G-min |
| 3 | constructions refused first as `restoreItem` over `draft` under G-strict-exempt | item 4's per-node list for that run |
| 85 | tests failing under G-strict-exempt on deprecated→approved, 53 of them by `restoreItem` | *What the numbers say*, item 2 |
| 39 | tests failing under G-mid-exempt | *Results*, G-mid exempt |
| 31 | of those 39, failing on approved→rejected or draft→deprecated | *What the numbers say*, item 3 |
| 87 | status checks the dogfood apply makes: 26 first revisions, 61 approved→approved | *Results*, dogfood column |
| 221 | control-run `restoreItem` calls over an item already `approved`, in 35 tests across 4 files | not in it, as its census table omits self-moves: the control run's log, site `set_status`, approved→approved |

**No run refused a self-transition**: the check admits prior equal to new before
it reads a graph.

## Decision

### 1. The graph

1. **`rejected` is terminal.** No operation moves an item out of `rejected`, a
   first revision included. Re-declaring it `rejected` stays legal.
2. **`restoreItem` readmits only a `deprecated` item**, ADR-0032's condition
   above. Over an `approved` item it is approved→approved, a legal no-op under
   rule 4; from any other status it is refused. ADR-0032's concern is
   readmission, and a no-op readmits nothing (*Alternatives*).
3. **Creation is legal at any status.** Creation is `createItem`, which writes
   `draft` with no revision, plus the first `upsertRevision` on that
   revisionless item: **that first revision counts as creation**, whatever
   status it declares. An `upsertRevision` that finds no item creates one and
   has no prior status.
4. **Every other move stays legal**, every self-transition among them. So do
   ADR-0024 decision 5's in-place moves from every status but `rejected`: the
   item's current revision re-declared with only `status` changed
   (`application/migration_body_guards.py:103-105`).
   `test_an_in_place_status_change_may_re_declare_its_own_body`
   (`tests/unit/test_migration_engine.py:1755`) applies one, approved to
   rejected.

Rows are the prior status, columns the new one. U is `upsertRevision`, D
`deprecateItem`, R `restoreItem`, ✗ refused; the last column is a first revision.

| From \ to | `draft` | `proposed` | `approved` | `deprecated` | `superseded` | `rejected` | First revision |
| :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- |
| `draft` | U (self) | U | U; R ✗ | U, D | U | U | any status |
| `proposed` | U | U (self) | U; R ✗ | U, D | U | U | — |
| `approved` | U | U | U, R (self) | U, D | U | U | any status |
| `deprecated` | U | U | U, R | U, D (self) | U | U | any status |
| `superseded` | U | U | U; R ✗ | U, D | U (self) | U | — |
| `rejected` | ✗ | ✗ | ✗ | ✗ | ✗ | U (self) | ✗ |

— : no engine path leaves a revisionless item `proposed`, `superseded` or
`rejected`; `createItem` and `_set_status` write only `draft`, `deprecated` and
`approved`. So the `rejected` row refuses no creation.

**Why this graph.** It is the smallest that closes both faces, and it is
ADR-0032's own condition. Face 1 is refused by rules 1 and 2; its in-place form,
`upsertRevision` from `rejected` to `approved`, by rule 1. Face 2 is refused by
rule 1 at `_set_status`, which runs before the operation writes its relation
(`migration_engine.py:516-531`). It costs the 4 tests that leave `rejected` and
the 3 constructions that restore from `draft` (*What was measured*). This graph
itself was never run. Rule 1 is G-min. Rule 2's cost is read off
G-strict-exempt's per-node list: that run admitted self-transitions, as rule 2
does, and in Addendum 2's census table, which counts moves that change the
status, `restoreItem` starts only from `deprecated` and `draft`.

### 2. What it claims, and what it does not

**Under this graph, neither of the migration engine's two status writers,
`_set_status` and `_upsert_revision`'s item write, moves an item out of
`rejected`.** Since they are the only writers (*Context*), the refusal holds
whichever tool or person drafted the operation, as #272's second comment says.

Out of its reach:

- **What is served.** `SURFACEABLE_STATUSES` (`domain/enums.py:213`) governs
  the read gates, unchanged here. `addRelation` writes no status, so a relation
  naming a `rejected` item is outside this graph; what a chain walk admits is
  ②'s ADR's (#273).
- **What a tool stages.** `knowledge.generateMigrationDraft` stays ADR-0032's.
  This graph is the apply-time seat ADR-0032's item 3 names; re-admitting
  `restoreItem` to that tool still needs its item 2, a wire-required `reason`,
  and the tool-side refusal, which item 3 still owes "whichever lands first".
- **What is served until an apply succeeds.** Decision 4's engine-version bump
  reaches the build path only: "nothing at open reads `engine_version`"
  (ADR-0039 decision 6). A refused apply returns before it publishes
  (`cli/commands.py:2786-2798`, ahead of `:2838-2845`; read from source, not
  run), so `active.json` keeps naming the state the earlier engine built, and
  that state is served until an apply succeeds. The serve-path check is
  [#853](https://github.com/theurian/theurian/issues/853)'s.

### 3. The refusal: error shape and exit code

A new `MigrationError` subtype naming the migration, the item, the prior status,
the new one and the operation. It is refused with `EXIT_STATE_ERROR` 4, like
every `MigrationError` on the load path (`cli/commands.py:141-149`). **This
record does not claim that the engine-time refusal under `migrate apply` reaches
4**: D1b's DoR verifies that, by running it, through the clause the comment at
`cli/commands.py:2777` names. Its remedy never tells the operator to edit a
landed migration.

### 4. Corpus pre-validation

- **Enforced on every replay.** The check is in the engine, so it runs wherever
  the engine replays a set: `migrate apply`, and the replays ADR-0040 decision 5
  lists.
- **`migrate validate` names the offending migration and transition**, since it
  replays through the same pipeline and the refusal carries both. How validate
  *grades* it is [#1056](https://github.com/theurian/theurian/issues/1056)'s:
  today an engine-time refusal reaches it as text in `permissiveMovesUnavailable`
  with `valid` true and exit 0. The transition refusal is a fifth member of that
  class and is not split from it.
- **No exemption for landed history.** A landed migration now illegal refuses
  the replay, and no later migration cures it: the check is per operation, so
  the replay stops there, unlike ADR-0040 decision 5's whole-set guard, which a
  later `removeRelation` cures; and a landed migration is frozen (FR-K5).
  Exemption machinery is YAGNI until a real corpus fails; the first that does
  is an amendment to this ADR. Corpora in other repositories cannot be measured
  from here.
- **D1b bumps `MIGRATION_ENGINE_VERSION`**, a state-hash input
  (`domain/state.py:130-133`), and that is what makes the previous bullet true.
  Without it, `migrate apply` would reuse a trusted state database whose hash is
  unchanged (`cli/commands.py:2703-2710`), and a history an earlier engine
  applied would never be replayed under the check. With it, every project's
  hash changes, so an operator whose landed history holds a now-illegal move is
  refused at the first apply after upgrading, and `migrate validate` names the
  migration and the transition (above, with #1056's caveat). ADR-0040 decision
  5's guard took no bump and shipped with `SCHEMA_VERSION` 5, which changed
  every hash; this check ships with no schema change. ADR-0039 decision 6
  sends a change whose effect reaches `status` to the ADR-first route, which is
  why this record decides the bump.
- **The dogfood corpus applies, measured.** Its apply makes 87 status checks,
  26 first revisions and 61 later revisions declaring `approved` over
  `approved`, and it applied under G-min (*What was measured*). It holds no
  `restoreItem` or `deprecateItem` and no status but `approved`; the key below
  prints nothing.

```sh
git grep -n -P 'status: (?!approved)|op: (deprecateItem|restoreItem)' e11ece59 -- .theurian/migrations
```

## Consequences

### Positive

- **Both faces close at the writer:** no operation the engine applies moves an
  item out of `rejected`.
- **`restoreItem` readmits only what `docs/protocol/migrations.md:86` says it
  undoes**, a deprecation.

### Negative

- **A now-illegal landed history is refused at the first apply after upgrading
  and has no cure inside the format** (decision 4). Until an apply succeeds,
  the state the earlier engine built is still served (decision 2).
- **Every project's state is rebuilt** at its first apply after the bump.
- **`migrate validate` calls such a set valid** until #1056 decides.
- **It is a breaking change:** sets that apply today are refused.

### Neutral

- `SpecificationStatus` is a different enum, outside this graph.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **B: G-mid, corrected.** `rejected` and `superseded` terminal, keeping approved→rejected (ADR-0024 decision 5) and draft→deprecated (a create-only deprecation) | As drafted it failed 39 tests, 31 of them on those two moves. The corrected graph was not run: about 8 is an estimate, which D1b re-measures. No recorded finding asks for `superseded` to be terminal, and it would refuse superseded→approved by `upsertRevision`, which the control run exercises |
| **C: G-strict, first revisions exempt.** Only the forward lifecycle | Refuses deprecated→approved, so it breaks `restoreItem`, a shipped operation: 85 tests fail on that move, 53 of them by `restoreItem`. Without the exemption it refuses the dogfood corpus at its first item |
| **Refuse `restoreItem` over `approved` too**, reading ADR-0032's "only over a `DEPRECATED` item" literally | It refuses a no-op, which readmits nothing. Whether a set applies at all would then depend on its replay order, a restore replaying before the deprecation it undoes, which is T-28 and T-29's ground. The probe's control run makes 221 such restores, in 35 tests across 4 files, none of them a readmission |
| **Exempt landed history** | YAGNI until a real corpus fails (decision 4) |
| **No engine-version bump** | "No exemption for landed history" would be false for every state an earlier engine built, which is reused while its hash is unchanged (decision 4) |
| **Refuse only where a tool stages the operation** | A hand-written migration reaches the engine without it. ADR-0032's item 3: a tool-side refusal "does not substitute for" apply-time enforcement |

## Compliance

**This ADR ships no behaviour.** Every item below is owed by D1b, #272's
implementation, after the core-v0.7.0 tag and on its own DoR, except item 9.

Still owed, with the issue or slice that will satisfy it:

1. **The domain constant** holding decision 1's table, as the roadmap's Phase D
   *Schema* row plans.
2. **The engine check** in `_set_status`, before `deprecateItem`'s relation
   write, and in `_upsert_revision`'s item-status write, raising decision 3's
   subtype.
3. **Exit 4 under `migrate apply`**, run, not read (decision 3).
4. **The measurements still open:** the dogfood corpus under the enforcing
   engine, and B's estimate.
5. **The suite.** G-min's 4 tests move an item out of `rejected` and change
   with the check. Three constructions build an approved revisionless item by
   `createItem` then `restoreItem`, a restore from `draft`, which rule 2
   refuses: `tests/integration/test_revisionless_endpoint.py`, the revisionless
   cases of `tests/integration/test_knowledge_trace.py`, and
   `tests/integration/test_index_secret_scan.py`. Under decision 1 that state
   stays reachable as `createItem`, `deprecateItem`, `restoreItem`.
6. **The records.** `docs/protocol/migrations.md:86`'s wording, and every
   record saying no check exists or that `createItem` then `restoreItem` leaves
   an item approved, among them `docs/roadmap.md:179`, ADR-0032 `:1666` and
   `:2211`, ADR-0038 `:519`, ADR-0040 `:1429` and
   `application/proposal_service.py:360-361`. This key finds them, with
   unrelated lines and this record:
   `git grep -n -i -E 'no transition|from any (prior )?status|createItem.{0,40}restoreItem|transition graph is enforced' -- docs packages/theurian-core/src`
7. **The CHANGELOG**, under `#### Changed`, marked BREAKING.
8. **The `MIGRATION_ENGINE_VERSION` bump** (decision 4).
9. **[#1056](https://github.com/theurian/theurian/issues/1056)** decides how
   `migrate validate` grades the transition refusal, a fifth member of its class
   (decision 4).
10. **A claims pin for this record**, both directions: a prose side that fails
    when *Context* or decision 1's table drifts, and a fact side derived from
    the constant and from `KnowledgeStatus` that fails when either moves.
