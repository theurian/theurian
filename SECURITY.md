# Security Policy

## Reporting a vulnerability

**Do not open a public issue for a security vulnerability.**

Report privately through GitHub's ["Report a vulnerability"](https://github.com/theurian/theurian/security/advisories/new)
form, which creates a private advisory visible only to maintainers.

Please include: what you observed, how to reproduce it, the affected version,
your platform, and the impact as you see it. For Core that is
`theurian version --json`; for the Claude Code plugin it is the version `/plugin`
shows, or `version` in `plugins/claude-code/.claude-plugin/plugin.json` — the
Core command reports Core and the protocol, and the plugin is not in it. A proof
of concept helps but is not required to report.

### What to expect

| Stage | Target |
| :-- | :-- |
| Acknowledgement | 3 business days |
| Initial assessment and severity | 7 business days |
| Fix or mitigation for critical issues | 30 days |
| Coordinated disclosure | by agreement, default 90 days |

We will credit you in the advisory unless you tell us not to; say so in the
report and we will not name you. There is no bug bounty; this is a volunteer
project.

## How we handle a vulnerability

The section above is what a reporter does; this is what we do once a
vulnerability is known. **It does not change what a reporter should do: report
privately, whether or not a release exists**, and it does not change the credit
above: opt-out, not opt-in.

**Private handling ends when the fix is delivered, or ninety days after we
confirmed the vulnerability, whichever comes first — whether or not there is a
reporter to agree a date with.** Confirmation is the assessment the table above
gives seven business days, so the clock starts at most seven business days after
a report reaches us and, for a defect we found ourselves, when we accept it. Both
branches below inherit this. It is not a target for the fix; it is the point past
which the defect is described in public whether or not one has landed, because an
embargo with no deadline ends when somebody remembers.

What decides our handling is whether the artifact holding the defect has been
released. Theurian ships two on independent release trains
([ADR-0001](docs/adr/0001-monorepo-with-independent-artifacts.md)), and **both
are now released**:

