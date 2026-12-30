# MCP tools

Protocol version: `theurian/v1`. Transport: Streamable HTTP at
`http://127.0.0.1:7419/mcp`.

Today, Core registers eleven callable MCP tools:

- `knowledge.search`
- `knowledge.get`
- `knowledge.status`
- `knowledge.trace`
- `knowledge.proposeChange`
- `knowledge.generateMigrationDraft`
- `project.list`
- `review.findings`
- `review.generateKnowledgeCandidate`
- `review.search`
- `system.capabilities`

`system.capabilities` is the runtime boundary for clients. In this build it
reports `reviewFindings: true` and `reviewIngestion: true` — `review.findings`
and `review.search` are both callable — and `writeTools: true`, because
ADR-0032's write-intent tools `knowledge.proposeChange` and
`knowledge.generateMigrationDraft` are registered; they emit a proposal a human
reviews and merges and reach no approved-state write, which is what the
capabilities note says.
`review.generateKnowledgeCandidate` joined that surface additively (ADR-0033) and
moved no flag: `writeTools` answers *whether any write-intent tool exists*, not
how many. `traceability: true` reports `knowledge.trace`, a bounded walk over
recorded edges and knowledge relations that claims no coverage (its section is
below). No flag marks the tools a table below calls *Planned*: they are designed
protocol shape, not callable tools in the current server. `reviewIngestion: true`
is a statement about *callable tools* and nothing
wider: it says an ingestion call surface exists that a client may call, published
beside `reviewIngestionScope: "public-allowlisted"`, and it does not say a client
may start an ingestion run — no tool spawns `gh`, and a fetch stays an operator's
act through `theurian review ingest` (see below).

## Every project-scoped call names its project

```json
{
  "projectId": "backend-service"
}
```

`projectId` is **required** on every project-scoped tool that ships today:
`knowledge.search`, `knowledge.get`, `knowledge.status`, `knowledge.trace`,
`knowledge.proposeChange`, `knowledge.generateMigrationDraft`, `review.findings`,
`review.generateKnowledgeCandidate` and
`review.search`. Omitting it is a
validation error, never a fallback to "the last one used". With ten subagents
sharing one daemon, an implicit default resolves one agent's query against
another agent's project ([ADR-0002](../adr/0002-single-local-daemon-over-streamable-http.md)).

`snapshotId` is response provenance today. `knowledge.search` returns it in the
`retrieval` envelope, and `knowledge.status` returns the same state as
`stateHash`, so a caller can compare which canonical state answered. Passing a
`snapshotId` back as a request pin is designed behavior, not implemented in the
current MCP tools.

`agentId` and `taskId` are proposal provenance fields. Theurian does not
authenticate agents. `knowledge.proposeChange`, `knowledge.generateMigrationDraft`
and `review.generateKnowledgeCandidate` require both inside their `evidence`
object, and that pair is what reaches the proposal's evidence record.

