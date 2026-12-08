# Retrieval defaults and ranking evidence

## Runtime latency and lifecycle regressions

`tests/component/knowledge/test_multi_kb_reranking.py` exercises the shared search path with controlled ranking
and provider boundaries. Independent reranker models must overlap within the configured concurrency bound;
KBs sharing a model use one call, each group retains its fused positions, and unreranked evidence retains its
position. A provider failure settles started calls before surfacing; caller cancellation cancels and drains
them. These synchronization checks prove concurrency and ownership, not a measured provider latency improvement.

`tests/unit/framework/test_kb_lookup_registry_reuse.py` checks cold and stale runtime publication. Failed or
cancelled initialization closes the unpublished instance while preserving any registered predecessor. After
successful replacement, cancellation must finish closing the predecessor. Initialization reads the chunk count
once while still distinguishing empty, current and stale indexes, without loading or rebuilding sources.

`tests/component/context/test_turn_context_rendering.py` renders search results into the model's actual turn
context. Conflicting `chunk_number` metadata must not override the stored `chunk_index` in evidence citations.

`tests/unit/knowledge/test_search_models.py` rejects non-finite, out-of-range and coerced similarity thresholds
at the shared search-parameter boundary. Invalid explicit values must not bypass the semantic relevance gate
or suppress every semantic candidate.

## Field-vector defaults

When constructing KB settings without `default_field_alphas`, indexed `description`
receives weight `0.05`; indexed `context` receives `0.2` when a contextual model is
configured. This centralized policy replaces the creation-only description default.
The context weight exceeds the default `PGVECTOR_FIELD_PROBE_MIN_WEIGHT=0.15`, so
context contributes its own semantic candidates before weighted ranking. An
installation overriding that probe threshold must review the two settings together.

An explicit weight map is authoritative, including `{}` and zero weights. Parsing
persisted settings requires the stored map and preserves it exactly. Existing
user-owned KBs therefore retain their current ranking until their owner explicitly
updates settings through the supported API. Weights affect search and do not require
re-embedding. Keyword-only indexing and contextual embedding generation are unchanged.

Code-managed KBs have a different lifecycle: `system_kbs.py` reconstructs settings
from the registered source specification during managed sync. A specification that
omits the weight map adopts these defaults at its next authorized sync, including
for an existing KB. Declare an explicit map in that specification to retain its
prior weights. This change does not run sync, update saved tenant state, or rebuild
embeddings by itself. Rollback is an explicit source/API weight change followed by
the normal authorized lifecycle for that KB.

## Reproducible comparisons

`tests/integration/knowledge_integration/test_multi_kb_relevance.py` exercises real
PostgreSQL/pgvector and multi-KB retrieval with deterministic cheap embeddings. It
reports hit@1, MRR, recall@5/10 and nDCG@5/10 for labelled HR, engineering and sales
answers in semantic, hybrid and keyword modes, plus a mixed-model comparison.
Each query has one labelled relevant result; missing results remain in the metric
denominator.

Its contextual comparison indexes fourteen deliberately ambiguous policy bodies
with distinct hand-authored context vectors. It compares body-only, below-probe
context weight, active context weight and omitted/default settings with normal and
compact candidate budgets. Numeric body-answer queries guard against a contextual
improvement that loses direct body answers. In this controlled corpus, omitted
settings previously gave context recall@5 `0.3571`, recall@10 `0.7143`, and nDCG@10
`0.3245`. The new default yields `1.0` on those metrics in semantic and hybrid modes
under both budgets, while preserving all direct body answers. A context weight
below the probe threshold loses candidates under the compact budget.

`tests/integration/tools/test_recall_memory.py` also compares twelve labelled
personal facts through the real `recall_memory` tool, PostgreSQL/pgvector and Redis
budget path, using the harness's local embedding transport. Default and zero
relevance floors both retain all labelled answers at rank one. Memory defaults
remain unchanged.

Run against disposable test PostgreSQL and Redis with the repository's normal
test environment:

```bash
.venv/bin/python -m pytest -s --no-cov \
  tests/integration/knowledge_integration/test_multi_kb_relevance.py
.venv/bin/python -m pytest -s --no-cov \
  tests/integration/tools/test_recall_memory.py \
  -k labelled_personal_facts
```

Capture the `[retrieval_eval]` JSON records as the comparison receipt. These are
synthetic regression comparisons, not a customer relevance benchmark or evidence
that `0.2` is optimal for every embedder. They do not qualify generated-context
quality, chunk sizing, HyDE, or reranking. Real deployment tuning still needs an
authorized labelled corpus and representative embedding models.

## Ingestion and multi-evidence comparison

