"""Turning a canonical state into an index build (FR-R2, FR-R3, ADR-0022).

Split out of :mod:`theurian.application.retrieval_service` for the reason
:mod:`theurian.application.visibility` was split out of it before: that file had
grown past the size at which it can be read in one sitting, and this is a seam
rather than a cut. It described itself as "three use cases over one index file",
and this is the one that *writes*. Everything left there reads.

The seam is real rather than arithmetic. Nothing here consults a
:class:`~theurian.application.visibility.Visibility`, because at build time there
is no caller to be visible *to*: the filters that apply are
:func:`~theurian.domain.enums.may_surface` against the operator's
``include_unapproved`` and :func:`~theurian.domain.enums.may_disclose` against
the deployment's serving profile, and they decide what is written rather than
what is shown. The equality property the query side exists to hold has no
counterpart here.

**Two build flavors, for two reasons that are not the same.** ``include_unapproved``
exists so an operator can guarantee a draft is not in the file at all; the
sensitivity filter exists because a row that *is* in the file is priced into the
FTS5 collection statistics -- ``N``, ``avgdl`` and the per-term document
frequencies -- that score every visible row against it, whatever a later query
predicate does (T-17a, ADR-0025 part 1). Excluding at build time is the choice
ADR-0025 left open and #119 settled: a read-side predicate alone leaves the
withheld text in the index, and the statistics it moves are observable without
ever returning it.

**The RAPTOR forest is derived here too, over the chunks that survived that
filter** (ADR-0008). It has to be: a summary of a withheld revision holds the
withheld revision's content, so the forest must stand on what was written rather
than on what the canonical store holds. Deriving it from ``indexable`` rather
than reading the rows back is what keeps the derivation a pure function of this
build's own output, which ADR-0008 decision 9's two-corpus equality rests on.

**The build is also SEC-11's second control** (#329, ADR-0027 decision 3's "still
owed"). Every served body passes through this loop on every rebuild, so a scan
here covers every text channel of the approved, in-ceiling corpus this deployment
serves by default -- the whole of it rather than the delta since the last build,
which is what reaches a secret that entered the corpus before the scanner
shipped, or through a migration placed by hand that never met ``propose accept``.
It is *not* the whole canonical store: a row this build refuses to index is
never read into a published count (T-17), and a superseded revision stays in the
store unscanned. The threat model and ``SECURITY.md`` record both.

It reports and never refuses: by the time a build runs, the content is already in
the canonical store and already served, so halting would deny ranking without
un-disclosing anything (:mod:`theurian.application.index_secret_scan` carries that
reasoning and the record the signal survives in).

Takes its collaborators by injection, so a build is testable without a database,
without an embedding provider, and without a summariser.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, final

from theurian.application.forest_builder import ForestBuilder
from theurian.domain.chunking import IndexableChunk, chunk_document
from theurian.domain.context import RequestContext
from theurian.domain.enums import Sensitivity, may_disclose, may_surface
from theurian.domain.errors import InvariantViolationError
from theurian.domain.identifiers import ItemId, ProjectId
from theurian.domain.knowledge import (
    KnowledgeRelation,
    SourceAnchor,
    authored_anchor_strings,
    served_content_hash,
    served_content_text,
)
from theurian.domain.ports.canonical_store import IndexBuildSession
from theurian.domain.ports.embedding import EmbeddingProvider
from theurian.domain.ports.index_store import IndexStore
from theurian.domain.raptor import IndexableNode
from theurian.security.content_secrets import MAX_FINDINGS, SecretFinding, scan_text
from theurian.security.existence import exists
from theurian.security.project_config import SecretScanPolicy

#: Chunks per embedding request. An API-backed provider caps request size, and a
#: local one gains nothing from an unbounded batch -- while an unbounded batch
#: holds the whole corpus and all its vectors in memory at once.
EMBED_BATCH: Final = 128


@dataclass(frozen=True, slots=True)
class IndexedSecretFinding:
    """One secret-shaped string in what this build indexed, and which item carried it.

    ``item_id``, not the text that was scanned. A location derived from the match
    would republish it and walk around the four-character bound
    :class:`~theurian.security.content_secrets.SecretFinding` holds -- the echo
    review found on the accept path (#349), where every location is now a literal
    this layer chose.

    An item id is not a literal, and it is admitted here on its own terms rather
    than by inheriting that argument. It is the operator's own identifier, bounded
    at construction to ``MAX_IDENTIFIER_LENGTH`` characters of lower-case
    dot-separated kebab-case (``domain.identifiers._DottedId``) -- so it carries no
    newline, no control character and no upper case -- and it is a *different*
    string from the ``title + body`` this scans. It is also the only thing a
    reader can act on: the remedy for a landed secret is to supersede the revision
    or retire the item, and both take this id.

    ``channel`` says *which* served string of that item, and it is empty for the
    document body -- the channel a reader assumes. Every non-empty value is built
    from literals this layer chose plus an integer index (``sourceAnchors[0]
    .sourceUri``, ``relations[2].note``), never from a key or an id read out of
    the corpus, so the whole location stays free of content for the #349 reason
    above. The index is a position in the list the serving surface publishes, so
    ``knowledge.get`` on the named item is where a reader finds the value.

    ``finding.line``/``finding.column`` are positions **within the string that was
    scanned**, which is the honest reading for every channel and not the same
    string in each. For the body channel that is ``served_content_text(title,
    body)``, the exact text the index chunks, so a finding in a title sits on line
    1 and one in the body is offset by the two lines the title occupies. For an
    anchor field or a relation note it is that field's own value, which is
    ordinarily one line -- so a column is an offset into a field a reader is
    looking straight at. Neither is an offset into a concatenation nobody can see.
    """

    item_id: str
    finding: SecretFinding
    #: Which served string of :attr:`item_id`, or empty for the document body.
    channel: str = ""

    def describe(self) -> str:
        """One line naming the item, the channel, the position, the family, and no more."""
        at = f"{self.item_id}:{self.channel}" if self.channel else self.item_id
        return self.finding.describe(at=at)


@dataclass(frozen=True, slots=True)
class IndexRequest:
    """What to index, and where to put it."""

    database: Path
    index_path: Path
    project_id: str
    state_hash: str
    index_build_id: str
    #: The disclosure classes this deployment serves, already expanded from the
    #: operator's declared ceiling (#119, ADR-0025). An item outside it writes no
    #: chunk row, and therefore no summary node either -- the forest is derived
    #: over what this build wrote.
    #:
    #: **No default, deliberately**, for the reason
    #: :func:`~theurian.domain.enums.may_disclose` has none: "everything is
    #: visible" is the state this filter exists to stop being implicit, and a
    #: default parameter is how it would come back. Every caller states it, which
    #: is four lines in the composition roots and a keyword in each test.
    visible_sensitivities: frozenset[Sensitivity]
    #: What to do about a secret in what this build would serve (SEC-11, #329).
    #:
    #: **No default, for the reason :attr:`visible_sensitivities` has none.** The
    #: value that would have to be the default is ``BLOCK``, and a defaulted
    #: security control is one a composition root can select by forgetting -- the
    #: failure ``ProposalService._scan_for_secrets`` records when it reads the
    #: policy itself rather than taking it injected. Here the policy cannot be
    #: read at this layer: a build is addressed by a *database path* and has no
    #: project root to find ``.theurian/config.yaml`` under. So the requirement is
    #: pushed onto the type instead, which is four lines in the composition root
    #: and a keyword in each test, and no caller can omit it silently.
    secret_scan: SecretScanPolicy
    #: Whether unapproved revisions are written at all. Off by default, so an
    #: operator who never opts in has a hard guarantee that no draft is in the
    #: file — not merely that a query filter is expected to hold.
    include_unapproved: bool = False
    #: Whether to derive a RAPTOR forest over what was indexed. Off by default,
    #: and for the same shape of reason: ADR-0008 decision 10 ships the forest
    #: opt-in, so that turning on a capability whose acceptance tests are owed
    #: and whose build cost is unmeasured is somebody's decision rather than the
    #: side effect of an upgrade. A build without it writes zero node rows.
    raptor: bool = False


@final
class IndexBuilder:
    """Turns a canonical state into an index build."""

    def __init__(
        self,
        *,
        store_factory: Callable[[Path], IndexBuildSession],
        index_factory: Callable[[Path], IndexStore],
        embedder: EmbeddingProvider | None = None,
        forest_builder: ForestBuilder | None = None,
    ) -> None:
        self._store_factory = store_factory
        self._index_factory = index_factory
        self._embedder = embedder
        self._forest_builder = forest_builder

    def build(self, request: IndexRequest) -> dict[str, object]:
        """Write a new index file from a canonical state.

        Unapproved revisions are written only when asked for, `rejected` never
        is, an item above this deployment's disclosure ceiling never is, and a
        summary forest is derived only when asked for.

        The obvious simplification — index everything, filter at query time —
        was tried and reverted. It makes `includeUnapproved=True` a single
        boolean that reaches content the team decided must not be followed, and
        it removes the operator's ability to guarantee that a draft is not in
        the file at all. The cost is that `includeUnapproved=True` cannot return
        rows that were never written, which is reported rather than hidden:
        `indexesUnapproved` says whether this build can answer such a query.

        Either a whole index file or none: a build that fails part-way deletes
        what it wrote. That guarantee used to live only in the CLI while
        :meth:`_embed`'s docstring asserted it here, so any other caller of
        `build` — a daemon, a test, a future scheduled rebuild — got a
        half-written file and the promise that it could not happen.

        **What it wrote, and nothing else.** `IndexStore.create` refuses to
        overwrite an existing file and raises; the cleanup then unlinked the very
        file it had just been refused permission to touch — which is the file
        `active-index.json` names, so a build against an already-taken path
        deleted the published index and left the pointer aimed at nothing. Not
        reachable from `theurian index build`, which mints a fresh ULID per
        build, but `build` is a public application-layer API and `create`'s
        contract says an existing file is left alone.
        """
        # Sampled before `create` rather than inferred from the exception: only a
        # path this call brought into existence may be removed by it. The probe
        # raises for every errno but ENOENT/ENOTDIR, and it sits above the `try`:
        # a path the OS will not answer for, a self-loop link included, is never
        # licensed for the `unlink` (#1042).
        preexisting = exists(request.index_path)
        try:
            return self._build(request)
        except Exception:
            # A partial index is worse than none. It looks complete, ranks the
            # fraction it holds, and never surfaces the rest -- which reads as a
            # relevance problem rather than a build failure, and so does not get
            # investigated. Nothing this build wrote is published until it
            # returns, so deleting here loses no index a search could have used.
            if not preexisting:
                request.index_path.unlink(missing_ok=True)
            raise

    def _build(self, request: IndexRequest) -> dict[str, object]:
        index = self._index_factory(request.index_path)
        index.create(index_build_id=request.index_build_id, state_hash=request.state_hash)

        context = RequestContext(project_id=ProjectId(request.project_id))
        indexable: list[IndexableChunk] = []
        # Accumulated across every body under one budget, the way the accept path
        # accumulates across its five channels: `MAX_FINDINGS` bounds the total,
        # not each document, so a corpus cannot choose how long this list is.
        found: list[IndexedSecretFinding] = []
        # Read once, before a single body is touched, which is what makes `off`
        # mean what it says -- the ordering `ProposalService._scan_for_secrets`
        # records for the same control.
        scanning = request.secret_scan is not SecretScanPolicy.OFF
        # Every item that cleared *both* filters and has a current revision: the
        # relation gate's population, by the predicate `mcp.tools._relation_is_visible`
        # applies, through `_gated_endpoint`, to what `get_item_exact_metadata`
        # returns for each endpoint.
        #
        # Narrowed 2026-12-04 (#1034) from "a legitimate far end of an edge
        # published from one that does" (#524): until then the set also took an
        # approved, in-ceiling item with no current revision, because serve
        # published an edge to one and the build judges what serve publishes. That
        # was alignment, not a claim that such an item can be opened -- its own
        # `knowledge.get` refused it. Serve now withholds an endpoint with no
        # current revision, as it withholds a missing one, so the set narrows with
        # it and the alignment holds.
        visible: set[str] = set()
        # The items whose `knowledge.get` would publish a relation list at all, in
        # walk order, so the second pass is deterministic.
        indexed: list[str] = []

        with self._store_factory(request.database) as store:
            for item in store.list_items(context):
                # The same authority the search paths consult. Inlined here as
                # two comparisons until `may_surface` moved to the domain, which
                # is one copy of a security rule too many.
                if not may_surface(item.status, include_unapproved=request.include_unapproved):
                    continue
                # The second axis, and the one a query-time predicate cannot
                # fully cover. `_scope` does emit one for it now (#119 phase 4),
                # and it is defence in depth rather than the control: an FTS5
                # external-content table scores what it returns against
                # collection statistics computed over every row it holds, so a
                # row filtered out on read goes on pricing the rows that are
                # returned. Excluded here, an above-ceiling document contributes
                # nothing to `N`, to `avgdl` or to any term's document frequency,
                # so T-17a is held by construction on this axis rather than by a
                # filter (ADR-0025 part 1).
                #
                # The item's current level, matching the `sensitivity=` written
                # below and for the same reason: `changeSensitivity` moves the
                # classification on the item without writing a new revision
                # (ADR-0005), so reading the revision's would admit a document by
                # the label it was authored under.
                if not may_disclose(item.sensitivity, visible=request.visible_sensitivities):
                    continue
                if item.current_revision_id is None:
                    continue
                # Recorded on the far side of both filters and of the revision
                # check, because that is where the serve-side relation gate,
                # `_gated_endpoint`, draws its line too. Until 2026-12-04 (#1034)
                # it was recorded *before* the revision check, for the same
                # reason: the serve gate did not check for a revision then.
                visible.add(item.item_id.value)
                revision = store.get_revision(context, item.current_revision_id)
                if revision is None:  # pragma: no cover - a composite foreign key holds this (#24)
                    continue
                if not item.owns(revision):
                    # A `current_revision_id` naming a sibling item's revision is
                    # type-valid, satisfies the composite foreign key, and moves
                    # neither `#30` integrity count, so nothing upstream of this
                    # loop refuses it. Read through here it is the one face of
                    # that damage the query side cannot then catch:
                    # `CanonicalVisibility._may_surface` clears a ranked row by
                    # comparing the indexed `revision_id` against the live
                    # pointer, and a build that followed the corrupt pointer
                    # writes chunks the pointer *agrees* with -- so the withheld
                    # revision's body would rank and be excerpted under this
                    # item's approved status.
                    #
                    # Refused rather than skipped, and refused for the whole
                    # build: skipping would drop an approved document out of the
                    # index with nothing said, which reads as a relevance problem
                    # rather than as damage. `IndexBuilder.build` unlinks what
                    # this run wrote and `_run_build` converts this into
                    # `{error, remedy}` at exit 1, so nothing is published and the
                    # previous index still answers.
                    #
                    # Names no id and no cell: the message reaches the operator's
                    # terminal through `theurian index build`, and the id it would
                    # carry is the withheld item's.
                    msg = (
                        "This project's canonical state disagrees with its own records: an "
                        "item points at a revision that belongs to a different item, so this "
                        "build would index that revision's content under the wrong item."
                    )
                    raise InvariantViolationError(msg)

                # The title is prepended to the body before splitting so that a
                # query matching only the title still finds the document. A
                # separately indexed title field would need its own retriever and
                # its own fusion weight for the same effect. `served_content_text`
                # is the single definition of this format, shared with the serve
                # gate so the text the index chunks and the text the gate re-hashes
                # cannot drift apart (GHSA-3f65).
                served = served_content_text(revision.title, revision.body)
                # SEC-11 at the choke point, and *after* both filters (#329,
                # ADR-0027 decision 3's "still owed"). Every body this deployment
                # serves passes through here on every rebuild, so the control
                # covers the approved, in-ceiling population whole rather than a
                # delta -- which is what reaches a secret that entered before the
                # scanner shipped or through a hand-placed migration that never
                # met `accept`.
                #
                # The position in the loop is load-bearing twice over. Below
                # `may_surface` and `may_disclose`, the count this publishes is a
                # function of the rows this build *wrote*: a withheld row moves
                # nothing, so the number cannot carry the existence of content the
                # reader may not see (the shape T-17 took). And it scans `served`
                # -- the exact `title + body` string the chunker receives, not the
                # body alone -- so a credential in a title is caught, which is the
                # subset-keying GHSA-3f65 was.
                #
                # No second "have we room left" test beside the subtraction. One
                # stood here and was measured to be equivalent (#329 round 1):
                # `scan_text` refuses a budget of zero or below at its own entry,
                # so a spent budget already costs a call and no regex pass, and
                # the ceiling arithmetic stays in the one place that owns it. A
                # guard whose deletion no corpus can observe is a row that cannot
                # fail rather than a rule that is held.
                #
                # The body is not the only text this item is served under. A
                # source anchor's fields ride on every `knowledge.search` result
                # and every `knowledge.get`, verbatim and unexcerpted, and
                # `propose accept` refuses a secret in them -- so a build that
                # read only the body left the sharpest published channel to the
                # control that never sees a hand-placed migration (round 1,
                # adversarial). Same budget, same redaction, one channel tag.
                if scanning:
                    at = item.item_id.value
                    indexed.append(at)
                    found.extend(_secrets_in(served, at=at, room=MAX_FINDINGS - len(found)))
                    found.extend(
                        _anchor_secrets(
                            revision.source_anchors, at=at, room=MAX_FINDINGS - len(found)
                        )
                    )
                for chunk in chunk_document(revision.revision_id.value, served):
                    indexable.append(
                        IndexableChunk(
                            chunk=chunk,
                            project_id=request.project_id,
                            item_id=item.item_id.value,
                            revision_id=revision.revision_id.value,
                            # The hash of exactly the text served above, so the
                            # gate can catch a title or body that later drifts
                            # under this same revision id (GHSA-3f65). Not the
                            # revision's body-only `content_sha256`: the served
                            # text prepends the title, and a title can drift while
                            # the body hash holds. `served_content_hash` re-runs
                            # `served_content_text` internally, so this is provably
                            # the hash of the `served` string the chunker just
                            # received -- one format definition, both uses.
                            served_content_sha256=served_content_hash(
                                revision.title, revision.body
                            ).value,
                            status=item.status.value,
                            # The item's, not the revision's, and for the same
                            # reason `status` is: a `changeSensitivity` moves the
                            # classification on the item without writing a new
                            # revision (ADR-0005), so the immutable revision keeps
                            # the label it was authored under. Sensitivity is a
                            # component of the scope tuple a RAPTOR tree *is*
                            # (ADR-0008 decision 1) and decides who may read the
                            # content (SEC-14), so a build reading the revision's
                            # would stamp every chunk and node with a stale label.
                            # `namespace` and `kind` below need no such treatment:
                            # no operation moves them after creation, so the item
                            # always carries its current revision's values for them.
                            sensitivity=item.sensitivity.value,
                            trust_level=revision.metadata.trust_level.value,
                            # The scope tuple's namespace, and the kind that
                            # selects a Domain tree inside it (ADR-0008
                            # decisions 1 and 2). Both come off the revision's
                            # metadata rather than the item's registration:
                            # metadata is what `RevisionMetadata.scope_for`
                            # reads, so a forest partitioned any other way would
                            # disagree with the domain's own answer.
                            namespace=revision.metadata.namespace,
                            kind=revision.metadata.kind.value,
                        )
                    )

            # A second pass, because an edge's visibility depends on *both* of its
            # ends and the far one may not have been walked yet. It runs inside
            # the session -- the handle is released at the `with`'s close -- and
            # over the items in walk order, so which findings the budget buys is a
            # property of the corpus and not of when a row was inserted.
            if scanning:
                found.extend(
                    _relation_secrets(
                        store, context, indexed, visible=visible, room=MAX_FINDINGS - len(found)
                    )
                )

        index.add_chunks(indexable)
        # After the chunks and before either embedding pass: the forest stands
        # on `chunks` rows through `node_derivation`'s foreign key, and both
        # embedding passes want the rows they vectorise already written.
        nodes = self._derive_forest(request, index, indexable)
        embedded = self._embed(index, indexable)
        self._embed_nodes(index, nodes)

        return {
            "indexBuildId": request.index_build_id,
            "stateHash": request.state_hash,
            "indexPath": str(request.index_path),
            "chunks": len(indexable),
            "embeddings": embedded,
            "embeddingModel": self._embedder.model_id if self._embedder else "",
            "indexesUnapproved": request.include_unapproved,
            # Both, because the count alone cannot tell a forest-free build apart
            # from one whose corpus fell below every threshold -- the same
            # confusion `indexesUnapproved` exists to prevent for drafts.
            "raptor": request.raptor,
            "nodes": len(nodes),
            # Part of the shape rather than a pair that appears on trouble, the
            # discipline `propose accept --json` already holds: an empty list says
            # the scan ran and found nothing, and it says something different
            # under `off`, where nothing was read at all -- which is exactly what
            # the policy beside it distinguishes. A caller that only ever sees a
            # key when something is wrong learns not to read it.
            "secretScanPolicy": request.secret_scan.value,
            # Rendered lines, not mappings, for the reason `propose_commands`
            # measured: `_render` stringifies a mapping in a list with `repr`, and
            # this is output whose whole purpose is that a person reads it. The
            # line is `<item>:<line>:<column>: <family> (<prefix>)`, the shape
            # every compiler and linter emits.
            "secretFindings": [finding.describe() for finding in found],
        }

    def _derive_forest(
        self, request: IndexRequest, index: IndexStore, indexable: Sequence[IndexableChunk]
    ) -> tuple[IndexableNode, ...]:
        """Derive and store the RAPTOR forest, or nothing when it was not asked for.

        Derived from ``indexable`` rather than read back out of the index,
        which keeps the derivation a pure function of what this build wrote
        (ADR-0008 decision 9) and costs no second pass over the corpus.

        A ``raptor`` request with no builder wired is refused rather than
        answered with an empty forest: the report would say ``raptor: true,
        nodes: 0``, which is what a corpus below every threshold says, and the
        difference is a composition error nobody would look for. Unreachable
        from `theurian index build`, which always composes one, so this refuses
        a caller bug -- `ValueError` for the reason `index_store` gives at
        `_require_a_positive_limit`: no `theurian` command produces it, so there
        is no remedy to carry.
        """
        if not request.raptor:
            return ()
        if self._forest_builder is None:
            msg = (
                "IndexRequest.raptor is set and no ForestBuilder was injected, so no "
                "forest can be derived. Construct IndexBuilder with "
                "forest_builder=ForestBuilder(summarizer=...)."
            )
            raise ValueError(msg)

        nodes = self._forest_builder.derive(indexable)
        index.add_nodes(
            nodes,
            # The embedder's identity, not the vectors: it is known before a
            # single one is computed, so the row records it once instead of
            # being rewritten after the fact. Empty when no provider is
            # configured, which is the truthful record of a node with no vector.
            embedding_model=self._embedder.model_id if self._embedder else "",
            embedding_model_revision=self._embedder.model_revision if self._embedder else "",
            embedding_dimension=self._embedder.dimension if self._embedder else 0,
        )
        return nodes

    def _embed(self, index: IndexStore, indexable: Sequence[IndexableChunk]) -> int:
        """Embed every chunk, or none.

        Batched, because a real provider caps request size and a local one gains
        nothing from an unbounded batch.

        A partial embedding is worse than none: the dense retriever would rank
        the embedded half and silently never surface the rest, which looks like
        a relevance problem rather than a build problem. :meth:`build` discards
        the whole index file if any batch raises, so a partial one never exists
        to be published.
        """
        if self._embedder is None or not indexable:
            return 0

        embedded = 0
        for start in range(0, len(indexable), EMBED_BATCH):
            batch = indexable[start : start + EMBED_BATCH]
            vectors = asyncio.run(self._embedder.embed(tuple(c.chunk.text for c in batch)))
            index.add_embeddings(
                [(c.chunk.chunk_id, v) for c, v in zip(batch, vectors, strict=True)]
            )
            embedded += len(vectors)

        index.record_embedding_model(
            model_id=self._embedder.model_id, dimension=self._embedder.dimension
        )
        return embedded

    def _embed_nodes(self, index: IndexStore, nodes: Sequence[IndexableNode]) -> None:
        """Embed every summary node, or none.

        :meth:`_embed` over the node tables, and it is not optional the moment a
        forest exists: `search_dense` ranks what has a vector, so a forest
        without one is a forest dense retrieval can never reach -- the capability
        would exist, be reported, and answer nothing.

        `--no-embeddings` reaches this the same way it reaches the chunks, by
        there being no embedder at all. A flag that skipped only half would mean
        half of what it says.

        No :meth:`IndexStore.record_embedding_model` call: `index_metadata` names
        the model that embedded this build and :meth:`_embed` has already
        recorded it for the same provider, while which model vectorised a *node*
        is on the node's own row (ADR-0008 decision 5), written by
        :meth:`IndexStore.add_nodes`.

        Returns nothing, deliberately. `embeddings` in the report counts chunk
        vectors and sits beside `chunks`; folding node vectors into it would make
        a build of 6 chunks report 10 embeddings. A separate count would say only
        what `nodes` and `embeddingModel` already do -- every node or none -- and
        a second count is a second thing that has to stay true.
        """
        if self._embedder is None or not nodes:
            return

        for start in range(0, len(nodes), EMBED_BATCH):
            batch = nodes[start : start + EMBED_BATCH]
            vectors = asyncio.run(self._embedder.embed(tuple(node.text for node in batch)))
            index.add_node_embeddings(
                [(node.node_id, v) for node, v in zip(batch, vectors, strict=True)]
            )


def _secrets_in(served: str, *, at: str, room: int) -> tuple[IndexedSecretFinding, ...]:
    """Secret-shaped strings in one served document, at most ``room`` of them.

    ``room`` is how many findings the build may still take, so the detector's
    ceiling bounds the *total* across every body rather than each body on its own
    -- the shape ``proposal_service._findings_in`` gives the same ceiling across
    its channels. Truncation is silent for the reason
    :func:`~theurian.security.content_secrets.scan_text` records: a report is
    actionable on the first finding, and "and N more" would publish a count of the
    corpus's choosing.

    ``room`` at zero or below is a spent budget and returns nothing, which is
    :func:`~theurian.security.content_secrets.scan_text`'s own rule rather than a
    second one here -- so this may be called for every body in the corpus and the
    caller needs no "have we room left" test of its own.

    A module-level function rather than a method, and it returns rather than
    appends: a helper handed the accumulator would be mutating its caller's list,
    and the ceiling arithmetic would then live in two places that have to agree.
    """
    return tuple(
        IndexedSecretFinding(item_id=at, finding=finding)
        for finding in scan_text(served, max_findings=room)
    )


def _anchor_secrets(
    anchors: Sequence[SourceAnchor], *, at: str, room: int
) -> tuple[IndexedSecretFinding, ...]:
    """Secret-shaped strings in one revision's source anchors, at most ``room``.

    Every field here is served verbatim on a ``knowledge.search`` result and a
    ``knowledge.get`` response -- unexcerpted, to an agent that never opens the
    body -- and ``propose accept`` refuses a secret in each of them. The field set
    is :data:`~theurian.domain.knowledge.AUTHORED_ANCHOR_FIELDS`, imported rather
    than restated, because a security rule enumerated twice is one that acquires a
    field on one side and not the other.

    The budget is the build's, spent in list order and then in the field order
    that constant fixes, so a corpus cannot choose which findings it buys by
    reordering anything but its own anchors.
    """
    findings: list[IndexedSecretFinding] = []
    for index, anchor in enumerate(anchors):
        for name, value in authored_anchor_strings(anchor):
            findings.extend(
                IndexedSecretFinding(
                    item_id=at, finding=finding, channel=f"sourceAnchors[{index}].{name}"
                )
                for finding in scan_text(value, max_findings=room - len(findings))
            )
    return tuple(findings)


def both_ends_visible(relation: KnowledgeRelation, visible: Container[str]) -> bool:
    """Whether this deployment would publish ``relation`` at all.

    Public since ADR-0037's export asks the same question of its own walk
    (``application/okf_export.py``), so the two derived-artifact builders share
    one spelling of the gate rather than each keeping a copy -- the reason
    :func:`_anchor_secrets` imports ``AUTHORED_ANCHOR_FIELDS`` instead of
    restating the field set.

    The rule ``mcp.tools._relation_is_visible`` enforces on the serve side, asked
    of the set the build's own walk produced rather than of a second read: an
    endpoint that cleared ``may_surface`` and ``may_disclose`` and has a current
    revision is in ``visible``, and one the corpus does not hold is not. Until
    2026-12-04 (#1034) an endpoint with no current revision was in ``visible`` too,
    because the serve gate then published an edge to one; that gate now withholds
    such an endpoint, as it withholds a missing one. **Both** ends, because
    ``list_relations`` answers in the stored orientation for every
    non-invertible type -- so an incoming edge from a withheld item arrives with
    the *fetched* item as its target, and a gate on the target alone would look
    up the item the caller already holds and publish the row.
    """
    return relation.source_item_id.value in visible and relation.target_item_id.value in visible


def _relation_secrets(
    store: IndexBuildSession,
    context: RequestContext,
    indexed: Sequence[str],
    *,
    visible: Container[str],
    room: int,
) -> tuple[IndexedSecretFinding, ...]:
    """Secret-shaped strings in the relation notes this deployment would publish.

    A ``note`` is free text an author writes on an edge and ``knowledge.get``
    serves it verbatim. It was read by neither SEC-11 control on a hand-placed
    migration until #329 round 1, and the rejection case ``_relation_is_visible``
    records -- ``REJECTED BECAUSE sessions.token held raw bearer tokens until
    2026-07`` -- is what a note carrying a credential looks like.

    **Gated exactly as the serve path gates it: both ends, or nothing.**
    ``knowledge.get`` publishes an edge only when both endpoints are items the
    caller may see, so an edge to a withheld item must not reach this count either
    -- a number that moved with a row the build refused to index is the shape T-17
    took. ``visible`` is the set of ids that cleared both filters in the walk
    above and have a current revision, which is the same answer
    ``_relation_is_visible`` reaches through ``get_item_exact_metadata`` for each
    endpoint and costs no second read; an endpoint absent from the corpus is absent
    from the set, so a dangling edge is withheld rather than scanned, and so is an
    edge to an item with no current revision. Until 2026-12-04 (#1034) the set
    held every id that cleared both filters, revision or not, because the serve
    gate then published an edge to a revisionless item. It now withholds that edge,
    and a build that kept numbering it named a later edge's finding one position
    too high per such edge -- the misdirection the next paragraph records.

    **The index is a position in the published list, so the gate runs before the
    ``enumerate`` and not inside it.** ``knowledge.get`` emits the gate-cleared
    subsequence; a build that numbered the *store's* sequence and skipped as it
    went reported an index one too high for every withheld edge sorting earlier --
    which is not an overrun but a *misdirection*, because there is usually a
    published row at that index. Measured 2026-09-03 (round 2, adversarial): with
    one gated edge sorting first, the finding named ``relations[1]`` while the
    credential sat at published ``relations[0]`` and ``relations[1]`` was a benign
    note. A reader following the location read the wrong edge and concluded the
    report was wrong. A note-less edge is published too, so it takes a position
    here even though it is never scanned.

    **Each authored edge is scanned once.** ``list_relations`` answers from both
    ends and mirrors the four invertible types, so an edge between two indexed
    items arrives twice under two orientations. Keyed on the unordered pair and
    the note, the second sighting is the same author's string in the same place;
    reporting it again would spend the build's budget on one value twice and read
    as two credentials. First sighting wins, and the walk order is the corpus's.

    That key is coarser than "the same edge", and the difference is recorded
    rather than closed: two *different* edges between one pair of items carrying
    the identical note -- ``a --depends_on--> b`` and ``a --related_to--> b``, say
    -- are one finding, naming whichever the walk reached first. Both carry the
    same credential in the same words, so nothing is unreported; what a reader
    does not learn is that a second edge also has to go. Widening the key to the
    relation type would report the value twice, which the paragraph above rejects
    for the mirrored case; the remedy's "remove the relation" applies to each.
    """
    findings: list[IndexedSecretFinding] = []
    seen: set[tuple[str, str, str]] = set()
    for item_id in indexed:
        published = [
            relation
            for relation in store.list_relations(context, ItemId(item_id))
            if both_ends_visible(relation, visible)
        ]
        for index, relation in enumerate(published):
            if relation.note is None:
                continue
            source, target = relation.source_item_id.value, relation.target_item_id.value
            key = (min(source, target), max(source, target), relation.note)
            if key in seen:
                continue
            seen.add(key)
            findings.extend(
                IndexedSecretFinding(
                    item_id=item_id, finding=finding, channel=f"relations[{index}].note"
                )
                for finding in scan_text(relation.note, max_findings=room - len(findings))
            )
    return tuple(findings)


__all__ = [
    "EMBED_BATCH",
    "IndexBuilder",
    "IndexRequest",
    "IndexedSecretFinding",
    "both_ends_visible",
]
