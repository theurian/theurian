# ADR-0043: `knowledge.impact` aggregates the gated trace and declares its population

- Status: proposed
- Date: 2027-01-01
- Deciders: Theurian maintainers
- Requirements: FR-T2, FR-T3, SEC-8, SEC-13, SEC-15
- **Resolves** [`docs/roadmap.md`](../roadmap.md) §9 ADR candidate 7 — the
  semantics of impact analysis
  ([#278](https://github.com/theurian/theurian/issues/278))
- Situates against [ADR-0040](0040-traceability-representation-and-edge-sources.md)
  (the walk this reuses, decisions 6–9),
  [ADR-0042](0042-opt-in-historical-access-along-the-supersedes-chain.md)
  (`includeSuperseded`),
  [ADR-0038](0038-specification-folds-into-a-knowledge-kind.md) (a specification
  is a knowledge `kind`, not yet a member),
  [ADR-0039](0039-closed-set-extension-compatibility.md) (how a closed set reaches
  the wire), and [ADR-0016](0016-state-hash-covers-the-working-tree.md) and
  [ADR-0017](0017-sqlite-schema-versioning.md) (what the state hash covers)

**This ADR ships no code.** Phase E implements it: E1b writes the battery
*Compliance* names, RED first; E1c the tool and its schemas; E1d the benchmark.

**Source facts were read at `origin/main` `17d02615`.** Source paths are
relative to `packages/theurian-core/src/theurian/`; paths beginning `docs/`,
`schemas/`, `tools/` or `.theurian/` are from the repository root, and test
files are under `packages/theurian-core/tests/integration/`.

## Context

### What is asked

#278, verbatim: "`knowledge.impact` = a bounded traversal over recorded edges,
aggregated by node_type, each item carrying confidence — **no semantic
inference**." And: "the population declaration becomes a schema-required field;
the two-corpora equality property is extended to impact responses (aggregate
counts must not vary with withheld nodes); traversal bounds are recorded as
SEC-8-class limits."

Roadmap §6 principle 2 (`docs/roadmap.md:759-764`), verbatim:

> Any `knowledge.impact`-style answer this project ever ships must state, as part
> of the answer:
>
> - **the commit it was measured against**,
> - **the number of recorded edges the traversal actually walked**, and
> - **that coverage is not guaranteed.**

Phase E's *Tests* row (`:914`) adds a shape: "an item with zero edges returns an
empty report *plus* its population declaration".

### What exists

- **The walk is `knowledge.trace`'s.** `run_trace` (`mcp/trace.py:73`) and
  `_Walk` (`:160`) live in the MCP layer. The handler builds one request's memo
  and both gates with `_trace_gates` (`mcp/tools.py:1270`) and calls `run_trace`
  once (`:2611-2625`). The bounds (`mcp/trace.py:30-33`) are a depth of at most
  4, default 2; 100 nodes, the start among them; and 500 edges and relations
  together (`:271`). A limit truncates the walk; a depth out of range is refused
  (`:87-89`). Every store read, the walk record's included, runs inside one
  `read_snapshot()` (`:100-111`).
- **Principle 2's statements are on trace's wire, with three gaps.**
  `knowledge-trace-response.schema.json` requires seven `recordedEdges*` fields
  and `truncated` (`:12-19`), mapped to the principle by ADR-0040 decision 7.
  (i) There is no state hash — "Nothing here keys on `state_hash`"
  (`mcp/trace.py:9`) — and `recordedEdgesCommit` is null when no walk is recorded
  or there is no Git history. (ii) `recordedEdgesWalked` is `len(walk.edges)`
  (`:122`), so it leaves out the relation hops that spend from the same 500.
  (iii) The coverage constant is `"not-claimed"` (`:127`), where the principle
  says "not guaranteed".
- **Nothing aggregates by node type.** The precedent is `knowledge.status`'s
  `itemsByStatus`, counted after the gate with no withheld count (T-17).
  `TraceNodeType` has 12 members (`domain/enums.py:164-175`). The one edge writer
  writes `code` → `knowledge`, `related_to`, confidence 1.0
  (`domain/refs_trailer.py:132-146`), so only those two node types occur:
  `git grep -n -F 'TraceabilityEdge(' 17d02615 -- packages/theurian-core/src`
  prints that line and the store's decoder (`infrastructure/sqlite/store.py:1987`).
- **An item's `kind` is read and never published.** The gate's metadata read
  projects `kind` (`infrastructure/sqlite/store.py:1809`) into the
  `KnowledgeItem` the memo holds. `result_payload` (`mcp/results.py:89-116`)
  carries no `kind`, and
  `git grep -n -P '\.kind\b' 17d02615 -- packages/theurian-core/src/theurian/mcp`
  prints one line, `review_search.py:523`, a review record's kind. `KnowledgeKind`
  has 11 members and no `specification` (`domain/enums.py:61-71`; ADR-0038
  decision 1).
- **Of the two units a walk follows, only an edge carries a confidence.**
  `TraceabilityEdge.confidence` is checked to lie in [0, 1]
  (`domain/specification.py:106`); `KnowledgeRelation` has no confidence field
  (`domain/knowledge.py:434-442`). An item's evidence carries one too:
  `KnowledgeEvidence.confidence` (`domain/knowledge.py:487`, checked at `:491`),
  written by `addEvidence` (`application/migration_engine.py:595`) and stored
  (`infrastructure/sqlite/store.py:1493`). The walk reads no
  `knowledge_evidence` row: nothing under `mcp/` calls `list_evidence`.
- **Trace takes no admission gate.** `AdmissionGate` is acquired at
  `mcp/tools.py:2376`, `:3018` and `:3323`, for `knowledge.search`,
  `review.findings` and `review.search`
  (`git grep -n -F '.acquire(' 17d02615 -- packages/theurian-core/src/theurian/mcp`).
  Trace's bounds are recorded in ADR-0040 decision 7 and
  [`mcp-tools.md`](../protocol/mcp-tools.md) `:475-477`, not under SEC-8, which
  names parser input ([requirements](../architecture/requirements-analysis.md)
  `:241`), and not in T-6.
- **The state hash is published under a recorded exemption.** `knowledge.status`
  publishes `stateHash`, and `knowledge.search` publishes the same string as
  `retrieval.snapshotId`. T-17's equality names both as fields that move between
  its two corpora, exempted as query-independent
  ([threat model](../security/threat-model.md) `:5143-5155`, `:5192`; #19). The
  hash covers the whole working tree (ADR-0016) and the schema version
  (ADR-0017). ADR-0037 declined to stamp it on an export for that reason
  (roadmap §9 candidate 8).
- **The data is empty.** At `17d02615`, no first-parent commit carries a `Refs:`
  line: `git rev-list --count --first-parent --grep=^Refs: 17d02615` prints 0,
  of 586. `.theurian/migrations/` holds no operation other than `createItem` and
  `upsertRevision`:
  `git grep -n -P '^\s*-?\s*op:\s*+(?!createItem\b|upsertRevision\b)' 17d02615 -- .theurian/migrations`
  prints nothing. The trailer being the only edge writer, every impact report on
  the dogfood corpus would be the zero-edge report (inferred).

## Decision

### 1. One walk: impact is trace's response plus what it derives

- **Impact calls `run_trace` once, with the gates and memo `_trace_gates` builds,
  and reads the store nowhere else.** Its response is `knowledge.trace`'s
  response to the same arguments, unchanged, plus the fields decisions 2–4 add,
  computed from that response, the walk's admission record (decision 3), and
  the `kind` of each admitted `knowledge` node, which the memo holds from the
  gate read. E1c adds the admission record to `_Walk` and no field to trace's
  response, which an existing test holds (*Compliance*).
- "One gate path" names that structure: one `run_trace` call per request, gates
  from `_trace_gates`, and no other read, so every item is reached by a recorded
  hop and nothing is inferred from a body, a title, a name or `scope.paths`.
  E1b holds the effects (decision 8, families 6 and 7).
- The input is trace's six parameters, with their defaults and bounds
  ([`mcp-tools.md`](../protocol/mcp-tools.md) `:466-473`), and nothing else.
- **Rejected: extract an application-layer service first.** It refactors
  `mcp/trace.py`, which D2c also changes, for no new behaviour.
- **Rejected: counts and items only, without trace's arrays.** Each edge's
  evidence, the citation, would take a second call, and family 7's check would
  compare two partial views instead of restricting one response's keys.

### 2. The aggregate: items by node type, and `knowledge` items by kind

- An **item** is a node the walk admitted, the start excepted. The start stays
  in `nodes`, as trace publishes it, and in no count: "zero edges returns an
  empty report" leaves no room for it, and a non-`knowledge` start is the
  caller's own string, never gated (`mcp/trace.py:102`).
- The **aggregate** counts items by `nodeType`, and `knowledge` items also by
  `kind`. It counts items alone, so, like `itemsByStatus`, it is taken after the
  gate; no withheld, pre-gate or stored count is published. It never counts the
  memo, which the gates fill before `_admit` can refuse on a full limit
  (`mcp/trace.py:207`, `:227`, `:240`, `:267`), so at a truncation the memo can
  hold a cleared row the walk did not admit. A type or kind with no item has no
  entry: the zero-edge report's aggregate is empty, and no response lists the
  vocabulary.
- **`kind` is the one stored attribute impact publishes that no MCP tool
  publishes today**; every other field it adds is computed from the walk. Every
  counted row passed `_gated_endpoint` (`mcp/tools.py:1137`), the judgement
  `knowledge.get` applies to a relation's endpoints with `includeUnapproved`
  false, so a kind is never a withheld row's; E1b holds this (decision 5).
- E1c publishes node types and kinds as strings, never as a wire `enum`
  (ADR-0040 decision 8; ADR-0039 decision 9's ground), so adding E0-3a's
  `specification` member needs no impact schema change. ADR-0039 decision 9, as
  its Amendment 5 extends it, lists four response fields, each publishing a
  `relationType` or an operation name, and no MCP response publishes a `kind`
  today; E1c amends it (*Compliance*).
- **Rejected: node type alone.** ADRs, conventions and, after E0-3a,
  specifications are all `knowledge` nodes, so the roadmap's *User value* — "a
  list of ADRs to reconsider, implementations to touch, and tests to run"
  (`docs/roadmap.md:908`) — would read as one undivided count.

### 3. Confidence: each item's admitting hop, as recorded

- Each item carries three things:
  - the **hop that admitted it**, an entry of the response's `edges` or
    `relations`;
  - the **depth** at which it was admitted, from 1 to the request's `depth`;
  - that hop's **confidence**: an edge's stored value, as trace publishes it,
    or `null` for a relation hop, meaning *no confidence is recorded for this
    hop* (`KnowledgeRelation` has no such field).
- An edge's confidence is reported exactly as recorded and **never combined**
  along a path or across hops. A depth-3 item carries its own hop's value, and
  `depth` is what says it is three hops away. ADR-0040 decision 1 defines the
  value as a marker, not a strength: 1.0 "records that the declaration is
  explicit, a person wrote it" (`:255-258`).
- Today every recorded edge carries 1.0, because the one writer sets it
  (`domain/refs_trailer.py:143`), so on today's data the field distinguishes
  nothing. ADR-0040 decision 1 admits that one source; a source writing less
  would be an inferred source, such as its rejected alternatives (ii) and (iv),
  and a new decision.
- **Rejected: 1.0 for a relation hop**, as
  [`traceability.md`](../architecture/traceability.md)'s "Explicit edges get
  confidence 1.0" suggests. An `addRelation` is explicit too, but no stored row
  holds the number, so a caller could not tell a recorded 1.0 from a supplied
  one; `null` says what the record says. **Rejected: a path product, or a
  maximum over parallel hops**, numbers impact would compute, not read.
- **Rejected: an item's `addEvidence` confidence.** The walk does not read it,
  and reading it would be the second read decision 1 forbids. It grades belief
  in the item's own claim, not the item's relation to the start.

### 4. The population declaration, schema-required

E1c's response schema requires these nine fields, and none claims completeness:

| Field | As on trace? | Carries |
| :-- | :-- | :-- |
| `recordedEdgesCommit` | yes | the commit the stored edges were collected at; `null` when no walk is recorded or there is no Git history, which is a statement and not an omission |
| `recordedEdgesWalked` | yes | the recorded traceability edges in the response, counted after the gate |
| `recordedRelationsWalked` | **new** | the relation hops in the response, counted after the gate |
| `recordedEdgesHistoryShallow`, `recordedEdgesDepthBounded`, `recordedEdgesBudgetBounded`, `recordedEdgesCapped` | yes | where collection stopped (ADR-0040 decision 7) |
| `recordedEdgesCoverage` | yes | `const: "not-claimed"`, with a description that says coverage is not guaranteed, in those words |
| `truncated` | yes | whether a limit stopped the walk |

**The zero-edge report is a required shape.** It has an empty aggregate, no
items, no edges or relations, the start alone in `nodes`, both walked counts at
0, and all nine fields present.

**Gap (i), the state hash: not added.**

- *For adding it.* The response would name the canonical state its relation hops
  and gate decisions were read from, as status and search do. It would be the
  same string, under #19's exemption (threat model `:5192`), taken from the one
  `_resolve` each request makes (`mcp/tools.py:1822`). Decision 5's equality
  would then have to name it as the one recorded exception, as T-17 names
  status's and search's exceptions, and no sentence could call the whole
  response byte-identical.
- *For not adding it.* The whole response stays byte-identical across the two
  corpora with no exception (decision 5), the population fields stay trace's
  plus one, and it matches ADR-0037's refusal to stamp the hash on an artifact.
  #278's basis, "the commit it was measured against, the recorded-edge count,
  and "coverage: not guaranteed"", is present in full.
- *The cost, stated.* No impact field names the migration state. A caller that
  needs it reads `knowledge.status`'s `stateHash`, in a separate request. That
  request may see another state if an apply lands between the two.

**Gap (ii): a separate count.** `recordedEdgesWalked` keeps trace's meaning, so
one name never means two things across the two tools, and relation hops get
`recordedRelationsWalked`. The two come from different records, a trailer on a
commit and a relation in a migration, and decision 3 reports their confidence
differently. Together they are principle 2's "number of recorded edges the
traversal actually walked", and their sum is at most 500 (`mcp/trace.py:271`).

**Gap (iii): the constant stays `"not-claimed"`,** trace's constant for the same
field name, so a caller reading both tools meets one value. The principle fixes
a statement, not a token: the field's description states "coverage is not
guaranteed" verbatim (E1c), and "not claimed" asserts no more than that.

### 5. Two-corpora equality, over the whole response

Corpus A holds a withheld item W and every relation naming it. Corpus B never
held W. Both share one Git history (ADR-0040 decision 9). **Every impact
response, aggregate and items included, is byte-identical between A and B.** No
field is exempted, because decision 4 adds no state hash.

E1b holds this with two files, neither written yet:

- `test_knowledge_impact.py`, reusing `test_knowledge_trace.py`'s `corpora` and
  `withheld_corpora` fixtures, which withhold W as a draft, as confidential, or
  with no revision. It asserts byte equality at every start the trace battery
  uses, at a start whose only edges and relations reach W (the zero-edge report
  in both), and at the truncation point. At least one leg gives W a `kind` that
  no shared item has, so that a kind read from W would add an entry and not only
  move a count: every item `test_knowledge_trace.py` builds is of kind
  `architecture` (`:114`, `:174`, `:690`, `:706`).
- `test_impact_field_classes.py`, which classifies every pointer of impact's
  response schema, as `test_trace_field_classes.py` classifies trace's, and
  holds each equal across the pair.

### 6. Limits: trace's, recorded as SEC-8-class

- **Impact takes trace's bounds unchanged** (`mcp/trace.py:30-39`): a depth of 1
  to 4, default 2; 100 nodes with the start; 500 edges and relations together;
  `startId` at most 1,000 characters; each vocabulary parameter at most 200. So
  an impact response has at most 99 items.
- **E1c's schema declares `maxItems`:** 100 for `nodes`, 500 for `edges`, 500 for
  `relations` and 99 for the items. Trace's `relations` declares none
  (`knowledge-trace-response.schema.json:97-114`), though `_admit` bounds it
  (`mcp/trace.py:271`); this record leaves trace's schema unchanged.
- **These are SEC-8-class limits, without SEC-8's timeout.** SEC-8 names parser
  input; #278 and the roadmap's *Security* row (`docs/roadmap.md:913`) extend
  its class to a traversal. E1c records the bounds in T-6's query-side material,
  stating that impact, as trace, has no wall-clock or concurrent-occupancy bound.
- **No `AdmissionGate`.** Impact's store reads are trace's (decision 1). ADR-0040
  decision 7 bounds their pre-gate rows by 100 times the largest stored fan-out,
  with one gate read per endpoint per request. What impact adds is a pass in
  memory over at most 99 items and 500 hops. A gate on impact alone would bound
  nothing a caller cannot spend through `knowledge.trace`, which takes none and
  makes the same reads (family 6). If a later decision gates trace, impact takes
  the same gate in the same change.

### 7. No history opt-in in v1

Impact takes no `includeSuperseded` and no `includeUnapproved`. It walks the
default population only, with the gates `_trace_gates` builds
(`include_unapproved=False`, `mcp/tools.py:1283`, `:1293`). ADR-0042 decision 1
confines the history predicate to two paths, `knowledge.get` and
`knowledge.trace` with `includeSuperseded: true`, and impact is not a third.
**Rejected: accepting it**, which would add a path to a disclosure surface with
no use the roadmap names.

### 8. The eight observable families

| # | Family | Its face in an impact response | Held by | Owed check |
| --: | :-- | :-- | :-- | :-- |
| 1 | A published field | The aggregate, the per-kind counts, the items with their depth and confidence, and the two walked counts | Each is a function of admitted units (decisions 1–3) | E1b: byte equality over the whole response, including a start whose only edges and relations reach W |
| 2 | Which rows, or which part of a row, reached a field | A withheld node taking one of the 100 slots, or admitting an item first, would move the truncation point or an item's admitting hop | Limits count gated units only (ADR-0040 decision 7), and an admitting hop is a gated unit | E1b: byte equality at the truncation point, at a start with more than 100 visible neighbours plus edges to W |
| 3 | A duration | Trace's faces: #702's existence term at a gate read, and the T-17a relation-row term (ADR-0040, amended 2026-12-16, item 1) | Inherited, not zero, and not claimed to be zero. The aggregation pass reads no row | Recorded here, not re-measured. ADR-0040's measurement covers the reads, which are trace's (family 6) |
| 4 | A statistic over rows the caller may not see | A count over stored edges, relations or items | None is published: the aggregate and both walked counts count admitted units | E1b: `test_impact_field_classes.py` classifies no pointer as computed before the gate |
| 5 | An error that fires for one input and not another | A start at W against a start at an absent id; a hop to W | A `knowledge` start is refused as trace refuses it, with `knowledge.get`'s absent-id message after the SDK's prefix naming the tool: both call `_refuse_unreadable_item` (`mcp/tools.py:1351`, called at `:2519` and `:2609`). A hop withholds and never errors. A withheld row with a member this Core lacks decodes before the gate, which is ADR-0040 row 9's face, deferred to [#853](https://github.com/theurian/theurian/issues/853) | E1b: identical refusals for a start at W and at an absent id, equal to `knowledge.get`'s once the prefix is removed |
| 6 | A resource the query consumes | Rows read and gate calls: a relation row naming W is read and dropped in A, and does not exist in B (T-17a) | Trace's bound (ADR-0040 decision 7, and its 2026-12-16 amendment, item 2). Impact adds no read | E1b: impact's rows materialised and gate calls equal trace's for the same request, in both corpora |
| 7 | Another tool reaching the same content | `knowledge.trace`, `knowledge.get` and `knowledge.status` on the same items | Trace: impact carries trace's response unchanged. Get: impact publishes no relation field that `get` withholds and no title, body or excerpt (ADR-0040 decision 7), and `kind` only for rows `_gated_endpoint` clears. Status: the aggregate is counted as `itemsByStatus` is, and impact publishes neither of status's exempted fields, `stateHash` and `appliedMigrations` | E1b: for every start in both corpora, impact's response restricted to trace's keys equals trace's, and its added fields equal a recomputation from that response and the admitted nodes' kinds; one start truncates on a `knowledge` admission, where the memo holds a cleared row the walk did not admit (decision 2), which `test_knowledge_trace.py`'s limit fixtures never do: they truncate on `code` admissions only (`:253-256`) |
| 8 | State, lifecycle and concurrency artefacts | A request racing an apply; a database at another schema or engine version | One `run_trace` call, so one `read_snapshot()` holds every read, the kinds included (`mcp/trace.py:100-111`), and impact reads nothing after it | E1b: `test_trace_read_snapshot.py`'s race, run against impact. E1c: impact added to `TOOL_CALLS` (`test_canonical_store_corruption.py`) |

### 9. The exit demonstration rests on recorded data

- Phase E's exit criterion asks for "a spec change producing an impact report"
  on the dogfood corpus (`docs/roadmap.md:916`), which at `17d02615` holds no
  edge and no relation (*Context*). This record assumes no data it lacks.
- On 2026-12-30 the owner chose to grow that data through governed paths rather
  than restate the demonstration against a fixture (Phase E's E0, recorded
  outside this repository): `Refs:` trailers on commits to `main`
  ([`orchestration.md`](../contributing/orchestration.md)), and relations and
  specification items through `propose`, a pull request and `migrate apply`.
- **Under today's one source, whose item endpoint is a `knowledge` node whatever
  its kind (`domain/refs_trailer.py:137`; ADR-0038 Amendment 1), a specification
  start is a `knowledge` node with `kind: specification`.** ADR-0038 decision
  2's rule for a `SPECIFICATION`-typed node stands for the first source that
  writes one. The start needs E0-3a's `KnowledgeKind` member, which ADR-0038
  decision 1 leaves unadded, and an item landed through the governed path. A
  `startType: specification` start is the caller's own string; while no edge
  names such a node, it returns the zero-edge report.

## Consequences

### Positive

- **The population declaration becomes structure.** A response without it fails
  its own schema. Phase E's *Risks* row names this as what "turns 'claims no
  completeness' from an intention into a structure" (`docs/roadmap.md:918`).
- **One walk.** Impact's disclosure argument is ADR-0040 decision 9's, plus
  family 7's check that impact restricted to trace's keys is trace.
- **Each item cites the hop that reached it,** with that hop's stored evidence
  in `edges` and its confidence as recorded.

### Negative

- **An item's `kind` reaches the MCP wire for the first time** (decision 2).
- **No impact field names the migration state** (decision 4, gap (i)).
- **Each response is trace's plus decisions 2–4's fields**, and so larger.
- **E1c changes `mcp/trace.py`** for the admission record, and D2c changes it
  too, so E1c serializes after D2c.
- **Confidence distinguishes nothing on today's data** (decision 3).

### Neutral

- A new node type or kind changes no impact schema (decision 2).

## Alternatives considered

Each is stated, with its reason, where it was decided: decisions 1, 2, 3, 4
(each gap), 6 (the admission gate) and 7. Decision 5's alternative, a state hash
exempted from the equality, is gap (i)'s; decision 9's, a demonstration against
a fixture, was the owner's to reject.

## Compliance

**This ADR ships no behaviour.** It rests on one test that already passes;
everything else is owed.

Rests on enforcement that already holds:

- **Trace gains no field** (decision 1).
  `packages/theurian-core/tests/integration/test_knowledge_trace.py::test_the_response_holds_its_schema_the_walk_record_and_no_item_content`
  validates trace's response at a `knowledge` and a `code` start against its
  schema, whose top-level `additionalProperties: false` refuses an added key.
  Measured by perturbation in a scratch clone at `17d02615`: with one key added
  to `run_trace`'s response, both cases fail on that key; without it, both pass.

Still owed, with the slice that will satisfy it:

1. **E1b, written RED before E1c.**
   - `test_knowledge_impact.py`: the whole-response byte equality of decision 5,
     at every start, at the zero-edge start and at the truncation point, with
     the `kind` leg; the refusal comparison of family 5; the read comparison of
     family 6; the trace restriction and recomputation of family 7; and the
     zero-edge shape of decision 4.
   - `test_impact_field_classes.py`: every pointer of impact's response schema
     classified, none as computed before the gate, and each equal across the
     pair.
   - The race of family 8, run against impact.
2. **E1c.**
   - The tool; its input schema, with trace's six parameters and no
     `includeSuperseded`; and its response schema, requiring the nine fields of
     decision 4 and, as on trace, the SEC-15 triple (`contentClassification`,
     `mayContainInstructions`, `executable`;
     `knowledge-trace-response.schema.json:20-22`), declaring the `maxItems` of
     decision 6, with node types and kinds as strings and no `enum`, and
     descriptions that say *recorded* and state that coverage is not guaranteed.
   - The admission record in `_Walk`.
   - The bounds in T-6's query-side material, as decision 6 words them.
   - An ADR-0039 amendment naming impact's `kind` fields and the two
     `relationType` fields its response schema carries, on each `edges` entry
     and each `relations` entry, as Amendment 5 counts them for trace. It moves
     two pins in `packages/theurian-core/tests/unit/test_adr_0039_wire.py`:
     `test_no_mcp_response_publishes_a_knowledge_kind` (`:148`), which goes RED
     once code under `mcp/` reads a `.kind` attribute other than
     `review_search.py`'s `hit.kind`; and
     `test_a_governed_value_is_published_only_in_the_pinned_unenumerated_response_fields`
     (`:116`), which reads trace's response schema alone and must be extended
     to read impact's.
   - Impact in `TOOL_CALLS` and the tool-set pins. The history predicate's
     call-site pin, which D2c owes (ADR-0042 *Negative*), does not list impact.
3. **E1d.** Impact precision and recall on a ground-truth set built by hand over
   the dogfood corpus (`docs/roadmap.md:915`), once E0's data exists.

**What moves this record:** an edge source that writes a confidence below 1
(decision 3), a state hash on the impact response (decisions 4 and 5), or an
admission gate on trace (decision 6).