`tests/integration/tools/test_retrieval.py::test_labelled_multi_evidence_retrieval_through_ingestion_and_tool_view`
adds a distinct offline check. It ingests identical authored Markdown through the production file reader, chunker,
embedding HTTP client, source-object upload and PostgreSQL publication path at chunk sizes 40 and 120. Only the
embedding HTTP and botocore S3 transports are fixtures. Budget admission, runtime access, stored citation handles,
`retrieval` `Tool.run` and its model-view context window run normally against disposable PostgreSQL and Redis.

Three questions each require two distinct pieces of evidence with explicit positive relevance grades. Labels bind
authored facts to actual persisted chunk IDs, rather than assuming chunk boundaries or using embedding scores as
ground truth. The metric helper macro-averages recall against all labelled chunks and computes graded nDCG with
gain `2^grade - 1`; a query with no results still contributes zero to the denominator. Fact coverage is reported
separately so duplicated chunk evidence cannot masquerade as a complete answer.

The same corpus produces 25 and 15 chunks respectively. Semantic search and hybrid profiles `(alpha=0.5, rrf_k=60)`
and `(alpha=0.2, rrf_k=10)` recover all labelled chunks and facts by rank 5. Graded nDCG@5 is approximately 0.661
and 0.736 for the two chunk sizes. These profiles have equal scores within each chunk size: this corpus does not
establish a preferred fusion setting. The regression floor is recall@5/10 of 1 and nDCG@5 at least 0.6; it detects
lost secondary evidence and substantial ordering regressions, rather than asserting perfect ranking.

The public tool comparison on the smaller chunks records matched-chunk recall separately from facts visible after
neighbor expansion. Limit 1 has matched recall@5 of 1/6 and exposes half the required facts for every question.
Limit 5 has matched recall@5 of 1 and exposes every labelled fact. This measures the actual snippet window without
crediting a neighboring chunk as a directly ranked match. The helper also verifies the returned citations against
their durable conversation handles.

Run just that named case with the normal disposable test environment and `-s --no-cov`. Its `[retrieval_eval]` JSON
includes corpus SHA-256, questions/grades, persisted judgments/rankings, explicit profile parameters, chunk counts
and visible fact coverage. The existing CI integration selector includes this test; no separate live eval runner
or hosted dataset is involved. These deterministic topic vectors are deliberately inexpensive and do not qualify
real embedding semantics, generated contexts, HyDE generation, reranker quality, or customer answer quality. Those
comparisons still need an authorized labelled corpus and representative models; no runtime defaults changed here.

## Archival memory ranking and query reuse

