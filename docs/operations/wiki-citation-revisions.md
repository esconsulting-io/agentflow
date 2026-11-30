# Personal Wiki revision citations

`load_wiki(action="read")` now returns a server-owned citation handle when it runs in a persisted conversation.
The shared citation allocator binds that handle to the exact page path, microsecond `updated_at`, and SHA256 of the
complete content returned by the authorized read. Standalone reads without a conversation keep their existing text.
The handle expands to a `wiki` citation; the SPA opens it through `GET /api/v1/wiki/citation?source=...`.

The viewer uses the same signed principal and selected personal partition dependency as ordinary Wiki reads.
A conversation citation is an identity receipt, not an access grant. Another user or another selected partition
cannot resolve the original user's private content. Tenant routing remains database-per-tenant. The URI carries
no owner identity, credentials, or content. Its timestamp/hash/path are locators, not authorization.

The endpoint returns only the exact matching current revision or an immutable prior content row from the existing
Wiki history. Edit and delete record prior content in the mutation transaction. The resolver checks the full-content
SHA256 before returning it, and never substitutes the latest page. Unknown, altered, pruned, or expired sources all
return 404 `wiki_citation_unavailable`; malformed sources return 422 `invalid_wiki_request`. The SPA displays an
unavailable revision with no content instead of opening a replacement page.

History retains at most five edited/replaced versions per path and expires recorded versions after 30 days. The
citation resolver, normal history/trash listings, version reads, and the locked restore query enforce that
deadline in SQL even when physical reaping is delayed. A move can make a prior path
receipt unavailable: existing Wiki move semantics rename edited history paths and do not create a prior-path
snapshot. Citations do not extend retention, create snapshots on read, or recover pruned history. Memory facts still
have no immutable historical content contract; no memory-history viewer is implied. KB document receipts now carry their extraction digest and exact line range through citation expansion.
The separate `/documents/citation-text` viewer path applies the normal KB policy, verifies the currently published
extraction and digest, and returns only the cited passage (at most one reader page). A changed or removed source
returns unavailable rather than showing a replacement original. It does not recover superseded KB source objects.
Previously persisted six-field document tags retain their legacy current-locator viewer contract and cannot gain
missing revision evidence retroactively.

The resolver issues one read-only SQL statement, using a union of scoped current and retained-history predicates
with `LIMIT 1`. The reader adds one existing allocator transaction (lock plus insert/read), independently of content
size. GET does no writes, embeddings, external I/O, or per-version queries. The canonical URI percent-encodes its
path; a supported 500-character Unicode path fits the finite 8192-character endpoint/citation parsing bound.

Apply additive migration `0414_wiki_citation_handles` (after `0413_foreground_approval_checkpoint`) before deploying
the new handle producer. It extends the allocator constraint and preserves all existing rows. Like 0403, it releases
the short constraint replacement lock before validation and restores the caller's lock timeout. Roll back producer
code without deleting existing citation evidence; the migration intentionally refuses a destructive downgrade.
Old clients cannot display the new `wiki` type, so qualify the SPA adoption with this Core change. No hosted
installation adoption, deployment, retention extension, or saved-content migration is claimed.

Local qualification crosses real Tool.run, the shared PostgreSQL handle allocator, mounted Wiki HTTP route,
edit/delete mutations, isolation, digest mismatch, delayed-reaper expiry, and one-query read accounting. A populated
constraint upgrade proves old rows survive and new wiki identities are admitted. The SPA check uses its real API
consumer at the HTTP client boundary; the Chrome check mounts the actual citation component with synthetic
transport/modal boundaries. That browser fixture is not a full authenticated product or hosted rollout proof.


The document citation resolver shares the reader's published source-text loader; it does not initialize a KB, publish an extraction, or write durable state on GET. Legacy originals may still require the existing bounded parser, but no remote provider
or embedding operation is started by the endpoint. Source metadata with a different extraction digest is rejected
before object download. The successful path uses the existing bounded KB scope/metadata authorization, one
published-document reference query and one object HEAD/GET; there are no per-line queries or object requests.
A finite line range that would exceed the normal reader page is rejected with 422. Storage failure is retryable503;
invalid source metadata/integrity or extraction failure is409; missing/current-digest mismatch is404. Permission is
rechecked on every click, including after re-ingestion. The URI and digest never grant access by themselves.

The focused PostgreSQL proof re-ingests changed source bytes through the real production pipeline: the old receipt
becomes unavailable and a freshly computed receipt returns the replacement paragraph. It also covers exact line
ranges, unknown scope, malformed range and physical removal. The SPA retains the old-locator branch while new
receipts only use the exact-text endpoint; a failed revision lookup never opens the native current original.


Attachment page handles likewise retain their existing file UUID plus the full extracted-text digest and line
range when expanded. `/documents/attachment-citation-text` reuses the ordinary attachment grant and the same
canonical text reader as `read_attachment`. The cached text is never a grant: metadata and current access are
checked first. The common response helper verifies the digest and returns at most one reader page. The SPA opens
new receipts as that exact passage; historical file tags without a digest retain the normal attachment drawer.
Supported same-tenant admin access is unchanged. A different non-admin user receives the existing concealed404
from conversation/attachment policy. No historical attachment object inventory is manufactured.
