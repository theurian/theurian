# ADR-0041: The status-transition graph, enforced at migration apply

- Status: accepted
- Date: 2026-12-20
- Deciders: Theurian maintainers
- Requirements: FR-K2, FR-K3, FR-K4, FR-K5
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 1 — enforcing
  the status transition graph
  ([#272](https://github.com/theurian/theurian/issues/272))
- Situates against [ADR-0032](0032-the-write-intent-mcp-tool-surface.md) (the
  `restoreItem` readmission condition, which this record does not discharge,
  and #272 named as the owner of its enforcement),
  [ADR-0024](0024-a-purge-is-a-build.md) decision 5 (the in-place status
  change), [ADR-0039](0039-closed-set-extension-compatibility.md) decision 6
  with [ADR-0040](0040-traceability-representation-and-edge-sources.md)
  decision 5 (an engine refusal over a replayed set), and
  [#853](https://github.com/theurian/theurian/issues/853) (the serve path's
  engine check, a precondition here)

**This ADR records a decision and ships no code.** Its implementation, called
D1b in the Phase D plan, lands after the core-v0.7.0 tag and closes #272
(*Compliance*).

> **Amended 2026-12-30: D1b implements decisions 1 to 4
> ([PR #1344](https://github.com/theurian/theurian/pull/1344)).** The paragraph
> above, *Context*'s "No transition check exists" and *Compliance*'s "Still
> owed" describe the state before it, and keep their sentences.
>
> - **Items 1, 2, 5 and 8.** `TERMINAL_STATUSES`, `StatusTransitionError` raised
>   by both writers, and `MIGRATION_ENGINE_VERSION` 2, which ADR-0039's Amendment 10 records;
>   `tests/unit/test_migration_engine.py` drives each writer from every status.
>   Decision 1's 4 tests are rebuilt as three cases of
>   `test_permissive_move_report.py::test_a_rejection_that_a_later_write_would_undo_is_refused_instead_of_reported` and
>   `test_accept_status_floor.py::test_accept_refuses_a_proposal_that_would_move_a_rejected_item_naming_the_transition`.
> - **Item 3.** `tests/integration/test_status_transition_refusal.py`: exit 4,
>   the subtype's remedy and the served state unchanged, per writer.
> - **Item 4.** At `d4641090`, rule 1 over the whole non-e2e suite failed
>   decision 1's 4 tests, as at `724c2e7a`, and the environmental
>   `test_bare_install`; all 7 moves out of `rejected` it logged were theirs
>   (D1b's DoR). `test_root_corpus_applies.py` applies the dogfood corpus under
>   the check. B's estimate is declined: B is rejected, and no decision rests on it.
> - **Item 6.** By `git grep -n restoreItem -- packages/theurian-core/src docs`
>   and item 6's key: ADR-0032, `docs/roadmap.md`,
>   `docs/protocol/migrations.md`, T-28 and comments in three `application/` modules.
> - **Items 7 and 10.** The CHANGELOG's `### Changed`, the file's own level, and
>   `tests/unit/test_adr_0041_claims.py`. **Item 9** stays #1056's, **item 12** unchanged.
> - **Item 11.** Discharged by #1329:
>   `test_engine_version_at_open.py::test_no_tool_serves_from_a_state_another_engine_built`
>   has each surface item 11 names refuse a state one engine version below and
>   one above, `current_item` through `knowledge.proposeChange`. The refusal is
>   not identical both ways: its type and its first sentence's form are, but
>   since #1337 its cure follows the direction, which a downgrade inverts (#1338).
>
> Decision 2's *pre-upgrade state* is closed for a daemon of this build by #1329's
> check at open (`test_get_search_status_and_propose_change_refuse_an_older_engines_state_until_apply_rebuilds_it`).
> A `core-v0.7.0` daemon reads no `engine_version` (D1b's DoR, measured): until
> restarted, it serves each project's pre-upgrade state up to its first
> successful apply, which a wedged project reaches through the cure below, so decision 4's "serves
> no knowledge content" needs that restart.
>
> **Decisions 3 and 4's cure.** They name amending or rewriting the history as the cure,
> and the wedge as lasting until then. `StatusTransitionError`'s remedy names it: edit
> the refused migration, or remove it if that move is all it does and no migration names
> it in `dependsOn`, then commit the change and run `theurian migrate apply`. Removal is
> narrowed because a dependent whose `dependsOn` drops the removed id can replay ahead
> of a migration it depended on transitively. Where the refused migration was already
> applied, by an earlier build or by this one before a rejection that replays ahead of
> it, by a smaller id in the same round (T-29 residual 1) or in an earlier Kahn round,
> was merged or committed, an edit alone trips the applied-migration checksum guard and
> the removal the missing-file guard. The remedy adds deleting `.theurian/state/` before
> that apply, which rebuilds the state, and the wedge lasts until that cure.
> `test_status_transition_refusal.py::test_a_refused_migration_that_was_applied_is_cured_by_the_remedy_and_a_state_rebuild`
> runs an in-place `upsertRevision` applied by the earlier build, as engine version 1
> with the check off, and by this one before a smaller-id rejection is added, with each
> cure, the edit with an applied dependent N and the removal with none: the apply
> exits 4 with that remedy, the cure alone exits 4 with `checksum` in its error,
> `no longer present` for the removal, and after the deletion the apply exits 0 with the
> item `rejected`. `::test_a_depended_on_removal_is_refused` removes it unapplied while
> N names it: the apply exits 4 with `depends on unknown migration` in its error.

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

ADR-0032 conditions readmitting `restoreItem` to
`knowledge.generateMigrationDraft` on, among other things, "**A
transition-aware refusal** — restore admitted only over a `DEPRECATED` item"
(`0032-the-write-intent-mcp-tool-surface.md:1719-1720`), and names #272 "the
status-transition-graph ADR candidate that owns the enforcement" (`:1724-1726`).

### What was measured

**Every count of test results or status checks in this record comes from one of
two measurements.** *The probe* ran at `e11ece59` and is recorded in Addendum 2 of
the Phase D scoping census (`lane-records/phase-d/census-phase-d-2026-12-19.md`,
2026-12-19, a lane record kept outside this repository). *The run of A* is a
scratch measurement by PR #1267's round-one adversarial review, at `724c2e7a`,
with the probe's population, command and check, and A's predicate. A is the
graph the first draft of this record chose. The probe's recipe is the re-check
for both:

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

The graphs: G-min makes `rejected` terminal and is decision 1's rule; G-mid and
G-strict are the graphs behind *Alternatives* B and C; *-exempt* adds the
first-revision exemption; A is G-min plus a refusal of `restoreItem` from any
status but `deprecated` and its own, with the exemption.

| Count | What it counts | Where |
| --: | :-- | :-- |
| 69 | test modules in the population | Addendum 2, *Population* |
| 4 | tests failing under G-min, each on a move out of `rejected` | Addendum 2, *Results*, G-min |
| 85 | tests failing under G-strict-exempt on deprecated→approved, 53 of them by `restoreItem` | Addendum 2, *What the numbers say*, item 2 |
| 39 | tests failing under G-mid-exempt | Addendum 2, *Results*, G-mid exempt |
| 31 | of those 39, failing on approved→rejected or draft→deprecated | Addendum 2, *What the numbers say*, item 3 |
| 87 | status checks the dogfood apply makes, 26 first revisions and 61 approved over approved, all legal | Addendum 2, dogfood column, under G-min; the run of A, in `test_the_dogfood_corpus_reports_no_permissive_move` |
| 15 | nodes failing under A, 5 failed and 10 errors, in 5 files: G-min's 4, and 11 in the 3 files whose constructions restore from `draft` | the run of A |

## Decision

### 1. The graph: no move out of `rejected`

**An item's status never moves out of `rejected`. Every other move is legal,
every self-transition included.** The rule binds whichever operation writes the
status: `restoreItem`, `deprecateItem`, or `upsertRevision`, ADR-0024 decision
5's in-place re-declaration included.

| From | May move to |
| :-- | :-- |
| `draft` | any status |
| `proposed` | any status |
| `approved` | any status |
| `deprecated` | any status |
| `superseded` | any status |
| `rejected` | `rejected` only |

ADR-0024 decision 5's in-place moves — the item's current revision re-declared
with only `status` changed (`application/migration_body_guards.py:103-105`) —
stay legal from every status but `rejected`;
`test_an_in_place_status_change_may_re_declare_its_own_body`
(`tests/unit/test_migration_engine.py:1755`) applies one, approved to rejected.

**Creation needs no rule of its own.** A revisionless item is `draft`,
`deprecated` or `approved`, since `createItem` and `_set_status` write no other
status, so an `upsertRevision` onto an item with no current revision is never a
move out of `rejected`; an `upsertRevision` that finds no item has no prior
status.

**Why this rule.** It alone closes both #272 faces, because both start from
`rejected`: face 1's `restoreItem` and its in-place form, `upsertRevision` from
`rejected` to `approved`; and face 2's `deprecateItem`, refused at
`_set_status` before the operation writes its relation
(`migration_engine.py:516-531`). It is G-min, which the probe ran: over its
69-module population exactly these 4 tests failed, each moving an item out of
`rejected`. That is the population's cost; the whole suite's is owed
(*Compliance*, item 4):

- `tests/integration/test_permissive_move_report.py::test_an_in_place_withdrawal_by_upsert_is_what_an_accepted_update_is_reported_undoing[rejected]`
- `tests/integration/test_permissive_move_report.py::test_a_retired_to_retired_write_does_not_displace_the_withdrawal_an_update_is_reported_undoing[deprecate-then-reject]`
- `tests/integration/test_permissive_move_report.py::test_a_retired_to_retired_write_does_not_displace_the_withdrawal_an_update_is_reported_undoing[reject-then-deprecate]`
- `tests/integration/test_accept_status_floor.py::test_accept_refuses_a_proposal_that_would_readmit_a_retired_item[rejected]`

### 2. What it claims, and what it does not

**Under this rule, neither of the migration engine's two status writers,
`_set_status` and `_upsert_revision`'s item write, moves an item out of
`rejected`.** Since they are the only writers (*Context*), the refusal holds
whichever tool or person drafted the operation, as #272's second comment says.

Out of its reach:

- **What is served.** `SURFACEABLE_STATUSES` (`domain/enums.py:213`) governs
  the read gates, unchanged here. `addRelation` writes no status, and a
  `deprecateItem` of X whose `supersededBy` names a `rejected` R moves X, not
  R, so it stays legal: a relation naming a `rejected` item is outside this
  rule, and what a chain walk admits is ②'s ADR's (#273).
- **ADR-0032 item 1's apply-time half is declined.** Item 1 asks for "restore
  admitted only over a `DEPRECATED` item". At apply that rule carries no
  readmission property: `upsertRevision` reaches `approved` from every status
  but `rejected`, and `deprecateItem` then `restoreItem` routes around it
  (*Alternatives*, A). Item 1 therefore remains a precondition that any future
  readmission of `restoreItem` to `knowledge.generateMigrationDraft` must
  satisfy on the tool side, and `restoreItem` stays out of that tool,
  unchanged. No slice plans that readmission, so no issue is filed. This rule
  is the apply-time enforcement item 3 seats in Phase D; item 1's tool-side
  refusal is still owed, as item 3 says, "whichever lands first".
- **The pre-upgrade state, without #853.** Decision 4's engine-version bump
  reaches the build path only: "nothing at open reads `engine_version`"
  (ADR-0039 decision 6). A refused apply returns before it publishes
  (`cli/commands.py:2786-2798`, ahead of `:2838-2845`; read from source, not
  run), so `active.json` keeps naming the state the earlier engine built.
  #853 closes that on the serve path, and is a precondition of D1b
  (decision 4).

### 3. The refusal: error shape, exit code and reach

A new `MigrationError` subtype naming the migration, the item, the prior status,
the new one and the operation. It is refused with `EXIT_STATE_ERROR` 4, like
every `MigrationError` on the load path (`cli/commands.py:141-149`). **This
record does not claim that the engine-time refusal under `migrate apply` reaches
4**: D1b's DoR verifies that, by running it, through the clause the comment at
`cli/commands.py:2777` names. Its remedy says that no later migration cures the
refusal, and names the cure, which is outside the format: changing the refused
migration, or, once it has landed, amending or rewriting the history
(decision 4).

**The refusal reaches no MCP surface.** No module under `mcp/` or `daemon/`
names the replay pipeline: the key below prints nothing, and over all of
`packages/theurian-core/src` it lists 12 files, 5 of them under `cli/`. The MCP
proposal root passes `rehearse=_accept_is_unreachable` (`mcp/tools.py:2121`),
and its `current_item` is a scoped store read
(`application/proposal_service.py:888-892`).
Only CLI operators see the refusal, and they hold the migration files already.
A future MCP path that replays a set would make it an existence-and-status
oracle for a withheld item (*Compliance*).

```sh
git grep -l -P '\b(apply_migration_set|rehearse_migration_set|MigrationEngine)\b' -- packages/theurian-core/src/theurian/mcp packages/theurian-core/src/theurian/daemon
```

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
- **No exemption for landed history.** A landed migration that is now illegal
  refuses every replay of the set, and no later migration cures it: the check
  is per operation, so the replay stops there, unlike ADR-0040 decision 5's
  whole-set guard, which a later `removeRelation` cures, and every later
  migration replays into the same refusal, so none lands. The project is
  wedged, with no cure inside the format until its history is amended or
  rewritten (decision 3); a landed migration is frozen (FR-K5). Exemption
  machinery is YAGNI until a real corpus fails; the first that does is an
  amendment to this ADR. Corpora in other repositories cannot be measured from
  here.
- **D1b bumps `MIGRATION_ENGINE_VERSION`**, a state-hash input
  (`domain/state.py:130-133`). The hash already covers every migration's id and
  checksum, the bodies and the schema version (`:111-128`), so a new migration,
  a changed body or a schema change already builds a fresh database by a full
  replay under the check, and `migrate validate`, `propose accept` and the
  other replays ADR-0040 decision 5 lists, OKF import's among them, replay
  regardless. **The bump closes only the unchanged-set window**: without it,
  `migrate apply` keeps reusing the trusted state whose hash is unchanged
  (`cli/commands.py:2703-2710`) until the set next changes; with it, the
  refusal comes at the first `migrate apply` after the upgrade. ADR-0040
  decision 5's guard took no bump and shipped with `SCHEMA_VERSION` 5, which
  changed every hash; this check ships with no schema change. ADR-0039 decision
  6 sends a change whose effect reaches `status` to the ADR-first route, which
  is why this record decides the bump.
- **#853 is a precondition of D1b.** Its "Due before" names "any slice using
  ADR-0039's engine-version path", and D1b moves the engine version. With #853
  in the shape it records, refusing the whole store on a mismatch, **every
  project serves no knowledge content between the upgrade and its first
  successful apply**.
  The precedent is `_assert_schema_version`
  (`infrastructure/sqlite/connection.py:1095`), which already refuses the whole
  store at open on an unsupported schema version. The code review's objection,
  that this takes every project offline until its next apply, is answered by
  that precedent rather than dismissed: a schema change already does the same.
  **For a wedged project the window is unbounded**: it serves no knowledge
  content until its history is amended or rewritten.
- **The dogfood corpus applies, measured**, under G-min in the probe and under
  A in the run of A: 87 checks, all legal (*What was measured*). It holds no
  `restoreItem` or `deprecateItem` and no status but `approved`; the key below
  prints nothing.

```sh
git grep -n -P 'status: (?!approved)|op: (deprecateItem|restoreItem)' e11ece59 -- .theurian/migrations
```

## Consequences

### Positive

- **Both faces close at the writer:** no operation the engine applies moves an
  item out of `rejected`.
- **One rule, one comparison:** D1b's check refuses a prior status of
  `rejected` with any other new one, and over the probe's 69 modules it costs
  the 4 tests above.

### Negative

- **Every project serves no knowledge content between the upgrade and its
  first successful apply**, and every project's state is rebuilt then
  (decision 4).
- **A project whose landed history holds a now-illegal move is wedged:** every
  apply is refused, it serves no knowledge content, and it has no cure inside
  the format (decisions 3 and 4).
- **`migrate validate` calls such a set valid** until #1056 decides.
- **It is a breaking change:** sets that apply today are refused.
- **`restoreItem` stays out of `knowledge.generateMigrationDraft`** (decision 2).

### Neutral

- `SpecificationStatus` is a different enum, outside this rule.

## Alternatives considered

| Alternative | Why rejected |
| :-- | :-- |
| **A: restore admitted only over `deprecated`**, ADR-0032's item 1 at apply, which the first draft of this record chose | It carries no readmission property. Under A, `superseded` → `deprecateItem` → `restoreItem` applied and ended `approved`, and `createItem` → `deprecateItem` → `restoreItem` left an approved revisionless item (the adversarial review, on A's perturbation); an `upsertRevision` re-declaration reaches `approved` from every status but `rejected` anyway. Run as a whole, A failed 15 nodes in 5 files, 11 of them in the 3 files whose constructions restore from `draft`, a cost this rule does not pay |
| **B: G-mid, corrected.** `rejected` and `superseded` terminal, keeping approved→rejected (ADR-0024 decision 5) and draft→deprecated (a create-only deprecation) | As drafted it failed 39 tests, 31 of them on those two moves. The corrected graph was not run: about 8 is an estimate, which D1b re-measures. No recorded finding asks for `superseded` to be terminal, and it would refuse superseded→approved by `upsertRevision`, which the control run exercises |
| **C: G-strict, first revisions exempt.** Only the forward lifecycle | Refuses deprecated→approved, so it breaks `restoreItem`, a shipped operation: 85 tests fail on that move, 53 of them by `restoreItem`. Without the exemption it refuses the dogfood corpus at its first item |
| **Exempt landed history** | YAGNI until a real corpus fails (decision 4) |
| **No engine-version bump** | "No exemption for landed history" would be false for every state an earlier engine built, which is reused while its hash is unchanged (decision 4) |
| **Withdraw `active.json` on a transition refusal**, in place of #853 | Weaker: it acts only when an apply runs and is refused, so a project that never applies after upgrading keeps serving the earlier engine's state, and it leaves every other engine-version mismatch #853 records open |
| **Refuse only where a tool stages the operation** | A hand-written migration reaches the engine without it. ADR-0032's item 3: a tool-side refusal "does not substitute for" apply-time enforcement |

## Compliance

**This ADR ships no behaviour.** Every item below is owed by D1b, #272's
implementation, after the core-v0.7.0 tag and on its own DoR, except items 9,
11 and 12, which the issue or record they name owns.

Still owed, with the issue or slice that will satisfy it:

1. **The domain constant** holding decision 1's rule, as the roadmap's Phase D
   *Schema* row plans.
2. **The engine check** in `_set_status`, before `deprecateItem`'s relation
   write, and in `_upsert_revision`'s item-status write, raising decision 3's
   subtype.
3. **Exit 4 under `migrate apply`**, run, not read (decision 3).
4. **The measurements still open.** Rule 1 over the whole non-e2e suite, not
   the probe's population: 55 test modules outside it name `rejected` (of the 89
   `git grep -l -i rejected 724c2e7a -- ':(glob)**/test_*.py'` lists),
   and a status a test builds from a template, such as
   `tests/integration/test_index_fallback.py:1456`'s, escapes the population's
   key. Also the dogfood corpus under the enforcing engine, and B's estimate.
5. **The suite.** The 4 tests decision 1 names move an item out of `rejected`
   and change with the check, with whatever item 4's run adds.
6. **The records.** `docs/protocol/migrations.md:86` calls `restoreItem` "Undo a
   deprecation", a restriction this rule does not make; ADR-0032 `:1722-1726`,
   which names #272 the owner of item 1's enforcement, gains a pointer that this
   record declined item 1's apply-time half, and why (decision 2); and every
   record saying no check exists, among them `docs/roadmap.md:179`, ADR-0032
   `:1666` and `:2211`, and `application/proposal_service.py:360-361`. This key
   finds the last, with this record's own lines:
   `git grep -n -i -E 'no transition|from any (prior )?status|transition graph is enforced' -- docs packages/theurian-core/src`
7. **The CHANGELOG**, under `#### Changed`, marked BREAKING.
8. **The `MIGRATION_ENGINE_VERSION` bump** (decision 4).
9. **[#1056](https://github.com/theurian/theurian/issues/1056)** decides how
   `migrate validate` grades the transition refusal, a fifth member of its class
   (decision 4).
10. **A claims pin for this record**, both directions: a prose side that fails
    when *Context* or decision 1's rule drifts, and a fact side derived from
    the constant and from `KnowledgeStatus` that fails when either moves. Its
    fact side also holds decision 3's key, so an MCP path that replays a set
    goes RED and cannot ship without answering the existence-and-status oracle.
11. **[#853](https://github.com/theurian/theurian/issues/853), before D1b**
    (decision 4), with the acceptance D1b relies on. #853's recorded fix shape
    and test frame only an older Core reading a database a newer build wrote,
    with an unknown member; this record needs the reverse direction, with the
    vocabulary unchanged. A state database whose
    `schema_metadata.engine_version` differs from `MIGRATION_ENGINE_VERSION`,
    in either direction and with an identical vocabulary, is refused at open by
    every knowledge tool: `knowledge.search` (ranked and substring),
    `knowledge.get`, `knowledge.trace`, `knowledge.status` and the draft-only
    `current_item`. A test pairing an engine-N database with an engine-N+1
    daemon proves it. The check sits at the store open, where
    `_assert_schema_version` runs (`infrastructure/sqlite/connection.py:988`),
    not in `_resolve` and not on `active.json`: PR #1267's round-two
    adversarial run showed that only an open-time refusal stops search's
    ranked path, since `ResultGate.admit` opens the store before it reads any
    index content. The condition is owed on #853 as an added acceptance.
12. **ADR-0032 item 1** (`0032-the-write-intent-mcp-tool-surface.md:1719-1720`):
    its apply-time half is declined here (decision 2), and it remains the
    tool-side precondition for readmitting `restoreItem` to
    `knowledge.generateMigrationDraft`, which no slice plans.