| Artifact | State | What settles it |
| :-- | :-- | :-- |
| Claude Code plugin | **Released**, at `0.1.1` | the sha the `theurian` entry pins in [theurian-plugins](https://github.com/theurian/theurian-plugins)' `marketplace.json`, and the `version` in `plugin.json` at that sha |
| Theurian Core | **Released** — first at `0.1.0.dev0` on 2026-08-07, and repeatedly since | `git ls-remote --tags https://github.com/theurian/theurian 'refs/tags/core-v*'`, and the versions on [PyPI](https://pypi.org/project/theurian/). **Which release is current is settled there, not here**: this row states that Core has been released, which is the fact that routes a report, and it does not track the version, which changes at every cut |

Core tags are `core-v*` and plugin tags are `plugin-v*` (release process:
[Core](docs/contributing/release.md#4-tag),
[plugin](docs/contributing/release.md#4-tag-and-publish)) — pushed to that URL
rather than created, because a tag in a local clone or a fork distributes
nothing. **Read the exit code, not just the output.** `git ls-remote` exits 0
when it reached the remote, "whether it found any matching refs", and exits 128
with `fatal:` on stderr when it did not — so empty output at exit 0 means the
remote holds no matching tag, and a network failure does not look like that. Now
that `core-v0.1.0.dev0` exists, an empty result at exit 0 means the untag step in
[`release.md`'s yanking procedure](docs/contributing/release.md#yanking) was
performed.

**A development release is still a release here.** What flips the default to
private is that installs exist which a reader cannot fix by updating a checkout,
and `0.1.0.dev0` is on PyPI, built from a tag that does not move when `main`
does. The version's maturity decides which fixes it receives, under *Supported
versions* below; it does not decide which branch a vulnerability takes.

**A defect is routed by whose users it exposes, not by which tree it sits in**,
and where the two differ the users decide: a control living in Core's test tree
that keeps credentials out of what the plugin ships is routed by the plugin's
users.

Which tree an artifact ships is a fact about the build rather than about
ownership, and it is answered by the build rather than by a list kept here.
**`tar tzf` on the built sdist and `unzip -l` on the wheel are the answer for
Core**; the marketplace entry's `path` is the answer for the plugin. What that
returns today is wider than co-ownership suggests: `schemas/` is force-included
into both, and `packages/theurian-core/tests/` ships in the sdist, which the
release workflow uploads alongside the wheel. So a defect in either is Core's.
A tree that neither build emits — `tests/contract/`, `tests/e2e/`, `docs/`, this
file, the repository README, the workflows — reaches no artifact's users, and a
defect there is public. A document that states a control wrongly is corrected in
public: the correction is the mitigation, and a reader acting on a false claim is
the harm — what that correction may *say* is still the conditions' question.

**The plugin's delivery point is not a merge here.** The marketplace entry pins a
commit sha, so a fix on `theurian/theurian@main` reaches nobody until the pin
moves *and* the declared version is bumped with it (below) — and what travels
through it includes `hooks/hooks.json`, which wires `SessionStart` to a shell
script that runs in the user's session.

Either side of the boundary, the fix is recorded in the Security section of its
artifact's changelog ([Core](packages/theurian-core/CHANGELOG.md),
[Claude Code plugin](plugins/claude-code/CHANGELOG.md)) and in the
[threat model](docs/security/threat-model.md).

### A vulnerability in a released, supported artifact

Whoever found it: a private advisory before the fix is public, a release that
carries the fix, and the advisory published with it. Which releases are supported
is the table below. **Nothing extra has to be established to route a
vulnerability privately here.** That direction is deliberate: the pre-release
branch made public handling the thing that had to be argued for, and this side
makes private handling the default, because once a release exists there are
installs that a reader cannot fix by updating a checkout.

**This applies to vulnerabilities, not to every defect.** A released artifact's
ordinary bugs — a wrong message, a flaky test, a missing option — are public
issues like any other. What makes a defect a vulnerability is that it fails one
of the two conditions below; those conditions decided Core's *pre-release* branch
on their own, and on this side they decide only whether the private route applies
at all. **A defect that clears both is a public issue on this side too** — the
conditions outlived the branch they used to decide.

The fix is written in the temporary private fork a
[security advisory](https://github.com/theurian/theurian/security/advisories/new)
provides — the only route this repository uses to hold one back, and the steps
are [`release.md`'s *Fixing a vulnerability
privately*](docs/contributing/release.md#fixing-a-vulnerability-privately),
including what does not work inside that fork. The advisory is
published when the fix is **delivered, or ninety days after we confirmed the
vulnerability, whichever comes first — whether or not there is a reporter.** Most
of what this section governs we found ourselves, so a clock that starts at an
agreed date does not start at all; and delivery is a hand-driven act, so an
embargo without a deadline is one that ends when somebody remembers.

Delivered means something different on each train, and for the plugin it is not
the pin:

- **Core** — the release that carries the fix.
- **The plugin** — a bumped `version` in
  `plugins/claude-code/.claude-plugin/plugin.json`, published by moving the
  marketplace pin. Claude Code caches a plugin by its declared version
  ([release process](docs/contributing/release.md#2-version-and-compatibility)),
  so a pin that moves under an unchanged version reaches new installs only and
  leaves every existing install on the cached copy. `compatibility.yaml`'s
  `pluginVersion` moves with it; `release.md` holds that procedure. Nothing runs
  on a `plugin-v*` tag today, so that train is hand-driven end to end.

**Delivered means fetchable, not arrived.** Both trains end at something the user
does — an install command, `/plugin update` — and this repository documents no
push channel. The trigger is our act, not their upgrade; the reason private is
the default here is that a release leaves installs a reader cannot fix by
updating a checkout.

**What an advisory reaches differs by train**, and Core's move to PyPI is what
separated them.

- **Core** is a PyPI package, so an advisory from this repository can name an
  affected product — ecosystem `pip`, package `theurian`, and a version range —
  and one GitHub accepts into the
  [Advisory Database](https://github.com/advisories) reaches Dependabot.
  Declaring it is a choice made when the advisory is written, not a property of
  the form, and an advisory left without an affected product reaches only people
  who read this repository. **Core's advisories name the affected range**; step 5
  of [`release.md`'s *Fixing a vulnerability
  privately*](docs/contributing/release.md#fixing-a-vulnerability-privately) is
  where that happens.
- **The plugin** has no ecosystem to declare. It is distributed by a sha pin in a
  marketplace repository, which no dependency scanner reads, so an advisory about
  the plugin **is a public record, not a notification** — and publishing one
  moves nobody off the cached copy they already have.

A gap in the process around a release — a train with no CI, a marketplace
repository without required review, an unverified download in a workflow — has no
affected version an advisory can name, so its record is a public issue rather
than an advisory. **That is a statement about the mechanism, not a second routing
rule**: routing is still by whose users are exposed. Where such a gap has already
delivered something to those users, the fix takes the private fork above and the
public record follows it.

Yanking a broken release is
[`release.md`'s procedure](docs/contributing/release.md#yanking); the advisory
that accompanies it is step 5 of that document's
[*Fixing a vulnerability privately*](docs/contributing/release.md#fixing-a-vulnerability-privately),
which a yank does not reorder — `release.md` holds the steps, this file holds the
policy. Its "yank from PyPI" and "untag" steps are Core's alone: the plugin has
neither, and untagging cancels nothing that a sha pin distributes.

### The two conditions, and the pre-release branch that closed at the tag

> **Core's pre-release branch closed when `core-v0.1.0.dev0` was pushed.** A
> vulnerability found from that tag onward takes the branch above, on both
> trains.
>
> **The two conditions did not close with it.** The branch above decides what
> counts as a vulnerability by them, so they are stated below in the present
> tense because they still decide. What retired is the default they used to
> set — public handling — not the conditions themselves.

While Core had no released version for a GitHub advisory to name, that settled
only that an advisory was not the mechanism; it did not make public handling
automatic. A defect took a public branch — and, where it was not fixed at once, a
public issue or a description in the
[threat model](docs/security/threat-model.md), this project's most detailed
public security channel — only when **both** of these hold:

- **It exposes no credential, and no content held behind a boundary this product
  enforces.** Four things are out, each taken from where the product enumerates
  it rather than listed here from memory:

  - the MCP token, and anything weakening the 0600 file inside a 0700 directory
    that protects it (SEC-4);
  - knowledge read without presenting the token by any actor the
    [threat model's actor table](docs/security/threat-model.md) marks untrusted —
    another local process, a visited web page, a repository contributor, an
    external system, an agent reasoning over untrusted input (T-1, T-2);
  - content read by a caller not authorized for it. The axes enforced on the
    retrieval path today are exactly the WHERE-clause columns
    `SqliteIndexStore._scope` emits — re-derived from that source, not listed
    here from memory:
    <!-- enforced-axes:begin — the enforced-axis set and its count, pinned to _scope by tests/unit/test_gate_call_sites.py -->
    **three** axes: the project (`chunks.project_id`), approval status
    (`chunks.status`, the rule `may_surface` applies at the canonical gate) and
    the disclosure class this deployment serves (`chunks.sensitivity`, the
    expanded set `may_disclose` applies at that same gate).
    <!-- enforced-axes:end -->
    A defect in any of them is out (T-11, SEC-13). Tenant, ACL group and namespace
    are design intent that no retrieval predicate implements yet, and hold no
    content today, so nothing routes on them. Sensitivity used to be listed beside
    them and was not the same case: its values *do* vary — the migration schema
    accepts `public|internal|confidential|restricted` with no refusal (unlike
    tenant and ACL group, which are refused at write time), so a `restricted`
    document *is* ingested and returned, labelled, while nothing acted on the
    label. It is now enforced in four places rather than published in one: a
    build writes no row for an item above the deployment's declared ceiling, every
    retriever emits `chunks.sensitivity IN (…)` with the match, the canonical gate
    re-checks each candidate against the item's *current* class, and a
    `changeSensitivity` that moves an item past the ceiling its build ran under
    purges that item out of the published index in the same `migrate apply`
    (#119, ADR-0025). The two-corpora equality suite that ADR requires is
    parametrized over this axis in
    `packages/theurian-core/tests/integration/test_sensitivity_absence_proof.py`
    — one query against a deployment that held above-ceiling documents and one
    that never did, over all three of those mechanisms, with the whole response
    compared. The purge is not symmetric and the ADR records why — a
    reclassification *into* the
    ceiling waits for the next `theurian index build`, failing toward fewer
    results. This list moves when — and only when — `_scope`
    gains or drops a WHERE predicate; an axis that reaches the schema but not that
    clause has not moved it (#63, #119);
  - content withheld by approval state, supersession or retirement, read
    directly or **recovered** from any observable that moves with it (T-17) —
    not only a published field. The families are enumerated in
    [`CLAUDE.md`](CLAUDE.md): which rows or which part of a row reached a field,
    a duration, a statistic over rows the caller may not see, an error that
    fires for one input and not another, a resource the query consumes, another
    tool reaching the same content, and state or concurrency artefacts.

  What decides this is exposure or weakened protection, not whether a credential
  appears in the story: a defect that leaves a token where it belongs, still
  0600, has not exposed it. Only the residual of the first — an account already
  compromised — is the row this file puts out of scope further down.
- **A public description hands nobody reach they did not already have.** Measured
  from an attacker holding exactly what the defect requires, and the possible
  holdings are that same actor table plus one it does not list: **nothing at
  all.** That last is the case this condition exists for. `theurian doctor
  --report` output is what people paste into public issues, so describing a
  defect in that payload publishes a way to collect from strangers, and searching
  public issues needs no access. A defect an attacker can exercise only against a
  machine, a token or a session they already hold gives them no such reach.

**Recovered is the load-bearing word above.** T-17 recovered a sixteen-character
credential in 203 calls — an arbitrary secret, not a yes-or-no about a known one
— and condition 1's fourth item sorts it private. T-17a moved published values
too, but what it yielded was bounded to a vocabulary the caller already had: it
could confirm that a withheld document held a term they had seen elsewhere, and
could not produce one they did not. That bound is why it was described further
down this file and measured in the threat model rather than withheld — and the
withdrawal→purge trigger (#15) has since closed it for the status axis.

**A new member of that family is private until its side is established**, and two
kinds of argument establish it, both taken from cases this repository has already
settled:

- a **measurement** that extraction is bounded to the caller's existing
  vocabulary — the tables under T-17a in the threat model;
- a **structural argument** that no probe exists at all, because the published
  value does not vary with the query. `snapshotId` is the state hash and
  `knowledge.status`'s `appliedMigrations` and `stateHash` are the same shape:
  there is nothing for an attacker to vary, so there is nothing to measure.

Neither is a guess, and an unexamined observable is not covered by either.

**T-17 itself is published in full**, in the threat model and the changelog, and
it predates this rule. That is not what the rule would choose today; it is what
happened, and a description already public cannot be withdrawn — republishing
the file without it would hide a Critical defect from readers who have to judge
their own exposure, without removing anything from anyone who already has it. The
rule governs what happens next, not what has already been said.

Both conditions ask about disclosure, so an integrity or availability defect
clears them whatever its severity — a corrupted store and an unbounded query are
public at HIGH. That is deliberate: withholding a defect that exposes nothing
protects nobody, and the description is what lets a user judge their own
exposure.

Anything else — and anything where the answer is unclear — takes the same private
fork. While Core was pre-release, its public description followed the fix
reaching `theurian/theurian@main`, which is what an install from source gets; now
that Core is released, the delivery point is the one the branch above names.

None of this ever rested on nobody running the code. Theurian installed from
source before the first tag, and the threat model reasons about what a user has
on that basis.

### The decision this records

[#51](https://github.com/theurian/theurian/pull/51) fixed a `theurian doctor
--report` that could publish a bearer token it had read out of a client
configuration, while this file said no credential value entered that payload. No
advisory was filed, because Core had no released version an advisory could name.
That was a decision, and this section exists so that it reads as one.

**It would clear neither condition above** — and its own pull request sat public
for the two and three quarter hours before the fix merged, carrying a
reproduction. A source install from before `a5f1f18` still has the defect and
should update past it. The conditions are written down because judgement in the
moment produced that.

### Where each list in this section comes from

Every list above is derived rather than authored, and this table is how a later
editor checks that rather than extending a list from whatever case is in front of
them. Five review rounds found the same defect — a list written from the cases at
hand — in five different lists, so the table is the control, not a courtesy.

<details>
<summary>The derivation, list by list</summary>

| List | Derived from | Where to check it |
| :-- | :-- | :-- |
| Condition 1, the credential | SEC-4 | [requirements analysis](docs/architecture/requirements-analysis.md) |
| Condition 1, the untrusted actors | every row the actor table marks untrusted | [threat model](docs/security/threat-model.md) |
| Condition 1, the authorization axes | the predicates the retrieval path actually emits | `_scope` in `infrastructure/sqlite/index_store.py`; `may_surface` in `domain/enums.py` |
| Condition 1, the observables that can carry withheld content | the families table | [`CLAUDE.md`](CLAUDE.md) |
| Condition 2, what an attacker may already hold | the same actor table, plus *nothing at all*, which it does not list | [threat model](docs/security/threat-model.md) |
| Which tree ships with which artifact | the built distributions, not the ownership list | `tar tzf` on the sdist and `unzip -l` on the wheel; the marketplace entry's `path` |
| What *delivered* means on each train | the two release procedures | [release process](docs/contributing/release.md) |
| What settles a new observable's side | measurement, and query-independence | T-17a's tables in the threat model; `snapshotId` in `mcp/search.py` |

</details>

## Supported versions

Pre-1.0, only an artifact's latest MINOR release receives security fixes. Once
1.0 ships, this table will list a supported window.

| Artifact | Version | Supported |
| :-- | :-- | :-- |
| Claude Code plugin | 0.1.x | ✅ |
| Claude Code plugin | < 0.1 | ❌ |
| Theurian Core | 0.6.x | ✅ |
| Theurian Core | < 0.6 | ❌ |

**The rows name a MINOR series, not a version, because a fix never arrives as the
version that carried the defect.** PyPI does not re-accept a filename it already
holds, so a Core fix ships as a new release inside `0.1.x` — naming a single
version in the supported column (`0.1.0.dev0`, when this section was written)
would name a version to which no fix can ever arrive, and would go false at the
next release, leaving the only installable Core outside both rows. **Which
release currently occupies `0.1.x` is settled by the `core-v*` tag list and by
[PyPI](https://pypi.org/project/theurian/), and this file does not track it** —
the same refusal the README makes about the version it tells you to install.
A version written into this section would be a stale claim inside a security
document, which is the failure mode the MINOR series exists to avoid.

**A development release is supported on the same terms as any other**, and the
alternative is not a conservative default: routing turns on whether an artifact
has been released, so an unsupported row would leave the only Core anyone can
install in neither branch above.

Core's changelog opened that section ahead of the tag, because the release
workflow requires the section to exist before it will build — **an open changelog
section is not a release**, and until the tag, `theurian version --json`
reporting `0.1.0.dev0` was reporting a checkout. This file said the tag and the
published artifact were what would settle it. **Both happened on 2026-08-07**,
with `core-v0.1.0.dev0` pushed and its artifact published; that is a dated
record of the first release and not a statement about the current one, and every
release since is in the tag list and on PyPI.

## Theurian's security model

### What Theurian protects

- **The local endpoint.** The daemon binds `127.0.0.1` only, validates `Origin`
  and `Host` against DNS rebinding on every request the MCP app serves, and
  requires a bearer token with ≥256 bits of entropy on all of them. `GET /health`
  is the sole endpoint outside both, and it is outside both rather than only
  outside the token: it answers a cross-origin request with `{status, version,
  protocolVersion, dataDir, startedAt}`. That is nothing about projects or
  knowledge, and it is not nothing — `dataDir` is `~/.theurian`, so it names the
  OS user. See T-2 in the threat model.
- **The token.** Stored in a 0600 file inside a 0700 directory, and in the OS
  secret store where one is available. A world-readable token file is refused,
  not used. The token appears in no config file, no response body, and not in the
  daemon's log — the last asserted against a real daemon, and true because the
  header logging read so far never names `Authorization`, rather than because
  access logging is off. Other request headers are logged, for example an
  invalid `Host` or `Origin` header, verbatim (T-9). Redaction at a logging sink is the design
  ADR-0011 records and it is **not implemented**; there is no sink yet to apply
  it at.
- **The filesystem boundary.** Every path is resolved with `realpath` and checked
  for containment in the project root. `..` traversal, absolute paths, and
  symlinks that leave the root are all refused. What is checked is the whole
  *route*, not only where it ends: a path that steps out of the root and comes
  back — through an intermediate component, through a single component's own
  chain of links, or through `..` in plain text — is refused even though it
  resolves to a file inside the root.
- **Parser input.** Size, depth, and expansion-ratio limits, with safe loaders
  only (`yaml.safe_load`). External `$ref` targets are recorded as unresolved,
  never fetched.
- **Sensitivity boundaries (enforced on the build, and now on the answer).** The
  scope key identifying a RAPTOR summary node's tree includes project, tenant,
  sensitivity, ACL group, namespace, and status, and a node combining two
  sensitivity levels has no tree it could belong to — mixing impossible by
  construction rather than prevented by a check. Three refusals hold that:
  `domain/raptor.py`'s `SummaryNode` raises when a declared child scope disagrees
  with the node's own, `IndexableNode` raises when a declaration stands for no
  source, and `application/forest_builder.py` derives each declaration from the
  chunk or node it summarises. The sensitivity that key partitions on is the
  item's current classification, stamped at build time the way `status` is, so a
  `changeSensitivity` moves it on the next build; until then the built row keeps
  the label it was derived under, and what catches the difference is the canonical
  re-check on the item's current class rather than anything in the file (SEC-7).
  `theurian index build --raptor` writes the forest those refusals guard, and a
  test over a real build asserts that every leaf chunk a node was synthesized from
  agrees on all six components. **What this bullet by itself does not do is make a
  *sensitivity* serving decision**, and that decision is now made elsewhere rather
  than deferred: a build writes no row above the deployment's declared ceiling,
  and every retriever filters `chunks.sensitivity` and `nodes.sensitivity` on it
  before ranking ([#119](https://github.com/theurian/theurian/issues/119),
  ADR-0025). What the scope key contributes to that is uniformity, not permission
  — it is why a node has one class to test rather than a mixture. A node *is* read
  on an answer now — the retrieval CL added a summary retriever and
  `system.capabilities` reports `raptor: true` — but only as a router, and a
  node's text reaches the wire only as a surfaced leaf's `raptorPath` title, above
  a leaf that cleared the gate and whose ancestors share its six-component scope.
  So the build-time partition this bullet describes is exactly what bounds that
  title; it is not a serving control layered on top. The scope key itself is real
  and tested over all 64 component combinations (#115).
- **Approved knowledge.** No MCP tool can write it. Write-intent tools emit
  proposal files that a human reviews and merges.

### What Theurian does not protect against

Stated plainly, because a security model with unstated gaps is worse than none.

- **A compromised user account.** Anything running as your user can read the
  token file. Theurian raises the bar from "any script" to "already has your
  filesystem access"; it does not eliminate that class.
- **Malicious content you choose to ingest.** Theurian labels every retrieval
  result `contentClassification: untrusted-knowledge`,
  `mayContainInstructions: true`, `executable: false`. **Enforcing that label is
  the calling agent's responsibility.** Theurian cannot stop an agent that treats
  document text as instructions, and no MCP server can. This is a shared
  responsibility, and it is the most important line in this document.
- **Secrets already committed to your repository.** `theurian propose accept`
  scans both the bodies a proposal would land and the migration document that
  lands with them, and by default refuses to move any of it
  ([#198](https://github.com/theurian/theurian/issues/198),
  [#336](https://github.com/theurian/theurian/issues/336));
  `security.secretScan` in `.theurian/config.yaml` selects `block` — which is
  also what an absent key and an absent file select — or `warn`, or `off`.
  **That is one gate and a best-effort detector, not coverage.** It reads known
  credential shapes and flags strings that look randomly generated, so a secret
  resembling neither is invisible to it. In the document it reads the
  author-written string values: the `--title`, `--description`, `--label`,
  `--scope-path`, `--owner`, `--author` and `--namespace` values, `contentType`
  and the `createdAt`/`validFrom`/`validTo` dates, the free text and chosen
  names each operation carries, and every string of a source anchor —
  provider, sourceUri, repository, filePath, externalId,
  commitSha, blobSha. The sharp ones are the title and the anchor fields a
  result publishes verbatim — provider, sourceUri, repository, commitSha,
  filePath — because a credential in one reaches an agent that never opens the
  body; externalId and blobSha are scanned but not published. Since
  [#349](https://github.com/theurian/theurian/issues/349) the scan also reads the
  artifacts an acceptance lands, not only the fields it parses: the migration
  file's raw bytes, so a YAML **comment** and every field as written are covered;
  the migration filename, whose lower-case-kebab slug can spell only two
  credential families in practice (`sk-` and `xox`; the others need an upper-case
  letter or `_`); each landed body path; and the parsed `contentFile` value, now
  one of the document fields above. **What it does not read**, inside the
  document, is the fields where a mechanism already bars a reported secret: the
  ULID- and `contentSha256`-shaped identifiers, which the detector's class gate
  cannot fire on; and the fixed vocabularies (`kind`, `status`, `op` and the
  other enums). The
  date fields land nothing themselves, but a committed secret in one was
  reproduced verbatim by the rehearsal's date parse, so scanning pre-empts that
  with a redacted refusal under `block`. Since
  [#361](https://github.com/theurian/theurian/issues/361) a proposal's
  `evidence.json` is scanned too — whole-text, not field by field — even though
  `accept` never moves it: the command deletes the migration and the bodies and
  leaves the record behind, then tells you to open a pull request with the
  proposal directory in it, so an agent's free-text `reasoning` reaches Git
  history without being landed. Under `block` that refusal arrives *before* you
  are told to commit the directory. A record that is present but unreadable
  refuses under `block` and is skipped under `warn`; an absent one is allowed,
  because an interrupted draft legitimately has none. A credential spelled with
  JSON `\uNNNN` escapes is in the parsed value and not in the bytes, so this
  misses it — unreachable through the record `propose draft` writes, and a
  hand-edited file written to hide one is the adversary this detector already
  disclaims completeness against. Scanning at *draft* time is still a separate,
  owed control ([#330](https://github.com/theurian/theurian/issues/330)).
  `theurian ingest`
  runs no scan of its own, and needs none for a reason about *storage* rather
  than about coverage: **it stores no content at all** — it writes a manifest and
  holds what it read in memory — so there is nothing at that point for a scan to
  reach. What the canonical store holds is covered by the two controls that write
  to it and read from it. `theurian index build` scans every body it indexes
  ([#329](https://github.com/theurian/theurian/issues/329)), and with each body
  the source anchors and relation notes served beside it — every text channel of
  the **approved, in-ceiling corpus this deployment serves by default**, on every
  rebuild, so it reaches content that entered before the scanner shipped or
  through a migration written straight into `.theurian/migrations/` by hand,
  which never passes through `accept`. Three parts of the store are outside that
  population and are stated rather than implied. First, a `draft` or `proposed` body,
  reachable by a caller who passes `includeUnapproved`, is deliberately
  unscanned — the build never indexes it, and reading it into a published count
  would put the existence of withheld content into a number. Second, a
  `rejected` body is reachable under no flag and is unscanned for the same
  reason. Third, a **superseded revision** is unscanned for the same reason,
  while remaining in the canonical store, which is why rotating the value comes
  before superseding the revision and not after.
  **That build-time scan reports and does not refuse, and the reason is a
  boundary rather than a preference.** A
  secret that gets past `accept` becomes readable through `knowledge.search` and
  `knowledge.get` the moment `theurian migrate apply` writes it into the
  canonical store — before any `index build`, since search degrades to a
  canonical substring scan — so a build that refused to publish would deny
  ranking without hiding anything. Under `block` the index is published, the
  build exits non-zero, and `theurian doctor` reports `indexSecretScan:
  degraded` until a rebuild comes back clean; under `warn` it is reported and
  the exit stays 0. Nothing is ever retired automatically: the detector is
  best effort, and retiring an item on a false positive is silent data loss.
  Getting one out afterwards depends on which channel it is in: a new
  `upsertRevision` replaces a body, a title and a source anchor, a relation note
  needs `removeRelation` and survives superseding, and `deprecateItem` withholds
  all of them. Run a repository secret scanner — Theurian is not one and is not a
  replacement for one.
- **Network-level attackers.** The OSS Core is loopback-only by design. Exposing
  it to a network is unsupported. A hosted deployment requires TLS, OAuth 2.1,
  audience and scope validation, and tenant isolation — none of which the local
  daemon implements, because it does not need them and shipping half of them
  would be worse than shipping none.
- **Search ranking, for a request in flight during a withdrawal, or if the purge
  fails.** Retiring, superseding or rejecting a document used to leave its rows in
  the index file until the next `theurian index build`, and BM25 scores every
  result against statistics computed over that whole file — so a withheld document
  could change the relative order of two documents you *can* see, and which
  paragraph of one is excerpted, for any withheld content whatever it says (one of
  those statistics is the average document length, measured against SQLite FTS5,
  not reasoned about). `theurian migrate apply` now closes that window in the same
  command: on any withdrawal it publishes a purged build synchronously, so a
  search after the apply is scored against a file that no longer holds the
  withdrawn rows.

  Two residuals remain. A search already in
  flight at the moment the new build is swapped in finishes against the pre-purge
  one — that single request, not a standing gap. And if the purge itself fails,
  the stale build is marked and no longer served, but where that mark is not
  applied it can keep serving until you rebuild, with its statistics still
  counting the withdrawn rows (residual 2 of
  [T-17a](docs/security/threat-model.md) lists the cases); `migrate apply` reports this
  (`indexPurge` with `published: false`, `failed: true`, and a remedy), so it is
  visible rather than silent. The reasoning, the measurements and the closure are
  T-17a in [the threat model](docs/security/threat-model.md); this covers the
  **status** axis only. (Until 2026-12-19 this paragraph called both residuals
  "bounded and content-independent" and said the stale build "keeps serving
  until you rebuild"; both were false.)

  On the **sensitivity** axis the shape is different, because the exclusion
  happens earlier: a build writes no row for an item above the deployment's
  declared ceiling, so there is nothing above it in the file to price the rest
  ([#119](https://github.com/theurian/theurian/issues/119), ADR-0025 part 1).
  A `changeSensitivity` past the build's own ceiling now purges the item out of
  the published index in the same `migrate apply` (ADR-0025 part 2), the way a
  status withdrawal does, while the read predicate and the canonical re-check on
  the item's *current* class stand behind that purge. A reclassification *into*
  the ceiling still waits for the next build — ADR-0025's recorded residual.
  Tenant and ACL group carry no such residual: a migration naming a non-default
  value is refused at write time, so no row with one is ever built.
- **Cleartext of governed bodies transiting `$TMPDIR` during `propose accept`.**
  Every acceptance rehearses the whole migration set before it moves anything, and
  that rehearsal copies every referenced body — including `confidential` and
  `restricted` ones — into a temporary directory and rebuilds a fresh state
  database there. The directory is created `0o700`, owned by your process, and
  removed on every path (success, refusal, or a config error), so nothing is left
  behind; but if `$TMPDIR` is on a different volume than your project — an
  encrypted checkout with a plaintext `/tmp`, say — those bodies are written in
  cleartext to that volume for the duration of the command. Point `TMPDIR` at a
  volume with the protection your content needs. This is
  [ADR-0027](docs/adr/0027-accept-validates-before-it-moves.md)'s recorded
  residual.

## Personal data in review knowledge

Ingested review history contains author identity and opinions.

- Author identity is stored as the provider's stable ID plus a display name, so
  a display name can be redacted without breaking the identity graph.
- Redaction at ingestion is configurable.
- Ingested review evidence is durable, under `.theurian/review/` — not a cache.
  Upstream comments can be edited or deleted, so a discarded local copy may be
  unrecoverable: the source system is **not** guaranteed to still hold it
  ([ADR-0030](docs/adr/0030-github-review-ingestion-spawns-gh.md) decision 3).
- Deleting that directory can therefore be data loss rather than a cache miss.
  The SQLite serving store built from it is the deletable, derived half, and it
  rebuilds from those files.

**Retention: an upstream deletion does not propagate, and that is the trade this
design makes.** Durability and propagation are the same switch, and
[ADR-0030](docs/adr/0030-github-review-ingestion-spawns-gh.md) decision 3 chose
durability. A comment edited or deleted on GitHub therefore stays in
`.theurian/review/` as the run that fetched it landed it: a later run refreshes
what upstream still returns and **never deletes** what it no longer does — the
vanished record keeps its file and its stamp saying which run last saw it.
Nothing else revisits a landed file, so a record no later run fetches does not
change. A record the run *does* fetch is refreshed by writing a sibling
temporary and renaming it over the file, never by truncating the file in place —
so a run **interrupted** mid-write costs that refresh and not the copy already
on disk, which for an artefact with no rebuild is the difference between a stale
record and none. Interrupted is the word: nothing `fsync`s the temporary before
the rename, so a power loss can still leave the rename without the bytes. That
residual is recorded in `ReviewEvidenceStore._write_one` rather than closed —
closing it means measuring two `fsync` calls per record on a path that writes
one file per thread, per submission and per pull request.

**Removing an ingested comment is a manual operation.** Today it is one step:
delete that record's file under `.theurian/review/`. The file *is* the record,
and no other copy exists — there is no serving store to reconcile yet. When
ADR-0030's serve slice lands the SQLite store built from these files, the
remediation becomes two steps: delete the file, then rebuild the derived store,
which is the deletable half by construction. If the project commits
`.theurian/review/` — Theurian does not git-ignore it, and whether to commit it
is the project's decision — then deleting the file is a Git history question as
well, on the same terms as any other committed content.

**Display names are the part you can decide before ingestion, not after.**
`providers.review.redactParticipantNames` in `.theurian/config.yaml` is `false`
by default; set to `true`, `theurian review ingest` replaces every participant's
display name with one fixed placeholder before the record becomes a file, and
keeps the provider's stable id, so identity graphs survive the redaction. It is
read at ingestion and applied at landing, so it governs what a run writes rather
than what is already on disk.

**Where GitHub gives no stable id, the id that lands is a pseudonym rather than
the login.** The adapter records `external_id` as *node id or login*, so an
answer that carries no `id` for an author would otherwise put that author's login
— a name, under a setting turned on to remove names — into the record. Under
redaction such an id is replaced by `redacted~` and a truncated SHA-256 of it:
deterministic, so the same person keeps one identity across runs and projects,
and unsalted for the same reason. The `~` is deliberate — it is outside GitHub's
login charset, so a landed `redacted~…` is a substitution Theurian wrote and can
never be an account somebody registered. Read that as *the login is not in the file*,
not as *the login cannot be recovered*: the input space is small enough to
enumerate, so anyone holding a landed record and a list of candidate logins can
test them. Ids GitHub did answer with are kept verbatim.

If you operate Theurian somewhere with data-protection obligations, treat the
canonical store as containing personal data and apply your normal retention
policy to `.theurian/`.

## Sharing diagnostics safely

`theurian doctor --report --json` redacts by default rather than on request,
because its output is what people paste into public issues. Two different
mechanisms do that, and they cover different things.

**Paths Theurian itself put in the payload are substituted**, wherever they
appear: your home directory becomes `~`, the repository root `<repository>`, the
token file `<token file>`, the `theurian` executable `<executable>`, and a data
directory you chose yourself `<data directory>` — only the default
`~/.theurian` is left legible, because `~` is already anonymous. Those name your
account and your repositories, which is someone's private information even though
none of them is a credential.

**Values Theurian did not write are withheld rather than substituted.** A
diagnostic reports on configuration somebody else owns — Claude Code's MCP entry,
a LaunchAgent plist or systemd unit, another daemon's reply, the project
registry — and substitution cannot reach any of it, because a string the local
process never held has nothing to match against. So under `--report` those steps
say what differs without saying what it holds: a count of registry entries that
cannot be read, `<another data directory>` for a daemon serving somewhere else,
an exception's type without its message, and — for a configuration that differs —
**only the names of the fields Theurian itself writes**, with anything else
reported as a count.

That last rule is narrower than "names, not values", and deliberately.
A field *name* is only Theurian's to publish if Theurian defined it: a name read
out of your `~/.claude.json`, plist or unit file is whatever string you put in
key position, and one of them was a bearer token on a continuation line. So the
published vocabulary is fixed and already public in this repository.

Plain `theurian doctor`, read by the person who ran it, still prints all of it in
full — that is where the values belong, and where the remedy needs them.

This is not a general credential filter, and knowing what it does not cover is
part of using it:

- No knowledge body enters the payload for it to remove.
- Two credentials could have reached it, both from configuration Theurian reads
  and never writes: an `Authorization` header holding a literal token instead of
  `${THEURIAN_MCP_TOKEN}`, and a token pasted into a service unit's environment.
  Both are now withheld under `--report`. Theurian never creates either state;
  it is what it finds when someone else has.
- Still published, and **this list is not exhaustive**: a path outside the
  anchors above, a revealing filename, the mode of your data directory, how many
  migrations your repository has, whether Serena is configured, and Theurian's
  own field names. Every one of those is a fact about your machine that the
  diagnostic exists to report.

**Review its output before posting it anywhere public.** Redaction narrows what
needs that review; it does not replace it.

## Dependencies

Every dependency is pinned exactly, `uv.lock` is committed, and CI runs
`uv sync --frozen`. Dependabot proposes upgrades; CI decides; a human merges.
Each release carries a CycloneDX SBOM and SHA-256 checksums.

## Further reading

- [Threat model](docs/security/threat-model.md) — trust boundaries and the enumerated threats; its threat summary table is the authoritative register
- [Local MCP security](docs/security/local-mcp.md)
- [ADR-0011: local MCP authentication](docs/adr/0011-local-mcp-authentication.md)
- [ADR-0013: AI writes produce proposals](docs/adr/0013-ai-writes-produce-proposals.md)
