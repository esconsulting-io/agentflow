# Per-KB keyword dictionaries

`PATCH /api/v1/knowledge-bases/{id}` accepts `text_search_config`, a canonical
PostgreSQL 16 built-in dictionary name, such as `french`, `german`, or `simple`.
The caller needs the same write permission as other KB settings. Omission or
null leaves the selection unchanged. `english` restores the original behavior.
There is no language detection or change to existing defaults.

For example, French stemming lets a query for `chevaux` find `cheval`; the
`simple` dictionary retains words that English would discard as stopwords.
The selection governs keyword matching only. Semantic embeddings, hybrid fusion,
access filters, chunk sizes, reranking, and saved source text retain their
existing contracts. Choose a dictionary for the corpus rather than expecting
one language to improve every corpus. The available local product evaluation
sets do not contain a representative labelled multilingual source corpus, so
this feature does not justify changing default chunking or ranking parameters.

## Upgrade and operation

Apply `0420_kb_text_search_configuration` after `0419_eval_request_receipts`.
Existing English KB JSON needs no backfill: an absent key means English, and
new writes also omit the default. The added constant-default `regconfig` column
does not rewrite existing document rows. The existing generated English vector
and its GIN index remain intact. The migration concurrently builds a partial
expression GIN index for non-English rows; the build scans the table but does
not duplicate English entries. Allow time and I/O for that index build.

Selecting another dictionary performs one tenant-local bulk update of that
KB's document dictionary column and maintains the SQL index transactionally.
It neither downloads sources nor parses files nor reembeds chunks. Large KBs
can therefore make a language-change transaction expensive. Ordinary settings
updates do not invoke this document update: the trigger compares the effective
old/new dictionary first. New document inserts obtain the parent KB lock before
choosing a dictionary, matching existing source-publication lock ordering;
concurrent uploads and settings changes cannot leave mixed dictionary rows.
Deletion retains existing KB/document cascade behavior.

Search groups the selected KBs by dictionary inside the existing batched SQL
query. Each dictionary contributes to one final keyword ranked list per query,
so the number of languages does not increase keyword weight in hybrid fusion.
The new GIN index is used for the opt-in branch; English uses its existing
index. No per-document application reads or remote work are added.

## Mixed readers and rollback

Old readers continue to parse and search ordinary English KBs because their
JSON representation is unchanged. Older strict readers reject the new key in
an opted-in KB; deploy updated readers before opting in. Do not enable a
non-English dictionary during a rolling deployment containing old readers.
An already held KB object is not a historical search snapshot; supported
runtime lookup reloads it when the persisted `updated_at` changes.

Before downgrading, use the authorized PATCH route to restore `english` for
every opted-in KB. This removes the JSON key and resets its document dictionary
while retaining source content and embeddings. The downgrade refuses to run
while any override key remains. Once reset, it drops the new index, triggers,
functions, and column, preserving the original English vector/index. No hosted
tenants were migrated or opted in during local qualification.

## Remaining KB-13 recommendations

Configured per-KB rerankers already run unless the caller explicitly disables
reranking; there is no installation-level default reranker to enable implicitly.
Text-search dictionaries are now selectable per KB, with English remaining the
absent-field default. The current keyword grammar keeps PostgreSQL web-search
terms, phrases, exclusions and explicit `OR`; changing ordinary multiword AND
queries to implicit OR would change that public contract.

The local ingestion comparison uses the same labelled synthetic source at 40
and 120 tokens, with three questions requiring two labelled evidence facts each. It protects
secondary-evidence recall and graded ordering through real ingestion and public
retrieval, but does not compare 512–800 against 1,000–1,500-token production
profiles, maintained BM25 indexes or a representative paid reranker. It therefore
does not establish a replacement global default. The available product fixtures
also do not supply retained document corpora and relevance judgments for such a
comparison. These tuning recommendations remain evidence-gated, without changing
saved settings, keyword/semantic behavior or adding infrastructure extensions.