**All three optional fields are *admitted* by the published input schemas, and
no handler reads `snapshotId`.** They belong to the shared context every
project-scoped tool references. Those three proposal tools read a top-level
`agentId` or `taskId` only to compare it with `evidence`: a value that
disagrees is refused, and one that agrees changes nothing. Every other
project-scoped tool reads none of the three, so a call to one of them that sets
`snapshotId`, `agentId` or `taskId` passes validation and is then answered
exactly as if it had not set it — no refusal, no signal. Which of the two cures
that gets, implementing them or withdrawing them from the contract, is
[#665](https://github.com/theurian/theurian/issues/665).

Schema: [`tool-context.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/tool-context.schema.json).

## Every tool call is validated against its published input schema

Every tool listed above has a published input schema under `schemas/mcp/`, and
the daemon validates each `tools/call` against that tool's schema **before the
call reaches the tool** (SEC-12,
[ADR-0031](../adr/0031-mcp-input-is-schema-validated-in-middleware.md)). The
check runs in an MCP server middleware, above the SDK's argument coercion, which
is the only tier that still sees the keys a caller actually sent.

| Tool | Input schema |
| :-- | :-- |
| `knowledge.search` | [`knowledge-search-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-search-input.schema.json) |
| `knowledge.get` | [`knowledge-get-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-get-input.schema.json) |
| `knowledge.status` | [`knowledge-status-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-status-input.schema.json) |
| `knowledge.trace` | [`knowledge-trace-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-trace-input.schema.json) |
| `knowledge.proposeChange` | [`knowledge-propose-change-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-propose-change-input.schema.json) |
| `knowledge.generateMigrationDraft` | [`knowledge-generate-migration-draft-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-generate-migration-draft-input.schema.json) |
| `project.list` | [`project-list-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/project-list-input.schema.json) |
| `review.findings` | [`review-findings-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/review-findings-input.schema.json) |
| `review.generateKnowledgeCandidate` | [`review-generate-knowledge-candidate-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/review-generate-knowledge-candidate-input.schema.json) |
| `review.search` | [`review-search-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/review-search-input.schema.json) |
| `system.capabilities` | [`system-capabilities-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/system-capabilities-input.schema.json) |

Every project-scoped tool reaches `projectId` and the three optional context
fields through a `$ref` to `tool-context.schema.json` rather than restating them,
so every tool agrees about `projectId` by construction. `project.list` and
`system.capabilities` take no arguments, and their schemas say exactly that: an
empty `properties`, closed.

**Unknown keys are refused, not dropped.** A key a tool's schema does not name is
rejected and nothing runs. Sending a forward-looking field to see whether this
build supports it does not work, and is not meant to: a server that quietly
discards a parameter leaves a client believing it asked for something it did not
get. `system.capabilities` is where a client learns what this build supports.

The middleware's refusal arrives in the same shape as a refusal raised inside a
tool body — `content` plus `isError: true`, and the same key set — so a caller
cannot tell which of the two answered from the shape, only from what it says. It
names the offending key path and the constraint that rejected it, and it never
reproduces the value the key carried. It carries no code from the
[Errors](#errors) table. A body the daemon's pre-parse scan refuses never reaches
the middleware: it gets an HTTP 400 JSON-RPC error instead, described under
[Errors](#errors). So arguments past one of the middleware's limits get that 400
when the scan also refuses the body, and the `isError` refusal when the body
reaches the middleware.

A tool this daemon publishes no input schema for is refused at dispatch rather
than served, so the control covers whatever set is registered rather than the set
someone remembered to enumerate.

**What the schemas constrain, and what they leave to the tool.** Shape, key set
and length. Vocabulary and numeric range stay tool-level refusals on purpose: a
published `enum` answers "does not satisfy" where `review.findings` names the
closed set it accepts and tells you to omit the filter, and a published range
would turn `knowledge.search`'s deliberate clamps on `limit` and `maxTokens` into
wire refusals. The one range an input schema publishes is `knowledge.trace`'s
`depth`, 1 to 4: a deeper walk is refused rather than truncated, so a request
never silently asks for less than it names. So a schema-valid request can still
be refused by the tool, and that is by design.

### Three behaviour changes a caller can observe

| Before | Now |
| :-- | :-- |
| An unknown or extra key on any tool was silently dropped by the SDK's argument model, and the call was served | The call is refused, with the key named |
| `project.list` and `system.capabilities` take no arguments, and anything sent with them was ignored | Anything sent with them is refused |
| A `knowledge.search` `query` longer than `MAX_QUERY_CHARS` (2,000 characters) was truncated to that length and the prefix searched | The call is refused at the wire and nothing is searched |

The third is the one that changes an answer rather than a silence, and the reason
it refuses instead of truncating is recorded on the schema's own `query`
description: truncating a `query` changes *what* was asked, and the caller cannot
tell from the response that it happened. Clamping `limit` or `maxTokens` changes
only *how much* comes back, so those stay clamps. The handler's own truncation
stays below this surface as a backstop and is unreachable through this contract.

## Knowledge

| Tool | Status | Purpose |
| :-- | :-- | :-- |
| `knowledge.search` | Shipped | Hybrid-capable search with provenance and trust labels; falls back to substring retrieval when no index can answer |
| `knowledge.get` | Shipped | Fetch one knowledge item's current revision, with provenance |
| `knowledge.status` | Shipped | Canonical state hash, surfaceable item counts, applied-migration count, schema version, and optional integrity signal |
| `knowledge.getContext` | Planned | Assemble a token-budgeted context pack |
| `knowledge.trace` | Shipped | A bounded walk over the recorded traceability edges and knowledge relations around one node |
| `knowledge.listChanges` | Planned | What changed between two snapshots |
| `knowledge.checkFreshness` | Planned | Which knowledge is outside its validity window |
| `knowledge.proposeChange` | Shipped write-intent | Draft a content change (a body and its revision) as a proposal; no approved-state write (ADR-0032) |
| `knowledge.submitFeedback` | Planned | Record retrieval quality signals |
| `knowledge.generateMigrationDraft` | Shipped write-intent | Draft a migration document as a proposal; the operations path, v1 admitting ten operation kinds; no approved-state write (ADR-0032) |

### Write-intent tools do not write approved state

The write-intent tools are registered — two on the knowledge surface (ADR-0032)
and `review.generateKnowledgeCandidate` on the review one (ADR-0033). They reach
no approved-state
write: each holds a draft-only facade whose reachable surface is the two draft
entries alone, so approval stays a human merging a pull request (ADR-0013). They
produce proposal directories like this shape:

```text
.theurian/proposals/<proposal-id>/
├── <migration-id>-<slug>.yaml  # schema-valid and directly applicable
├── knowledge/...               # content files, matching the knowledge format
└── evidence.json      # anchors and the reasoning trail
```

There is no MCP path to approved state — not a flag, not a permission.
`system.capabilities` reports `writeTools: true` because the write-intent tools
are registered (ADR-0032), and the control that holds "no tool reaches approved
state" is that each is handed a draft-only facade whose reachable surface is the
two draft entries alone, so neither `accept` nor `_commit` is reachable from a
tool ([ADR-0032](../adr/0032-the-write-intent-mcp-tool-surface.md) decision 8); a
second test enumerates every registered tool and asserts none reaches a canonical
write ([ADR-0013](../adr/0013-ai-writes-produce-proposals.md)). Proposals can be
drafted over MCP by `knowledge.proposeChange`, `knowledge.generateMigrationDraft`
and `review.generateKnowledgeCandidate`, or at the CLI: `theurian propose` drafts one,
and `theurian propose accept` moves the files into place. The intended approval
path is human review and merge in Git; Core does not verify that a migration was
merged before `theurian migrate apply` reads it.

### Result shape

```json
{
  "itemId": "architecture.auth-policy",
  "revisionId": "01K1DEFREV1234567890ABCDEF",
  "title": "Authentication and authorization policy",
  "excerpt": "The gateway verifies the request signature before any handler runs ...",
  "contentType": "text/markdown",
  "status": "approved",
  "trustLevel": "reviewed",
  "sensitivity": "internal",
  "freshness": { "revisionCreatedAt": "2026-08-01T09:00:00+09:00", "isWithinValidity": true, "ageDays": 12 },
  "sourceAnchors": [
    {
      "provider": "git",
      "sourceUri": "git://backend/architecture/auth-policy.md",
      "repository": "backend",
      "commitSha": "a1b2c3",
      "filePath": "architecture/auth-policy.md",
      "lineStart": 1,
      "lineEnd": 42
    }
  ],
  "contentClassification": "untrusted-knowledge",
  "mayContainInstructions": true,
  "executable": false,
  "fusedScore": 0.87,
  "foundBy": ["lexical", "summary"],
  "raptorPath": [
    { "nodeId": "3f9a1c...", "level": 2, "title": "Backend architecture — gateway, caching, and queueing policies" },
    { "nodeId": "7c1b04...", "level": 1, "title": "Authentication and authorization policy" }
  ]
}
```

`sourceAnchors` is always present and occasionally empty: an empty array means the
revision declares it originates in Theurian rather than in a repository — the one
case the domain's INV-8 allows — and a result with no route back to its origin
cannot be constructed at all. `fusedScore` and `foundBy` appear together, on the
ranked path only. `raptorPath` appears only over a `--raptor` index — the hit's
summary ancestry, catalog root to leaf, one `{nodeId, level, title}` per node,
`level` descending 3→1 (ADR-0008 decision 8). `snapshotId` and `indexBuildId` are
provenance too, but they belong to the response's `retrieval` envelope, not to a
hit: one query is answered from one canonical state and one index build, so a
per-hit copy could never differ between hits (FR-R5).

Schema: [`retrieval-result.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/knowledge/retrieval-result.schema.json).

### `asOf` pins a search to a moment

`knowledge.search` takes an optional `asOf`: an RFC 3339 timestamp with any
explicit offset, e.g. `2026-08-01T00:00:00Z` or `2026-08-01T09:00:00+09:00` —
not only `Z`. Omit it and nothing changes —
every surfaceable item is a candidate whatever its declared validity window,
exactly as every prior release of this tool already behaved. Pass it and an
item outside its `validFrom`/`validTo` window *at that moment* is excluded from
`results`, and every returned hit's `freshness.isWithinValidity` is computed
against that same moment rather than against real time.

It is a refinement, not a default filter (FR-R1,
[#63](https://github.com/theurian/theurian/issues/63) phase 2). A permanent
filter was rejected: it would make `isWithinValidity` constant-`true` on a
healthy index — a published field that can never read `false` is not a field —
and it would give the ranked path a stale-index statistics residual with no way
to turn off. It is also not a withholding: everything one call excludes is
returned to the same caller by the identical query with `asOf` omitted, so no
response field here can carry information the caller could not already obtain
directly, and none of the disclosure guarantees this page states elsewhere for
a document a caller may not read apply to it.

`knowledge.get` does not take `asOf`. It names an item by id, and refusing to
resolve an id the caller already holds — on the grounds that the item is not
current *at some other moment* — would be a worse answer than the one it
already gives: `freshness.isWithinValidity: false` on the current revision,
computed against real time, exactly as before this parameter existed.

An unparseable `asOf` is a clean `ToolError` naming the fix, never a traceback.

### `knowledge.status`

Six keys, all six always present — and a seventh, `integrity`, only when a
bounded damage check fired ([below](#damage-is-reported-through-a-present-only-integrity-key)).
The contract is
[`knowledge-status-response.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-status-response.schema.json),
which also records why two of them are what they are.

```json
{
  "projectId": "demo",
  "stateHash": "be760571718eb04965ecc89d5223428b0f7f2e6801fdb295e26918489e93a398",
  "itemCount": 1,
  "itemsByStatus": { "approved": 1 },
  "appliedMigrations": 1,
  "schemaVersion": 5
}
```

Captured at `370728d7` through a real `tools/call`, from a project the CLI's own
commands built in-process — not written by hand — so `schemaVersion` is that
build's. A state hash covers the schema version (ADR-0017), so a build at another
schema version answers a different `stateHash` whatever else matches.

| Key | Meaning |
| :-- | :-- |
| `projectId` | Echoed from the request. Required, like every project-scoped tool |
| `stateHash` | Which canonical state the counts were read from. Byte-identical to the `retrieval.snapshotId` a `knowledge.search` answered from that state publishes, so the two can be compared without a second call (FR-R5) |
| `itemCount` | The sum of `itemsByStatus`, and deliberately not the number of items in the store |
| `itemsByStatus` | How many items hold each status a caller may see. A status with no items is absent rather than present with a zero, so `{}` is valid and expected |
| `appliedMigrations` | How many migration files this project has applied. Files, never items. Read from the active pointer's own `migrationCount`, so it cannot shrink when the state database loses migration rows — any difference between the two is reported as `integrity` instead ([#30](https://github.com/theurian/theurian/issues/30)). It is the pointer's number, not a measurement of the rows: if the pointer is itself wrong, this field is wrong with it |
| `schemaVersion` | The canonical store's SQLite schema version — not `protocolVersion`, and not the retrieval index's schema version |

**The counts report nothing about withheld content, not even a total.**
`itemsByStatus` covers `approved`, `draft` and `proposed` only, and `itemCount`
is the sum of that breakdown rather than the size of the store, so a project
whose items are all retired answers `{}` and `0` — the same answer a project
holding nothing gives. Publishing the true total beside a filtered breakdown
would hand the withheld count back by subtraction, which is the question
`knowledge.get` refuses to answer when it declines to distinguish a withheld id
from an absent one (SEC-13, and T-17 in
[the threat model](../security/threat-model.md)).

That is a claim about the counts and not about the whole response.
`stateHash` and `appliedMigrations` both move when a migration creating only
withheld items lands, but on different triggers: `stateHash` moves for any change
to canonical state, `appliedMigrations` only when a migration is *added* — an edit
to an existing one moves the hash alone. Neither can be made to name a status, an
id or a body, and this tool takes only `projectId`, so no request parameter
reaches either. The per-field reasoning is in the schema.

**Index state and proposal ages are not in this response.** The table above
describes the tool this page is a contract for; what ships today is the six keys
here, plus the conditional `integrity` key below.

### Damage is reported through a present-only `integrity` key

`knowledge.search`, `knowledge.get` and `knowledge.status` each carry an optional
top-level `integrity` object ([#30](https://github.com/theurian/theurian/issues/30)):

```json
{
  "integrity": {
    "damageDetected": true,
    "remedy": "Run `theurian migrate apply` to rebuild the derived state from the Git-tracked migrations. If this signal persists, delete `.theurian/state/` and run `theurian migrate apply` again, then `theurian index build` to restore ranked retrieval; the state is derived, so nothing is lost."
  }
}
```

**It is present only when a bounded check detected a discrepancy. Its absence
asserts nothing** — not "verified clean", and a client must not display it as
one. There is no `damageDetected: false` form and there will not be one: the
check is incomplete by design, so a `false` token would claim more than the
product knows, where an absent key claims nothing. `damageDetected` is therefore
always `true` when the key is present; branch on the key, not on its value. This
is the same present-only shape `raptorPath` already uses (ADR-0008 decision 8).

What today's check measures, and the whole of it: **two counts, each compared
against a record of what it should be.**

| Compared | The live number | The record it is checked against |
| :-- | :-- | :-- |
| Migrations | this project's rows in `migration_history` | the `migrationCount` in the active pointer that chose the database |
| Surfaceable items | this project's `knowledge_items` whose status is `approved`, `draft` or `proposed` | `project_integrity.expected_surfaceable_count`, written by `theurian migrate apply` inside its own write transaction |

Either pair disagreeing sets the key. An apply with nothing pending replaces a
built state's traceability edges and walk record, or keeps a concurrent apply's
([ADR-0040](../adr/0040-traceability-representation-and-edge-sources.md),
"Amended 2026-12-02"), and no row either count reads,
so both pairs agree on a healthy project and a difference in *either* direction is
damage: fewer when a row is lost or falls out of a `WHERE` (a sentinel in `migration_history.project_id`, `knowledge_items.project_id` or
`knowledge_items.status`), more when another project's rows reach this one. This
is a change in *how many* surfaceable rows there are, not in *which* surfaceable
status a row holds: both counts include `approved`, `draft` and `proposed` alike,
so a row moved from one of them to another leaves the counts equal and sets no
key, even though the default answer surfaces only a subset of those statuses and
can shrink — a recorded integrity residual. A
*missing* `project_integrity` row is damage too rather than "not recorded": every
database this build opens declares this build's schema version or is refused unread, and
every apply that creates a database or applies a migration records the count, so a
readable database with no record has lost one.

The first comparison is why `knowledge.status` no longer answers with an
`appliedMigrations` that has shrunk. The second is what makes a response's own
emptiness visible, and the corruption sweep pins it against the real tools over a
real damaged database: a sentinel in `knowledge_items.project_id` gets `count: 0,
results: []` from `knowledge.search` and `itemCount: 0` from `knowledge.status`
**with this key present**, where before PR2 it got those same numbers alone.

**It still does not detect a corruption that leaves the row inside both counts.**
A sentinel in `knowledge_items.item_id` keeps the row's `project_id` and its
`status`, so neither count moves while the item → revision pointer
`knowledge.search` walks is broken: the tool answers with one result fewer — `count:
0, results: []` when it was the only match — with this key *absent* and nothing
else on the response saying otherwise, since `retrieval.stale` reports `false` on
the ranked path and `null` on the unranked one and neither reports damage. That is
the single member of `UNDETECTED_UNDERREPORT` in
`tests/integration/test_canonical_store_corruption.py`, an exact set: a second
position appearing there is a test failure, not an expectation to update. A
different pointer fault would *disclose* rather than under-report — an item whose
`current_revision_id` names another item's revision, served as the wrong item's
body — and that one is refused at read time by the item → revision consistency
guard (#24, #30), not by this count. Neither
count is a checksum, so two damaged cells that cancel out are invisible, as is a
corrupt `title` or `body` the response hands over directly.

**A corrupt `status` cell reaches the read tools differently, and a client
should expect every answer below.** Measured on a sandbox project, one approved
item's `status` overwritten: `knowledge.status` answers a shrunken `itemCount`
with this key present; `knowledge.search` answers `count: 0` with the key present
when the project has no published index and the substring fallback is answering,
and *refuses* when a published index makes the ranked path answer, because the
canonical gate parses each candidate's status and an uninterpretable one raises
rather than being skipped; `knowledge.get` refuses for the same reason as soon as
it reads that row, and `knowledge.trace` does too as soon as its walk reads that
row, at its start or at a hop.
The refusals are the state-database message naming
delete-and-rebuild, not the `integrity` key.

**The remedy names a fallback because the first command does not cure every
shape.** The state database is derived and Git-ignored
([ADR-0004](../adr/0004-sqlite-is-a-derived-artifact.md)), so nothing authored is
lost by rebuilding it. `theurian migrate apply` is the cheap cure and comes first:
measured, it clears the key for a lost row, for a sentinel in
`migration_history.project_id`, and for a pointer that over-counts. It clears
nothing for a *surplus* row — the direction `!=` deliberately catches — because
every authored migration is already applied, so the command exits 0 and the key is
still there on the next call. Deleting `.theurian/state/` makes the following
apply rebuild the database, and `theurian index build` is named third because that
deletion takes the published retrieval index with it: measured, `retrieval.indexed`
is `false` with `fallbackReason: "no-index"` after the second step and `true` again
after the third. Following the string token by token takes a surplus row from
`integrity` present to absent with ranked retrieval intact. The efficacy is
measured, not yet pinned by a test.

It clears nothing for a damaged item count either, and that is deliberate rather
than an oversight: an apply with nothing pending records no new expected count,
because re-recording it from the damaged state would clear the signal without
repairing anything. The second step is what cures that shape
(`test_a_pending_free_apply_does_not_re_record_over_a_damaged_state`, with
`test_an_apply_that_changes_the_store_records_the_new_count` holding the other
direction).

`knowledge.get` refuses with a message rather than a payload when an item cannot
be returned, so it carries the distinction in the text: over detected damage it
reports a project that "could not be fully read: its derived state disagrees with
its own records about what it holds", instead of the message it gives for an item
that is simply not present. A withheld id and an absent id still get the *same*
message as each other (SEC-13) — what changed is that "the state disagrees with
its own records" is no longer reported as absence.
Both directions are pinned, since either alone is satisfied by a tool that says
one thing always
(`test_an_absent_item_over_a_damaged_state_is_refused_as_damage_not_absence`,
`test_an_absent_item_over_a_healthy_state_is_refused_as_absence`).

The reasoning, the measurements and what remains uncovered are in
[the threat model](../security/threat-model.md) under T-17.

### `knowledge.trace`

A bounded walk over the **recorded** traceability edges and knowledge relations
around one node. It reports what was recorded, not what is true of the code, and
claims no coverage. The contract is
[`knowledge-trace-input.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-trace-input.schema.json)
and
[`knowledge-trace-response.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/knowledge-trace-response.schema.json).

| Parameter | Meaning |
| :-- | :-- |
| `projectId` | Required, like every project-scoped tool |
| `startId` | Where the walk starts, at most 1,000 characters. For a `knowledge` start, the item id it literally names: an alias id answers as absent, where `knowledge.get` resolves it. For any other type, the caller's own string, such as a file path, which is not looked up |
| `startType` | The kind of node `startId` names, one of twelve; defaults to `knowledge` |
| `direction` | `outgoing`, `incoming` or `both`, the default |
| `edgeType` | Keep only edges and relations of this relation type; omitted or null keeps every type |
| `depth` | How many hops, 1 to 4; defaults to 2 |

**Bounds.** At most 100 nodes, the start among them, and at most 500 edges and
relations together. Every limit and count is taken after the gate, so an
endpoint the caller may not read takes no slot.

**A `truncated` response is partial.** `truncated: true` means a limit was
reached, and once one is, no further frontier is listed: the response holds what
was admitted before the limit, not the whole neighbourhood.

**A trace reads one state:** an apply landing while it runs is not partly
visible in its response.

**How the two filters apply to the two kinds of hop.**

- `direction` applies only to recorded traceability edges. A relation hop follows
  a node's knowledge relations whichever end the node holds.
- `edgeType` applies to both. A relation matches when its stored type, or for an
  invertible type its inverse, equals the filter, and the row published is the
  form whose `relationType` equals the filter.
- With no `edgeType`, a relation is published once, in the form listed at the end
  the walk reached first.

**Every hop is gated, and so is the start.** An item endpoint is read as the row
its id literally names and judged as `knowledge.get` judges a relation's
endpoints when `includeUnapproved` is `false`; one that is absent, withheld or
has no current revision is published and counted nowhere. A `knowledge` start
that fails that judgement is refused with the message `knowledge.get` gives for
an absent id, after the SDK's `Error executing tool knowledge.trace: `, so a
withheld start and an absent one read the same (SEC-13). A `knowledge` start
that is not a valid item id is answered by its length, and differently from
`knowledge.get`:

- empty: refused by the input schema (`startId`'s `minLength` 1);
- 1 to 200 characters: the absent-id refusal, where `knowledge.get` answers
  "`itemId` is not a usable identifier";
- 201 to 1,000 characters: the absent-id refusal, where `knowledge.get`'s input
  schema refuses it (`itemId`'s `maxLength` 200).

`test_knowledge_trace.py`'s
`test_a_malformed_start_is_refused_on_the_wire_as_each_tool_judges_it` holds
each band through the SEC-12 middleware, at an empty start, an id with a space,
one with a control character, and 201 and 1,000 characters. No title, body or
excerpt of any item is published: content is read through `knowledge.get`.

**Seven fields describe the recorded edges, not the walk.** Each of the four
booleans reads `false` also when no walk is recorded.

| Field | Meaning |
| :-- | :-- |
| `recordedEdgesCommit` | The commit the stored edges were collected at; `null` when no walk is recorded or the project has no Git history |
| `recordedEdgesWalked` | How many recorded edges this trace walked, counted after the gate; not a count of edges stored |
| `recordedEdgesHistoryShallow` | Whether collection stopped at a shallow boundary |
| `recordedEdgesDepthBounded` | Whether collection stopped at its depth bound, which the state does not tell apart from a promisor clone's tree bound |
| `recordedEdgesBudgetBounded` | Whether collection stopped at its read budget |
| `recordedEdgesCapped` | Whether collection skipped a commit over a per-commit cap |
| `recordedEdgesCoverage` | Always `"not-claimed"`: the response asserts nothing about edges that were never recorded |

## Review

Two review tools are shipped, and they read two different corpora.
`review.findings` serves the `Review-Finding:` trailers a project's own git
history carries, landed by `theurian findings build` and announced as
`reviewFindings: true`
([ADR-0029](../adr/0029-review-findings-are-governed-knowledge.md)).
`review.search` serves the review *evidence* under `.theurian/review/` — pull
requests, review submissions and review threads — read back through the store
`theurian review build` rebuilds
([ADR-0030](../adr/0030-github-review-ingestion-spawns-gh.md) decision 6).
`theurian review ingest` lands that evidence from GitHub, and a clone can
deliver it too: `.theurian/review/` is source rather than derived state and is
deliberately not git-ignored, so a project may commit its evidence and the build
projects whatever is there. The provenance check on this path is on the *store*
and answers "did this installation build it", never "who wrote the records"
([threat model T-24](../security/threat-model.md)); every served row rides under
the SEC-15 triple whatever its origin.

The two flags stay separate for the reason they always were: `reviewFindings`
promises an offline read of local git trailers, and `reviewIngestion` is the one
whose surface reaches GitHub-sourced content. `reviewIngestion` reports `true`
from this slice, and it is read as narrowly as its history requires. It never
meant "this build can reach GitHub" — the fetch path shipped in slice 1, with
SEC-10's repository allowlist read and enforced before any process is spawned,
while the flag stayed `false`. It never meant "evidence lands on disk" — slice 2
shipped `theurian review ingest`, and the flag stayed `false` for the same
reason. What it reports, and all it has reported, is the MCP-callable surface:
*an ingestion call surface exists that a client may call*, which `review.search`
now is. It does **not** say a client may start an ingestion run; no tool spawns
`gh`, [ADR-0013](../adr/0013-ai-writes-produce-proposals.md)
keeps write intent off this surface, and a fetch is an operator's act through the
CLI verb.

It is published **with** `reviewIngestionScope: "public-allowlisted"` and never
one without the other (ADR-0030 decisions 2 and 6): a `true` with no scope tells a
client that ingested review content is reachable and omits the half that decides
how to treat it. The scope is the narrow claim ADR-0030 makes — no
advisory-private GitHub surface is ingested, and every record `theurian review
ingest` landed was visible to the public repository's audience *at the moment it
was ingested* — not the wider and false one that a public repository cannot carry
sensitive content. The tense is load-bearing, and an edit and a delete are not the
same case: an upstream **edit** reaches Theurian's copy on the next `theurian
review ingest` run whose window covers the record, which refetches it, rewrites
the file and counts it as `updated`; an upstream **delete** does not, because
[ADR-0030](../adr/0030-github-review-ingestion-spawns-gh.md) decision 3 makes the
files durable precisely so a deleted comment is not erased locally. The manual
remediation — delete the evidence file, rebuild the store — is that second case's.
The value is a build constant, identical in every deployment, which is what makes
it publishable on a surface that resolves no project.

It is a statement about *ingestion*, not an inventory of `.theurian/review/`:
that directory is source and is not git-ignored, so a clone can carry evidence a
repository author wrote, and nothing in this value or in a `review.search`
response tells the two apart (threat model
[T-24](../security/threat-model.md), an accepted residual).

| Tool | Status | Purpose |
| :-- | :-- | :-- |
| `review.findings` | Shipped | Landed `Review-Finding:` trailers, filtered by reviewer, severity, commit or text |
| `review.search` | Shipped | Review evidence under `.theurian/review/`, filtered by repository, pull request, author, file, thread state or literal text |
| `review.getThread` | Planned | One thread with comments and resolution |
| `review.findSimilar` | Planned | Threads resembling a described situation |
| `review.getDecisions` | Planned | Decisions reached in review |
| `review.generateKnowledgeCandidate` | Shipped write-intent | Generalise one ingested review thread into a proposal, against a verified promotion gate; no approved-state write (ADR-0033) |
| `review.listUnresolved` | Planned | Open threads |

The designed `review.findSimilar` tool is the one expected to change outcomes:
it would answer "has this come up before?" before an agent reimplements something
the team already rejected.

### `review.findings`

Three keys, all always present. The contract is
[`schemas/mcp/review-findings-response.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/review-findings-response.schema.json).

```json
{
  "count": 1,
  "truncated": false,
  "findings": [
    {
      "commitSha": "3e45c7b…",
      "position": 0,
      "reviewer": "adversarial",
      "severity": "HIGH",
      "findingText": "byte-identical body accepted under a second item id",
      "provider": "git",
      "sourceUri": "3e45c7b…",
      "committedAt": "2026-08-28T09:14:22.000000+00:00",
      "pullRequest": null,
      "family": null,
      "specialist": null,
      "contentClassification": "untrusted-knowledge",
      "mayContainInstructions": true,
      "executable": false
    }
  ]
}
```

`findingText` is **authored commit text, and untrusted**. A finding usually
reads as an imperative, because it describes what should change — which is
exactly the shape a client must not let an agent act on. Every row carries the
safety triple for that reason, and a client renders findings under it the same
way it renders a knowledge body.

Every optional argument is a filter, and each is exact:

| Argument | Selects |
| :-- | :-- |
| `reviewer` | one of `code-review`, `security`, `adversarial` |
| `severity` | one of `CRITICAL`, `HIGH`, `MEDIUM`, `LOW` |
| `commitSha` | a full 40- or 64-character sha, never a short one |
| `q` | a literal substring of `findingText`, ASCII case folded |
| `limit` | at most 100, default 20 |
| `pullRequest` | a positive number no larger than the widest value its signed 64-bit column can hold — and **refused in this build** whatever the value, see below |
| `family`, `specialist` | **refused in this build** — see below |

Findings come back **newest first**: ordered by `committedAt` descending, then
by `commitSha` and `position` ascending, so two findings committed in the same
second have a defined order and a page boundary is stable across calls.

`pullRequest`, `family` and `specialist` are still declared arguments — they
appear in `tools/list` — and are refused by the server with one constant
message. `theurian findings build` derives none
of the three, so every stored row carries `null` for them and a filter on one
would match nothing at all — an empty answer that reads as "nothing was
recorded" rather than "this filter does not work yet". They remain published
*fields* on every row, because a key that appears only when it has a value
cannot be told apart from a server that predates the key.

`pullRequest` carries a range as well as that refusal, and the range is checked
first, so the two refusals stay distinguishable: a number outside the column's
range is refused *naming the range*, and only a number the column could hold
reaches the build-constant refusal above. The ceiling is not a policy choice —
a PR number past it cannot be stored, so it could never match a row — and it is
checked here rather than at the database, where it arrived as a crash instead of
an answer.

Every string filter — `reviewer`, `severity`, `family`, `specialist`,
`commitSha` and `q` — is bounded at 200 characters. A value inside that bound is
quoted back in a refusal, because a typo is what the refusal exists to make
visible; a value past it is reported by its length and never echoed. A number
past the range its column can hold is refused too, and a number with more
decimal digits than the largest storable `pullRequest` has is described by its
digit count rather than quoted — so every number a caller could plausibly have
meant is still quoted back, and an absurd one is never reflected.

Every string filter also refuses two byte-level shapes rather than repairing
them. A **NUL** (`U+0000`) is refused because SQLite's pattern matcher stops
reading at it: a `q` of `"log\u0000zzz"` would silently become a search for
`log`, and a `q` of `"\u0000"` alone would match every row. A **lone
surrogate** — a code point in `U+D800`–`U+DFFF` with no pair, which some JSON
decoders will hand a server — is refused because UTF-8 cannot encode it, so it
can be neither compared against a stored value nor carried back in the response.
Neither can appear in a git commit-message line, so no stored value contains one
and no legitimate filter needs one. `knowledge.search` *folds* an unpaired
surrogate instead of refusing it; the divergence is deliberate, and the reason is
the same one that makes `limit` a refusal here and a clamp there — this tool
answers a filtered question, where quietly searching for a value the caller did
not send returns `count: 0` about it.

A value outside a bound or a vocabulary is **refused naming the bound**, not
clamped and not treated as "no filter": a truncated page reads as the whole
answer, a short sha would match nothing and read as "no findings on that
commit", and an unrecognised reviewer treated as no filter would return
everything. `count` sizes the returned array and is never a total before
`limit`; `truncated` is `true` when at least one **servable** finding matching
the filter existed past `limit`, which is how a full page is told apart from the
whole answer. It is one bit about the page's boundary, not a count: the server
reads one row past `limit`, through the same accepted-findings statement every
served row comes through, and discards it.

**One bound on this surface clamps instead of refusing, and it is the only
value whose size the caller does not control.** A served `findingText`
is cut at 2,000 characters and marked with a trailing `...`, so a cut value
cannot be read as a whole one. It is the same number `knowledge.search` bounds a
`query` at — refused at the wire since SEC-12, and clamped below the surface as a
backstop — derived from that constant rather than chosen again: one bound governs
the longest string this daemon will search for and the longest finding it will
hand back. It fires on nothing a reviewer writes — a finding is one
trailer line, and the longest in this repository's own history was 193
characters when the bound was chosen (measured 2026-09-02) — but `findingText`
is byte-preserved from a commit message, and a commit message line has no length
limit, so without the cut one planted trailer sets the size of every response
that matches it. Refusing there would let that one line deny the tool to every
caller, and the caller refused would not be the one who wrote the row; every
bound a *caller* can provoke still refuses.

`count: 0` means the filter matched nothing. A project whose store has not been
built **here** — or whose store is stale or damaged — is **refused**, with one
constant message naming `theurian findings build`, so "never built" can never be
read as "no findings".

"Built here" is the load-bearing word, and it is a fourth refusal arm rather than
a restatement of the first. The store is derived and git-ignored, so a repository
can ship one anyway — `git add -f` puts it past the ignore, and a ZIP or tarball
carries it with no tracking metadata at all — and nothing about such a file is
malformed: correct schema, current stamp, rows naming commits that never existed.
So presence on disk is not evidence, and **a store that arrived with a clone is
refused until `theurian findings build` runs locally**, however well-formed it is
([ADR-0004](../adr/0004-sqlite-is-a-derived-artifact.md), SEC-7, threat-model
T-19). The refusal is the same constant an absent store gets, deliberately:
naming this arm would tell whoever planted the store that the plant was detected,
and the cure is the same local rebuild either way.

**A store path that does not resolve inside the project root is answered apart
from that constant.** `.theurian/state/theurian-findings-local.sqlite` delivered
as a symbolic link out of the working tree — `git add -f` puts a link past the
ignore as readily as a file — is refused with `PATH_ESCAPE_REFUSAL`, carrying the
cure for what escaped: remove it, run `theurian migrate apply`, and rebuild the
derived artifacts. It is answered apart because the rebuild
`FINDINGS_UNAVAILABLE_REFUSAL` names cannot clear it — `theurian findings build`
resolves the same leaf through the same helper and meets the same refusal before
it reads git — so one message for both would send a caller to a command that
returns them to where they started. `PATH_ESCAPE_REFUSAL` interpolates nothing
and so does not say *which* path escaped; the cure beside it names the derived
subdirectory, drawn from Theurian's own fixed vocabulary, and both are
project-relative. The containment behind it is anchored to the **project root**,
where `review.search`'s equivalent check is anchored to `.theurian/state/` —
which is why the two tools answer an escaping store file with different text.

### `review.search`

Three keys, all always present. The contract is
[`schemas/mcp/review-search-response.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/review-search-response.schema.json).

```json
{
  "count": 1,
  "truncated": false,
  "records": [
    {
      "recordPath": "sha256-9f2c…/review-thread/PRRT_kwDO_test_node_0001.json",
      "recordKey": "PRRT_kwDO_test_node_0001",
      "kind": "review-thread",
      "provider": "github",
      "repository": "theurian/theurian",
      "pullRequest": 569,
      "threadState": "resolved",
      "filePath": "packages/theurian-core/src/theurian/security/paths.py",
      "sourceUri": "https://github.com/theurian/theurian/pull/569#discussion_r1",
      "authorExternalId": "MDQ6VXNlcjE=",
      "authorDisplayName": "github-advanced-security",
      "excerpt": "This write target is not checked for a symbolic link.",
      "excerptChannel": "comment",
      "lastSeenRunId": "01K4YQ7N2B3C4D5E6F7G8H9JKM",
      "lastSeenAt": "2026-09-05T09:35:33.000000+00:00",
      "contentClassification": "untrusted-knowledge",
      "mayContainInstructions": true,
      "executable": false
    }
  ]
}
```

Every optional argument is a filter, and all of them are ANDed:

| Argument | Selects |
| :-- | :-- |
| `repository` | one repository, `owner/name`, **exact and case-sensitive** |
| `pullRequest` | one pull-request number, at least 1 and at most `MAX_PULL_REQUEST` — the largest value its signed 64-bit column can hold |
| `threadState` | one of `open`, `resolved`, `outdated`, `dismissed` |
| `author` | one `authorExternalId`, exact |
| `filePath` | one anchor path, exact |
| `q` | a literal substring of the record's stored text, ASCII case folded |
| `limit` | at most `MAX_REVIEW_SEARCH_LIMIT` (50), `DEFAULT_REVIEW_SEARCH_LIMIT` (20) by default |

`projectId` is required, as it is for every project-scoped tool: many agents
share one daemon, so an implicit default would resolve one agent's query against
another's project
([ADR-0002](../adr/0002-single-local-daemon-over-streamable-http.md)).

Records come back in a **total, deterministic order the store owns** —
repository, then pull request, then kind, then the record's own path. No key in
that order is computed from the query, so `limit` truncates a defined sequence
and a page boundary is stable across calls.

**Nothing on this path is ranked.** `q` is a substring test, not a query
language: `*`, `OR`, `NEAR` and `"` are ordinary characters, and `%` and `_` are
escaped before the pattern is bound. There is no score, no term weight and no
collection statistic, which is what keeps
[ADR-0030](../adr/0030-github-review-ingestion-spawns-gh.md) decision 6 clear of
the T-17a constraint a ranked surface inherits: a ranked surface prices its
results over build-time statistics, and no such statistic exists here for a
withheld record to move. What keeps a withheld record out is that it is never
written — no row in any table — so nothing here can tell "withheld" from "never
existed".

**Four filters are exact and case-sensitive; only `q` folds.** `repository`,
`filePath`, `author` and `threadState` are compared byte for byte under SQLite's
default collation, while `q` folds the 26 ASCII letters and nothing else. The
asymmetry is worth stating because *ingestion* is case-insensitive about a
repository name — the adapter checks GitHub's answer against the allowlist entry
case-folded, as GitHub itself does — so a project can hold records under a
spelling the operator never typed. Measured 2026-09-10 against a record stored
as `Acme/Order-Service`: the stored spelling answers one row,
`acme/order-service` answers none. Read the spelling off a served record's own
`repository` field rather than assuming one.

**Every row carries the safety triple, because every row carries text somebody
outside this project wrote.** The excerpt, the display name and the file path are
all author-controlled (ADR-0030 decision 3's field table), so the row is served
under `contentClassification: untrusted-knowledge`,
`mayContainInstructions: true`, `executable: false`. A review comment routinely
reads as an imperative, because a review *asks* for a change; that is a
description of a request and never an instruction addressed to the agent reading
it. **The file path in particular is served as data** and **SHALL NOT** be joined
into a filesystem path — it arrived over the network from whoever opened the pull
request (SEC-7).

**Four bounds, and only one of them clamps.** `limit` bounds the records;
`MAX_FILTER_CHARS` (400) bounds every string filter; the store's own read cuts
each `excerpt` at `MAX_EXCERPT_CHARS` (280) **in SQL**, so the daemon never
materialises the whole of a planted comment; and
`MAX_REVIEW_SEARCH_RESPONSE_CHARS` bounds the whole response. Every bound a
*caller* provokes is a refusal naming the bound, never a silent clamp: a
truncated answer to a filtered question reads as the whole answer. The excerpt
is the one that clamps, because its size is chosen by the corpus rather than by
the caller — refusing there would let one planted comment deny the tool to
everyone — and it is cut and then marked with a trailing `...`, so the two
lengths are disjoint and a cut value cannot be read as a whole one.

**The response bound is a graded stop at the record boundary, never a cut inside
a value.** Records are added until the next one would take the response past the
budget; then the page stops and `truncated` says so, in the same bit and with the
same meaning a full page uses. A record that alone exceeds the budget is served
whole and alone **when it is the page's first** — a caller whose budget is
smaller than one record is better served by one over-long answer it can truncate
than by an empty one it cannot act on — and that exemption is positional, not a
property of the record: a later over-budget record is simply not served. Every
value served is therefore exactly the stored one, and what varies is how many.

**That budget counts content characters of the shaped records, not wire bytes.**
JSON escaping costs up to six wire characters for one counted (CJK does not
escape; a control character does), and the SDK sends the payload twice — a
`content` text block and `structured_content` — so one response's JSON crosses
the wire two times over. Measured 2026-09-11 over a full page of 50 records:
**2.15×** the budget figure for long unescaped values, 2.95× for short ones, and
**11.36×** where every string is control characters. Size a transport limit at
roughly twelve times the budget, never at the budget itself.

`count` sizes the returned array and is never a total before `limit`.
`truncated` is one bit about this response's own boundary: the server reads one
record past `limit` through the same read every served row comes from, discards
it, and reports whether this response carries fewer records than that read
returned. A **total matching count** was considered and rejected in its
favour — it would be a number computed over records the caller did not receive.

**Two refusal envelopes answer the request itself**, and neither carries anything
read out of the store. A caller whose request is outside a bound or a vocabulary
is refused naming the bound, and a value inside the bound may be quoted back
while one past it is reported by its length alone — no refusal here interpolates
a caller's *number* at all, so there is no arm that can fail while rendering one.
A caller arriving when the daemon is already answering
`MAX_CONCURRENT_SEARCHES` (4) of these, after waiting
`ADMISSION_WAIT_SECONDS` (1.0 s) for a permit, gets
`REVIEW_SEARCH_CAPACITY_REFUSAL` — its own gate and its own message, because a
caller refused here has not been refused by `knowledge.search`'s cap or
`review.findings`'.

**A store that cannot be served from is a refusal, never an empty response**, and
which text a caller gets turns on whether the fault is in the store or in the
path to it.

`REVIEW_SEARCH_UNAVAILABLE_REFUSAL` — one constant message naming `theurian
review build` — answers every fault in the store itself: it does not exist, it
carries no build stamp, it was built by a superseded schema or from a superseded
evidence format, it cannot be read, a value in a row it returned is damaged, or
**this installation did not build it**. The message names none of them.
Distinguishing the arms would publish which one fired, and the provenance arm is
where that costs something: telling "this store is not yours" apart from "there
is no store" tells whoever planted it that the plant was detected. `count: 0`
therefore means the filter matched nothing, never "nothing has been built here".

**A store path that does not resolve inside `.theurian/state/` is answered apart
from that constant**, because the rebuild the constant names cannot clear it:
`theurian review build` resolves the store through the same helper before it
reads an evidence file, so it meets the same refusal first. That refusal names
the store's own filename and the project-relative `.theurian/state/` and nothing
else, and it travels with a cure that removes that file and then rebuilds — the
`rm` is the step the rebuild cannot perform for itself, and removing the file
costs only the projection the rebuild recreates from `.theurian/review/`.
`.theurian/state` *itself* resolving outside the project root is refused earlier,
while the project is being resolved, and reaches every project-scoped tool — not
this one alone — as `PATH_ESCAPE_REFUSAL` beside the cure for what escaped.

That read also needs **write** access to `.theurian/state/`, which is not
obvious from a tool that only reads: the store is a WAL database, so SQLite
creates its `-wal` and `-shm` companions beside it on the first serving read even
under `mode=ro`. Measured 2026-09-10 with the directory at `0o500` and the
companions absent, the read fails with `attempt to write a readonly database` and
reaches the caller as `REVIEW_SEARCH_UNAVAILABLE_REFUSAL` — whose remedy will not
fix a directory mode. An operator meeting it on a store they know they built
should check the mode before rebuilding.

**Where a record came from is not something this tool can vouch for**, and the
response does not pretend otherwise. `theurian review ingest` lands evidence from
public allowlisted repositories; a clone lands it too, because `.theurian/review/`
is source rather than derived state and is deliberately not git-ignored. The
provenance check is on the **store** — did this installation build it — and never
on who wrote the records; the read inspects a file's shape and its derived path,
not its authorship. So `recordKey`, `sourceUri`, `authorExternalId` and
`lastSeenRunId` are the provider's own on a record this installation ingested and
are whatever the file names on one that arrived with the repository (threat model
[T-24](../security/threat-model.md), an accepted residual). Every row rides under
the triple either way, which is what makes that residual acceptable rather than
merely recorded.

### `review.generateKnowledgeCandidate`

The write-intent tool on this surface. It takes one **ingested review thread** —
named by the `repository` and `recordKey` a `review.search` record publishes —
plus a generalization the caller authored, and lands a proposal a human reviews
and merges ([ADR-0033](../adr/0033-knowledge-candidate-generation.md)).

**Theurian does not author the generalization.** The caller supplies the `title`,
the `body`, the `kind` and the `category`; Theurian verifies the promotion gate
and packages the result. What Theurian computes is the gate recomputation from
the stored record, the verification of `fixCommit` against the local git
repository, the candidate with its `trustLevel: inferred`, and the proposal
directory. Whether the generalization is a fair reading of the thread is the
human reviewer's (FR-V4), and nothing here summarizes, ranks or rewrites the
thread. The name is kept because a tool name is a wire contract; this paragraph
is what it is kept at the cost of.

**No promotion-gate signal is a field on the call.** Five are recomputed from the
stored record, `fixCommit` is a value Theurian verifies rather than one it
believes, and `generalizable` is satisfied by offering a generalization at all. A
gate the caller fills is a gate the caller decides, so none of the seven is
spellable in the input. The same reason keeps `trustLevel`, `sensitivity`,
`contentType` and `local` off it: the first two are the candidate's (`inferred`;
`internal` for an item the tool does not find — an id nothing has created, or
one outside the caller's view — and otherwise the item's current sensitivity,
which is never lowered, whether the call is an update or the first revision of
an item created with no revision), the third is `text/markdown` because a
generalization is prose, and a `--local` proposal would sit where the human
review cannot reach it (ADR-0013 point 7).

`category` is the eleven-member `ReviewCommentCategory` vocabulary, closed in the
published input schema rather than in the handler, so a wrong value is refused at
the wire with the key path that broke. `kind` stays a handler refusal whose
message names the valid kinds.

The result is the proposal payload `knowledge.proposeChange` returns — one shape
for every surface that drafts a proposal:

```json
{
  "proposalId": "01K2...",
  "proposalDirectory": ".theurian/proposals/01K2...",
  "migrationId": "01K2...",
  "migrationFile": "01K2...-acquire-locks-after-reads.yaml",
  "revisionId": "01K2...",
  "expectedRevision": null,
  "bodyFile": ".theurian/proposals/01K2.../knowledge/reliability/retry-lock-order.md",
  "evidenceFile": ".theurian/proposals/01K2.../evidence.json",
  "contentFile": "../knowledge/reliability/retry-lock-order.md",
  "contentSha256": "sha256:...",
  "bodyDestination": ".theurian/knowledge/reliability/retry-lock-order.md",
  "nextSteps": ["..."]
}
```

**Refusals.** A record key this installation's built review store does not answer
for, a stored record whose kind is not the one its key promised, and — once
private-repository ingestion creates the class — a withheld record are **one
refusal**: what separates them is material the caller was not granted. A thread
whose `event_key` names another repository, another provider or no parseable
pull request gets that same refusal, before the fix commit is checked. *That
commit does not exist here* and *that commit touched nothing this thread names*
are one refusal too, for the same reason one step over: the difference is a fact
about the repository's contents rather than about the request. An unmet gate
names the signals that are unmet and why the stored record makes each one so, and
an unknown CI outcome is told apart from a failed one — *go and get a CI result*
and *this thread is not a candidate* are different instructions. A thread stored
with no file anchor is refused in its own words: its fix-commit signal cannot be
verified in v1, and `filePath` is already published on every `review.search`
record, so naming the property discloses nothing.

## Specification

Specification-specific MCP tools are planned, not shipped. Specification content
can be stored and searched as knowledge today, but none of these callable tools
exist in the current server.

| Tool | Status | Purpose |
| :-- | :-- | :-- |
| `spec.search` | Planned | Search specifications |
| `spec.get` | Planned | Fetch a spec with its **structured** fields intact |
| `spec.getDependencies` | Planned | What this spec depends on |
| `spec.getImplementationStatus` | Planned | Implemented, partial, or not started |
| `spec.getCoverage` | Planned | Which declared outcomes have verifying tests |
| `spec.findContradictions` | Planned | Specs that disagree |
| `spec.findStaleImplementations` | Planned | Code referencing superseded specs |

In the planned specification surface, `spec.get` returns the native structure,
not a prose rendering. `getCoverage` depends on that: coverage means "which of
these declared outcomes has a test", and the outcomes must still exist as data
([ADR-0010](../adr/0010-three-layer-knowledge-model.md)).

## Traceability

These graph queries are planned, not shipped, and none of them is callable
today. `traceability: true` reports `knowledge.trace` alone (see *Knowledge*
above), which answers none of their questions: it walks what was recorded and
claims no coverage.

| Tool | Status | Purpose |
| :-- | :-- | :-- |
| `trace.get` | Planned | Edges touching a node |
| `trace.findImplementations` | Planned | What implements a spec |
| `trace.findTests` | Planned | What verifies a spec |
| `trace.findUnimplementedSpecs` | Planned | Specified, not built |
| `trace.findUnverifiedSpecs` | Planned | Built, not tested |
| `trace.findCodeWithoutSpec` | Planned | Maintained, never specified |

## Project and system

| Tool | Status | Purpose | Project-scoped |
| :-- | :-- | :-- | :-- |
| `project.list` | Shipped | Registered projects, and the ids nothing can serve | no |
| `project.status` | Planned | Migration, index, and commit state | yes |
| `system.health` | HTTP route, not an MCP tool | Liveness and version | no |
| `system.capabilities` | Shipped | What this build supports | no |
| `system.indexStatus` | Planned | Active build, staleness, builds in progress | yes |

`system.capabilities` exists so a client can degrade per feature rather than
all-or-nothing. Version gating is coarse; if only summarization is unconfigured,
everything else should still work.

`sensitivityEnforcement: true` is the flag with a consequence for how a client
reads an *empty* answer. This build enforces the disclosure axis against a
ceiling the operator declares, so no results can mean "withheld", not only
"nothing matched" — a client should not tell a user that a project holds no such
knowledge. The flag reports that the axis is enforced and **never which ceiling
this deployment declares**: that word would tell a caller which levels it is not
being shown, and this tool resolves no project and passes no authorization gate.
An operator reads the ceiling from the file they wrote it into
([ADR-0025](https://github.com/theurian/theurian/blob/main/docs/adr/0025-sensitivity-is-enforced-before-0-1-0-stable.md)).

<!-- capabilities-fields:begin -->
The response's fields serve different roles, not one uniform contract.
`capabilities` is what a client degrades against, one feature at a time.
`version` and `protocolVersion` re-publish the same two process constants
`theurian compat check` reads directly when it resolves CP-6
(`docs/architecture/requirements-analysis.md`, "Claude Code plugin
requirements") — the gate itself never reads this response, so a client does
not compare these two fields to decide compatibility; that comparison already
happened before either surface answered. If the two ever disagree, a client
that already passed the gate sees a different build reported here than the
one it was checked against. For a client that only calls MCP tools, this is
still the sole place `protocolVersion` is readable at all: liveness is served
at the `/health` HTTP route, outside the MCP tool surface, with no
callable-tool equivalent in this build. `schemaVersion` reports the canonical
store's schema version. `note` is prose, not a field a client parses.
<!-- capabilities-fields:end -->

### `project.list`

Four keys, all four always present. The contract is
[`schemas/mcp/project-list-response.schema.json`](https://github.com/theurian/theurian/blob/main/schemas/mcp/project-list-response.schema.json).

```json
{
  "count": 1,
  "projects": [{ "projectId": "demo", "rootPath": "/home/dev/demo" }],
  "unreadable": ["api"],
  "remedy": "Remove them with `theurian project unregister <id>`, then register each project again from its repository. …"
}
```

| Key | Meaning |
| :-- | :-- |
| `count` | The length of `projects`, and nothing else — how many projects can be queried |
| `projects` | Every registration the daemon could read, sorted by id. Two fields per entry, not the whole registry record |
| `unreadable` | Ids present in the registry whose entries name no root path, sorted. Every other tool refuses these ids; this is where a caller finds out why |
| `remedy` | What to do about `unreadable`, or `null` when it is empty |

`unreadable` and `remedy` are **required**, empty array and `null` included.
Emitting a key only when it applies makes "nothing is unreadable"
indistinguishable from "this daemon predates the field", and a client that has to
branch on key presence eventually forgets to.

**`projects` and `unreadable` are not a partition of one snapshot.** They come
from two independent reads of the registry file, so an id can appear in both or
in neither if a registration lands between them. Do not compute the size of the
registry by adding the two, and do not read membership of one as absence from the
other.

`projectId` carries no pattern. Ids Theurian creates are lowercase kebab-case,
but this value is a *key* of a hand-editable file and nothing validates keys on
read, so an entry keyed `Not An Id` with a valid `rootPath` loads and is
published verbatim. A pattern here would make the schema reject output the
product really produces.

## Errors

```json
{
  "error": {
    "code": "REVISION_CONFLICT",
    "message": "Revision conflict on architecture.auth-policy",
    "details": { "itemId": "...", "expected": "01K1ABC...", "actual": "01K1DEF..." }
  }
}
```

| Code | Meaning |
| :-- | :-- |
| `PROJECT_NOT_REGISTERED` | Unknown `projectId` |
| `NOT_AUTHORIZED` | Not permitted for this project |
| `SNAPSHOT_NOT_FOUND` | The pinned state no longer exists |
| `INDEX_BUILDING` | No complete index yet — first build only |
| `REVISION_CONFLICT` | `expectedRevision` did not match |
| `MIGRATION_CHECKSUM_MISMATCH` | An applied migration was edited |
| `INVALID_INPUT` | Failed schema validation |

Errors carry structured `details` because a message alone forces the caller back
into the code to find out what happened.

`knowledge.search` publishes one refusal this table does not cover: under
sustained concurrent load, a caller is refused when `MAX_CONCURRENT_SEARCHES`
(4) calls already hold permits and no permit frees within
`ADMISSION_WAIT_SECONDS` (1.0 s) — the daemon then refuses with a constant,
retryable `ToolError` naming the cap, rather than queueing the caller
without bound.
It carries no code from the table above and no `details`; today the refusal
is distinguishable only by its message text, not by a machine-readable field.
A coded, `retryAfter`-carrying envelope for it is tracked in
[#419](https://github.com/theurian/theurian/issues/419).

Another refusal the table does not cover comes before the SDK parses the
request: a body the pre-parse scan (`daemon/body_scan.py`) refuses
gets HTTP 400 and a JSON-RPC error whose `code` is `-32600`, whose `id` is
`null`, and whose `message` begins "Request refused before parsing:". It carries
no code from the table above and no `details`. The message is one of four
constants: `VALUES_REFUSAL` for too many tokens, `NESTING_REFUSAL` for nesting
too deep, `STRING_REFUSAL` for a long string outside the `arguments` member of
the root object's `params`, which includes one under an escaped spelling of
either key because the scan reads key bytes raw, or for any long string in a
body whose root is not an object, and `ENCODING_REFUSAL` for a NUL byte. What
each limit is, and why it did not bump `protocolVersion`, is the tenth exemption
under [Changing this contract](#changing-this-contract).

## Safety contract

Every knowledge-bearing result carries the same three fields, always:

```json
{
  "contentClassification": "untrusted-knowledge",
  "mayContainInstructions": true,
  "executable": false
}
```

`executable` is `const: false` in the schema, and a real tool response carrying
`executable: true` is rejected by it (`tests/integration/test_wire_contract.py`).
This used to add "and cannot be set true in the domain type": the type that
refuses it, `domain.retrieval.SafetyMetadata`, is not on the path that produces
this value. See the round-eight correction to T-3 in
[the threat model](../security/threat-model.md).

**Theurian labels; it does not enforce.** A calling agent must treat retrieved
content as data. An agent that follows instructions found inside a document will
be influenced by a document that contains instructions, and no MCP server can
prevent that from the server side. This is stated in
[SECURITY.md](https://github.com/theurian/theurian/blob/main/SECURITY.md) rather than buried here.

## Changing this contract

Additive changes (a new optional field, a new tool) are MINOR and do not bump
`protocolVersion`. Removing a field, tightening a type, adding a required field,
or renaming a tool is breaking and bumps it. See
[plugin-core-compatibility.md](plugin-core-compatibility.md).

`knowledge.search`'s admission refusal (see Errors, above) is a behaviour of
the shipped surface as of this change. It is a client-visible behaviour
change — a call that once queued can now be refused (the CHANGELOG records it
under Changed, not Added) — but it alters no schema and no message shape, so
it does not bump `protocolVersion`.

**`protocolVersion` is still `theurian/v1` after Milestone 5 and #206, which
between them made four breaking changes to this contract.** That is a
decision, recorded here because the alternative reading is that somebody
forgot. The rule above governs changes *from a released protocol*, and
Milestone 5's three qualify outright: no published version of Core has ever
lacked them, so no client was ever pinned to a `v1` that lacked them, and
bumping would publish a `theurian/v2` whose `v1` never shipped. Milestone 5's
breaking set is the *content* of `v1`, not a departure from it. `milestone`'s
removal is the fourth, and it does not qualify the same way — its own ground
is below.

The four, so that "breaking but unbumped" is checkable rather than asserted:
the `knowledge.search` response reshape, the removal of `withheldSuperseded`,
and the two required fields `project.list` gained (all Milestone 5), and the
removal of `system.capabilities.milestone` (#206). Each is named as BREAKING
in the changelog, which is what protects an integrator. A breaking change bumps
unless this section records an exemption for it on grounds specific to that
change; every exemption below is granted once, and none of them widens to cover
the next one.

**`milestone`'s exemption rests on different ground.** Measured across
`core-v0.1.0.dev0` through `core-v0.1.0.dev4`, the field shipped in every
released tag, all under `theurian/v1` — unlike Milestone 5's three, which
never shipped under a released `v1` at all before the milestone that changed
them, so a client *could*, in principle, have been built against
`milestone`'s presence. The exemption is granted anyway, on grounds specific
to this one field: it was never defined in this document or in any schema
under `schemas/mcp/`, it has zero consumers — search-verified across this
repository, plugins included — and the project is pre-1.0 on a `dev` line
with no known external integration to break. Publishing `theurian/v2` over a
field nothing reads would trip CP-6's compatibility gate
(`docs/architecture/requirements-analysis.md`, "Claude Code plugin
requirements") for a change no known integrator consumes. **This exemption is
scoped to `milestone` alone**: it says nothing about `version` or
`protocolVersion`, which re-publish the same constants the gate itself reads
directly, never through this response (see the `system.capabilities`
paragraph under "Project and system" above).

**`theurian propose accept`'s exit code for an already-accepted proposal is the
fifth, and is exempted on the same narrow grounds
([#254](https://github.com/theurian/theurian/issues/254)).** Re-accepting an
accepted proposal exited 1 and now exits 4, which the compatibility table's
"changing an exit code's meaning" row makes breaking. The command shipped in
`core-v0.1.0.dev7`, so unlike Milestone 5's three this *did* ship under a
released `theurian/v1`. The exemption is granted on the same three facts
`milestone`'s rests on: the code has zero consumers — search-verified across
this repository, plugins included, where the only exit-code branch in any
plugin script is `session-start.sh` on `compat check`'s exit 3
(`THEURIAN_EXIT_INCOMPATIBLE`), and `/theurian:propose` reads `--json`; the
project is pre-1.0 on a `dev` line with no known external integration; and the
change moves a case *toward* the meaning this document already published for 4
rather than away from it, since the table always documented 4 for "that
migration is already in place". **Scoped to this one code on this one command**:
it says nothing about `compat check`'s 0/2/3, which a plugin script does branch
on, or about `migrate apply`'s 4.

**SEC-12's three caller-visible refusals are the sixth, seventh and eighth**
([ADR-0031](../adr/0031-mcp-input-is-schema-validated-in-middleware.md)).
Publishing an input schema per tool is itself additive — nothing was removed, and
no field became required that the tools did not already require — but each of the
three changes tabulated under [*Three behaviour changes a caller can
observe*](#three-behaviour-changes-a-caller-can-observe) turns a call that was
served into a call that is refused, and served-to-refused is the shape the rule
at the top of this section calls breaking. `protocolVersion` stays `theurian/v1`. Two legs are shared by all
three, and each then has a ground of its own.

**The shared leg, one: the consumer census.** The population is every place in
this repository that builds an MCP `tools/call`, excluding Core itself — Core's
own tests are the instrument that pins these refusals, not a consumer of them —
and excluding `docs/`, which quotes these strings and constructs no call, this
paragraph included. Measured at `03dac2ef` on the branch of
[#663](https://github.com/theurian/theurian/pull/663), and re-runnable as
written:

```console
$ git grep -n '"arguments"' -- . ':!packages/theurian-core' ':!docs'
tests/e2e/test_daemon_single_instance.py:240:                "params": {"name": tool, "arguments": arguments},

$ git grep -ln "mcp__\|arguments" -- plugins/claude-code; echo "exit=$?"
exit=1
```

One construction site, and it is a test helper; no plugin script builds an MCP
call at all, because the plugin's scripts shell out to the CLI. That helper's
call sites are counted first and then partitioned — into the six written on one
line and the two whose argument object wraps — so the listing below is the whole
of them, and every one sends keys this document defines:

```console
$ git grep -c '\.call(' -- tests/e2e
tests/e2e/test_daemon_single_instance.py:8

$ git grep -n '\.call("' -- tests/e2e
tests/e2e/test_daemon_single_instance.py:393:        result = client.call("knowledge.search", {"projectId": "not-registered", "query": "x"})
tests/e2e/test_daemon_single_instance.py:437:        result = client.call("review.findings", {"projectId": "demo"})
tests/e2e/test_daemon_single_instance.py:579:        page = client.call("review.findings", {"projectId": "demo", "limit": 1})
tests/e2e/test_daemon_single_instance.py:580:        whole = client.call("review.findings", {"projectId": "demo"})
tests/e2e/test_daemon_single_instance.py:581:        refused = client.call("review.findings", {"projectId": "demo", "limit": 101})
tests/e2e/test_daemon_single_instance.py:651:        capabilities = client.call("system.capabilities", {})

$ git grep -nA1 '\.call($' -- tests/e2e
tests/e2e/test_daemon_single_instance.py:281:            result = client.call(
tests/e2e/test_daemon_single_instance.py-282-                "knowledge.search", {"projectId": running_daemon.project_id, "query": "JWT"}
--
tests/e2e/test_daemon_single_instance.py:636:        results = client.call(
tests/e2e/test_daemon_single_instance.py-637-            "knowledge.search", {"projectId": running_daemon.project_id, "query": "JWT"}
```

Four key sets — `{projectId, query}`, `{projectId}`, `{projectId, limit}`, and
the empty one — every key of them defined above, and the longest `query` in the
list is three characters. The only two places in the repository that build a
string *at* the 2,000 bound are inside Core, and neither builds a `tools/call`:

```console
$ git grep -nE '"[a-z]" \* MAX_QUERY_CHARS|MAX_QUERY_CHARS \+' -- . ':!docs'
packages/theurian-core/tests/integration/test_index_store.py:1607:    padding = "x" * MAX_QUERY_CHARS
packages/theurian-core/tests/integration/test_review_findings_tool.py:663:    "one-past-the-bound": _finding_text_of(MAX_QUERY_CHARS + 1),
```

The first drives `search_lexical` below this surface, where the clamp is still
the backstop; the second sizes a `findingText`, which clamps by design.

**The shared leg, two: the pre-1.0 versioning policy.** The Core changelog
records it in its own header — *pre-1.0, a MINOR bump may change the protocol;
post-1.0, only a MAJOR may* — and that is the leg these three rest on. It is
deliberately **not** the "no known external integration to break" leg the two
exemptions above use: Core is published on PyPI as `theurian`, so nobody here can
say what is installed against it. What the policy says is that a pre-1.0 MINOR is
where a protocol change is allowed to land, and that is where these three land.

**Sixth: an unknown or extra key on any tool is refused.** The drop was the SDK's
argument model, never this contract — no version of this document ever published
that a key it does not name is accepted, so a call carrying one was always
outside the valid surface described here. What this document *did* call valid is
served unchanged, and that is measured rather than asserted:
`test_input_schema_agreement.py` holds each published schema's key set and its
handler's parameter set equal, per tool over the registered set, less the three
shared context keys it names; and `test_input_validation_wire.py`'s positive
control answers a valid call through the middleware and again on a server with
the seat lifted off, asserting the two results equal. **Scoped to keys no schema
names**: it says nothing about a key a schema does name, whose value refusals are
the published bounds, and nothing about the vocabulary and range refusals that
stay inside the tools.

**Seventh: `project.list` and `system.capabilities` refuse any argument.** Same
ground, and a narrower one: neither tool has ever had an argument in this
document or in any schema under `schemas/mcp/`, so nothing published as accepted
became refused. Sending no argument is unaffected — the census's one
`system.capabilities` call site passes `{}`, which is exactly what an empty,
closed `properties` admits. **Scoped to these two tools**: it says nothing about
the five project-scoped tools, whose arguments this document does define.

**Eighth: a `knowledge.search` `query` over 2,000 characters is refused instead
of truncated.** This one shares the two legs above but not the
never-published-as-accepted ground the sixth and seventh rest on, and the
difference is worth stating precisely. It is not a type-tightening: no *input*
schema existed before this change, so there was no published type to tighten —
the input contract was prose. The **bound** was already published, in two places.
`knowledge-search-response.schema.json` puts `maxLength: 2000` on the `query` it
echoes back, and this document has carried the same number since before SEC-12,
in the sentence under `review.findings` that derives `findingText`'s cut from the
bound `knowledge.search` puts on a `query`. So what changed is the *disposition*
of an over-bound query — from clamp to refuse — at a bound the contract already
published, which moves the behaviour toward the meaning the document already
published rather than away from it: the same ground the fifth exemption above
uses in those words. **Scoped to `query` on this one tool**: `limit` and
`maxTokens` still clamp, `findingText` still clamps, and no other published bound
changed disposition.

Each of the three is named as BREAKING in the Core changelog by the release that
shipped SEC-12, `[0.3.0] - 2026-09-16`, under its `### Changed`: the first three
of that section's four BREAKING entries, in this section's order
([CHANGELOG](https://github.com/theurian/theurian/blob/main/packages/theurian-core/CHANGELOG.md),
[#1179](https://github.com/theurian/theurian/issues/1179)). Those entries are
what protects an integrator.

**`system.capabilities.traceability`'s change of meaning is the ninth, exempted
on `milestone`'s form** ([#1034](https://github.com/theurian/theurian/issues/1034)).
Through 0.6.0 the schema said the flag reports "whether any tool answers FR-T3's
questions — which code implements a spec, which tests verify one";
[#1140](https://github.com/theurian/theurian/pull/1140) (`45c8451e`) made it
`true` and narrowed it to whether `knowledge.trace` serves a bounded traversal,
claiming none of those questions. A client written against 0.6.0 that reads
`true` would believe FR-T3 is served. Three facts ground the exemption. The flag
was `false` in every Core release through 0.6.0, so no release published `true`
under the old meaning: run on 2026-12-16, the loop below printed
`"traceability": False` for each of the 31 tags, `core-v0.1.0.dev0` through
`core-v0.6.0`. No plugin reads it: `git grep -n -w traceability -- plugins/`
finds a `keywords` entry in the plugin manifest and README prose naming
`knowledge.trace`. And Core is pre-1.0, the second shared leg above. **Scoped to
`traceability` alone**: it says nothing about any other capability, and the
BREAKING changelog entry is what tells an integrator.

```sh
for t in $(git tag -l 'core-v*'); do
  echo "$t $(git grep -h -o -E '"traceability": *[A-Za-z]+' "$t" -- packages/theurian-core/src)"
done
```

**The daemon's pre-parse refusals are the tenth**
([#1256](https://github.com/theurian/theurian/issues/1256),
[#1257](https://github.com/theurian/theurian/issues/1257); ADR-0031 Amendment 2).
Since 0.7.0, `PreParseScan` in `daemon/server.py` reads the raw bytes of each
authenticated POST body the router hands to the MCP mount, within
`MAX_REQUEST_BODY_BYTES`, and refuses, before the SDK parses it, one that holds
any of the shapes below within the scan's reach; some such bodies carried calls
0.6.0 served:

- a string, key or value, longer than `MAX_ENVELOPE_STRING_BYTES` (65,536) bytes
  on the wire outside the `arguments` member of the root object's `params`, or
  anywhere in a body whose root is not an object, such as `id`, `method`, the
  tool `name`, `params._meta`, an unknown top-level member or any string of a
  batch. That includes a string under an escaped spelling of `params` or
  `arguments`: the scan compares key bytes raw, so it reads that spelling as
  outside, where the parse decodes it to the same key;
- more than `MAX_BODY_TOKENS` (201,024, which is
  `2 × MAX_PARAMS_NODES + _ENVELOPE_TOKENS`) opening braces and brackets, commas
  and strings together;
- nesting deeper than `MAX_BODY_DEPTH` (34, which is `MAX_PARAMS_NESTING + 2`)
  levels;
- any of those limits passed inside a member the parse later drops, because a
  later duplicate key replaces it or a member that holds it;
- a NUL byte. Every UTF-16 or UTF-32 JSON text holds one, and the SDK's
  2026-07-28 transport path parsed such a body.

The scan's reach ends at the first close bracket or brace with nothing open to
close, which no JSON text holds. Only the NUL check reads past it: a body that
passes another limit only after that close is not refused here, and the SDK,
which cannot parse it, answers it with its own error.

The escaped spelling is the one face the published input schemas allow. A body
0.6.0 served stays within the other limits unless it repeats a key, is not
UTF-8, or carries more than the measured client below in what no input schema
governs, which is everything but a `tools/call`'s arguments: arguments within
`_unbounded`'s limits stay within the token and nesting limits beside that
client's envelope (`test_body_scan.py`). Under the escaped spelling, though, a
string is an argument once parsed, and an argument may pass
`MAX_ENVELOPE_STRING_BYTES`: `knowledge.proposeChange`'s `body`, for one, has a
`maxLength` of `MAX_REQUEST_BODY_BYTES` (26,214,400). The Core changelog's
`[0.7.0]` labels that face BREAKING.

A refused body gets HTTP 400 and
`{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Request refused before parsing: …"}}`
(`daemon/server.py`'s `_refused`). The message names the limit, and its value
for the three counted ones; it carries no byte of the body and is the same
wherever in the scan's reach the limit was passed
(`test_pre_parse_scan_wire.py::test_a_refusal_is_byte_identical_across_positions_and_echoes_nothing`).
It opens no session (`test_a_refused_initialize_opens_no_session`, in the same
file).

This exemption rests on the two shared legs above and on a ground of its own.
The scan reads every POST body, not only a `tools/call`, so here the census
counts every request body that code outside Core builds, the SDK's own client
included, keyed on
`git grep -l -E "jsonrpc|tools/call|ClientSession|streamable_http_client" -- . ':!docs' ':!*.md'`
and read hit by hit. Re-run at this change, it finds
`test_daemon_single_instance.py`'s helper and its unauthenticated `initialize`
literal, `tools/eval/wire.py`, and `examples/sample-project/query.py`, which
uses the SDK's own client; other end-to-end tests build theirs through
`daemon_session.McpClient`, and `tools/measure/` scripts through
`mcp_wire_session.mcp_session`, both from Core's tests. All but the SDK's client
serialize a dict, or send a literal, whose envelope is a few short members, so
none sends any of these shapes, and the SDK's own client, the one client
measured, does not either. The clients the plugins configure, Claude Code and
Codex (`git grep -l -E '127\.0\.0\.1:7419|/mcp"' -- plugins`), build their own
bodies outside this repository and are not measured here; for them this
exemption rests on the pre-1.0 leg above. A measured
2026-07-28 `tools/call` from the SDK's own client with every capability and a
trace context nests 6 deep; outside
`arguments`, the longest string that client sends is `_meta.tracestate`, 16,447
characters and up to 24,639 wire bytes against `MAX_ENVELOPE_STRING_BYTES`.
Those figures are recorded on `MAX_BODY_DEPTH` and
`MAX_ENVELOPE_STRING_BYTES`, and in the changelog entry. The MCP transports
require UTF-8, as RFC 8259 §8.1 does of JSON exchanged between systems; RFC 8259
§4 makes an object that repeats a name non-interoperable; and the refusal fails
closed, as above. **Scoped to the shapes refused before the parse.** For
example, a refused body posted to `/nope` gets the 400 where 0.6.0 answered 404, and one posted to `/mcp/`, which the SDK app's router redirects
with a 307 to `/mcp`, gets the 400 where 0.6.0's redirect led to the served
path. It says nothing about `_unbounded`'s post-parse limits,
nothing about the bearer check's `/health` 401 the same release changed, and
nothing about a limit added later.
The changelog entries are what tell an integrator. `protocolVersion` stays
`theurian/v1`.

**The eleventh: `knowledge.proposeChange` and `review.generateKnowledgeCandidate`
refuse a body over `MAX_SOURCE_FILE_BYTES` (8 MiB) in UTF-8**
([#691](https://github.com/theurian/theurian/issues/691)). It shipped in Core
0.6.0, under the BREAKING entry of that title in the Core changelog's
`[0.6.0]`, and is recorded here retroactively, under
[#1003](https://github.com/theurian/theurian/issues/1003) on 2026-12-30, after
shipping unexempted. At `core-v0.5.3` a body over 8,388,608 bytes in UTF-8
could be drafted. A 9,000,000-byte ASCII body passes that release's input
validation on both tools (`InputSchemaSet.validate`), in a request within the
transport's cap, and its draft checks no size: it writes
`request.body.encode("utf-8")` (`application/proposal_service.py:987` and
`:1019`, the same tag), and run on that body for a new item it wrote a
9,000,000-byte file. Such a body is now refused, and nothing is written. Its own
ground is that `theurian propose accept` already refused the proposal such a
draft wrote: through 0.5.3, accept read each incoming body through
`_read_within_project`
(`application/proposal_service.py:2831` at `core-v0.5.3`), whose
`read_source_file` raises `InputTooLargeError` over `MAX_SOURCE_FILE_BYTES`
(`security/paths.py:557`, the same tag). The refusal moved from accept to the
draft. It rests on the second shared leg above:
`[0.6.0]` follows `[0.5.3]`, so it is a pre-1.0 MINOR. **Scoped to a body's
size in UTF-8 on these two tools**: it says nothing about the published
`maxLength`, which still admits such a body (#691), or about any other bound.

**The twelfth: `review.generateKnowledgeCandidate` refuses a `fixCommit` it
cannot verify from this repository's own objects**
([#981](https://github.com/theurian/theurian/issues/981)). It shipped in Core
0.6.0, under the BREAKING entry of that title in the Core changelog's
`[0.6.0]`, and is recorded here retroactively, under #1003 on 2026-12-30, after
shipping unexempted. Through 0.5.3, a shallow clone's boundary commit verified
for any path in its tree, and a partial clone fetched an unfetched commit or
tree from its promisor and could verify; 0.6.0 refuses both. Its own ground is
the fifth's and the eighth's: the change moves the behaviour toward a meaning
this contract already published. At `core-v0.5.3`, the `fixCommit` description
in `review-generate-knowledge-candidate-input.schema.json` said "the commit
must resolve here and must have touched the `filePath` the stored thread is
anchored to". A boundary commit that verifies for any path does not show it
touched that file, and an object fetched from the promisor did not resolve
here. It rests on the second shared leg above, as the eleventh does. **Scoped
to these two clone shapes**: it says nothing about the published `fixCommit`
grammar, about a commit that resolves here and touched the file, or about
[#1016](https://github.com/theurian/theurian/issues/1016)'s case on git below
2.45.

**Four BREAKING entries shipped in breach of the rule above: recorded, not
exempted.** Each shipped under a released `theurian/v1` with no bump, and is
recorded here under #1003 on 2026-12-30. No recorded leg holds for any of them.
The second shared leg needs a pre-1.0 MINOR. The ground `milestone`'s exemption
used, a `dev` line with no known external integration, is the one that leg rules
out because Core is on PyPI, and Core was on PyPI at both releases: the first
uploads of `theurian` 0.1.0.dev0, 0.1.0.dev11 and 0.5.1 are dated 2026-08-07,
2026-08-25 and 2026-10-05 (UTC) on PyPI. No consumer census, the first shared
leg, is recorded for any of them. The four stay unexempted, and a bump or a new
leg is the owner's decision.

- `[0.5.1]`'s *`theurian propose` and `knowledge.proposeChange` refuse a
  sensitivity below the item's*. `[0.5.1]` follows `[0.5.0]`, so it is a PATCH.
  The refusal is the draft half of part 2 of the fix for GHSA-v2qg-23fc-7fqp
  (HIGH), in `[0.5.1]`'s Security entry, and the call it refuses, naming
  `sensitivity: public` on an `internal` item, is the one that entry records
  working over MCP in the default configuration.
- `[0.1.0.dev11]`'s *a new `fallbackReason`, `serving-profile-mismatch`, joins
  the published enum*. `[0.1.0.dev11]` is a development release of 0.1.0
  following `[0.1.0.dev10]`, not a MINOR. The value fires only when a build's
  disclosure flavor is unrecorded or differs from the sensitivity ceiling in
  force (`mcp/search.py:445-451` at `core-v0.1.0.dev11`), and that ceiling
  arrived in the same release, under its *Added* entry *A deployment declares
  one sensitivity ceiling, and it is enforced*.
- `[0.1.0.dev11]`'s default ceiling, under two entries: *the shipped default
  sensitivity ceiling is `internal`, so `confidential` and `restricted`
  knowledge is withheld until an operator raises it*, and *`knowledge.status`'s
  `itemCount` and `itemsByStatus` are narrowed by the ceiling*. Not a MINOR, as
  above. The first entry's old behaviour is "every level was served, because
  nothing read the label"; now a deployment that declares no serving profile
  has the ceiling `internal` (`DEFAULT_CEILING`,
  `application/authorization.py:90` at `core-v0.1.0.dev11`). Content above it
  is withheld from `knowledge.search`, `knowledge.get` and `knowledge.status`'s
  counts (`mcp/tools.py:748`, `:762`, `:862` and `:980`, the same tag). That
  entry measured the old default: a default `knowledge.search` returned four
  `confidential` items in its top six, and `knowledge.get` served a
  5,058-character `confidential` body. The counts are narrowed because,
  unnarrowed, they would be "a statistic over rows the caller may not see", in
  the second entry's words, and `knowledge-status-response.schema.json` changed
  only its `description`s between `core-v0.1.0.dev10` and `core-v0.1.0.dev11`.