Archival recall and curator candidate selection materialize the authorized
owner/scope/partition, live rows and matching embedding model before ranking.
Distance is projected once, then sorted with the stable ID tie break. This keeps
ranking exact within the selected scope. An `ORDER BY distance, id` clause alone
does not enforce that guarantee: PostgreSQL 17 can consider an incremental sort
over a distance-ordered index prefix. See the
[PostgreSQL planner implementation](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/optimizer/path/indxpath.c#L867).
The existing HNSW schema is unchanged; these two exact reads need no HNSW scan
settings. Work scales with the filtered owner's rows, rather than a tenant-wide
ANN candidate budget. Large owner histories still require representative latency
measurement before changing that exact-ranking contract.

The real PostgreSQL regression compares one and 1,000 owned rows against 800
closer rows belonging to another owner, under ordinary and index-favoring planner
settings. It checks both recall and curator candidates, the chosen plan, and
execution time. An isolated PostgreSQL 17 comparison additionally verifies the
incremental-sort alternative and the exact scoped boundary. These are controlled
fixtures, not fleet latency measurements.

Query embedding reuse is keyed by tenant, effective model, opaque provider billing
scope, credential version and query. Model/credential resolution runs before the
lookup using the existing credential service's invalidation/TTL contract. A miss
passes the same captured credential object into normal provider admission,
transport and accounting; a hit sends no provider request and records no duplicate
provider spend. Unbound or unidentified credential contexts do not cache. Keys
contain no credential parameters or raw API keys. The bounded shared memory
embedder can therefore remain model-scoped without sharing query vectors across
tenants or credential versions.
# Document-page citation receipts

Conversation-bound `read_attachment` and `read_kb_document` now return a
`Citation handle` for the exact page. They remain text-returning tools with the
existing model arguments. Their hidden runtime supplies the conversation/call
identity; standalone helper calls keep their previous headers without allocating
handles. Empty pages do not allocate a citation.

The shared conversation allocator binds each page to its canonical source
locator, full extracted-text SHA256 and line range. Different ranges or changed
extracted text do not reuse a handle. Hashing uses bounded UTF-8 chunks, rather
than another complete extraction copy. Existing attachment/KB access checks
precede allocation; a citation identity grants no new source access.

Private provenance seals the complete rendered page. Only that intact page in
the actual fitted model request admits its handle. A truncated/refitted page
admits no reader citation: request fewer lines before citing. Copying an owned
page replaces only its server-owned handle header; citation-looking code examples
inside source text remain data. The existing `file` and six-field `kb_document`
wire tags are preserved. Page digest/range identity is retained server-side; the
current KB viewer still resolves the current document, so this does not claim
historical immutable viewer reconstruction after reindexing. Attachment edits
create a new attachment ID and leave the source unchanged.

Migration `0403_page_citation_handles` atomically widens the type constraint,
releases its short replacement lock before validating populated rows, and restores
the connection's lock timeout. It preserves existing KB/web handles. Older Core
readers cannot interpret the new stored types; complete reader/worker adoption
before relying on them. No hosted adoption or deployed UI qualification is implied.

Wiki already has owner/partition-scoped historical version reads, but history
expires after 30 days and retains only five edit versions per page. Its current
read has no immutable citation receipt or supported Wiki citation UI contract.
Memory facts are mutable/deduplicated without immutable fact revisions, and an
optional source conversation does not identify the exact fact version. These
remain separate citation work; neither is relabelled as a KB/file citation.


## Retained search grammars (KB-13 / KB-14)

Search stores deliberately expose different contracts; sharing rank fusion does not make their query languages
interchangeable. KB keyword search uses its configured PostgreSQL text-search dictionary (English by default) with
`websearch_to_tsquery`, retaining ordinary AND terms,
quoted phrases, explicit OR and exclusions. Semantic search remains a separate branch and hybrid search retains
both. Memory/conversation lexical recall uses English natural-language OR terms, with stopword-only queries
matching nothing. Memory and KB already share `reciprocal_rank_fusion`; memory maps its scoped rows into that
shared implementation and back without inventing document authority.

Wiki search is a case-insensitive literal substring across the authorized path/content partition. Attachment name
search is a case-insensitive literal substring with escaped percent, underscore and backslash. Applying FTS to
either path would change phrase/stopword/filename behavior. Applying KB AND syntax to memory would lose current
keyword-only matches. A single grammar therefore needs a reviewed product contract, not an implicit parser swap.
The existing public tool/HTTP cases now protect Wiki's literal `Renewal is` phrase and attachment name metacharacters;
existing PG cases protect KB AND semantics and memory OR recall when semantic vectors belong to another model.

A configured KB reranker already runs unless the caller explicitly disables it. There is no independently configured
tenant-default reranker to activate implicitly. New default chunk sizes, paid reranking, BM25,
Wiki FTS/trigram indexes or changing memory's OR behavior still require representative corpus/latency/cost evidence
and any necessary index migration. The existing deterministic KB-12 comparisons do not justify those changes for
saved customer settings.

Per-KB `text_search_config` is now supported through the configuration endpoint. Migration `0420` stores the
dictionary with chunk text, and indexed queries group the authorized KBs by dictionary. Real PostgreSQL cases
cover French and simple dictionaries, mixed hybrid retrieval, concurrent uploads and populated upgrade preservation. No defaults or search-language semantics changed in this follow-up.

## Review acceptance and product-data boundary

KB-12's requested cheap-embedder CI acceptance is implemented: labelled chunk
judgments, recall@5/10, graded nDCG, configuration comparisons and `recall_memory`
run through real PostgreSQL/tool paths. `scripts/run_ci_tests.sh` selects these
integration/database cases in its serial shard under `not real_api and not live
and not performance`; they do not depend on a paid embedding service. Local
qualification used that same marker expression and sharding plugin on the actual
ingestion/multi-evidence and memory cases. This closes the missing-harness finding;
it does not qualify production defaults or customer answer quality.

The inspected private host-extension eval assets contain 147 core questions (153 turns),
15 misdirection questions (16 turns), and two archival-memory questions. Their
reference calls do not require `retrieval` or `read_kb_document`. The core fixture
has three KB identities, four saved memories and a canned empty retrieval result;
its environment does not list retrieval as a live tool. These product scenarios
can qualify agent tool selection and grounded memory behavior. They provide no
full KB documents, chunk relevance judgments or real embedding/reranking outcomes
from which to select chunk sizes, BM25, language configuration or a paid default
reranker. The local Core smoke sets likewise target generic agent behavior.

KB-13 therefore retains configured per-KB reranking and the current hybrid
keyword/semantic contracts. A source corpus, labelled retrieval queries and
representative embeddings/index/cost measurements are still needed for those
specific default changes. No hosted dataset or installation inventory was read,
no paid evaluation was run, and no saved settings changed.
