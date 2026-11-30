# Attachment text reading regressions

`read_attachment` and `search_attachment_text` share the immutable text reader. Each tool call still checks current
attachment access before reading; the cache contains text only, never grants, metadata or processing status.

The reader retains least-recently-used text up to a 256 MiB accounting budget (Python string/key sizes plus entry
overhead), scoped by tenant, storage bucket, original object key, original checksum and source/extracted mode.
Entries larger than the budget are read without retention. Legacy rows without a checksum bypass the cache until
extraction records one. Failed and cancelled reads publish no cache entry. A cold load still reads the entire
original or extraction object; resident sequential pages need no more S3 payload. Concurrent cold callers may each
load the object, and separate replicas have separate bounded caches. No storage or database migration is required.

The authoritative regressions are in `tests/integration/api/test_attachment_extracted_text.py` and
`tests/integration/tools/test_attachment_tools.py`:

- A literal invoice ID crossing the reader's 1,024-character wrapping boundary is found; a regex uses original
  logical line anchors, and its match is mapped back to valid reader line coordinates.
- Search never manufactures a regex end-of-line at its character budget. A logical line that cannot fit is
  explicitly reported as unsearched rather than scanned partially with different semantics.
- The first read of a legacy PDF whose extraction fails returns `ATTACHMENT_UNAVAILABLE`, just like subsequent
  reads; it does not present an empty document as a successful extraction.
- Cold and warm pages of a larger PDF transfer one extraction payload while resident. Byte counts, not only S3
  operation counts, protect against repeated whole-object reads.
- Eviction and oversized entries remain bounded; different checksums and tenants do not reuse a text entry.
  Uploaded HTML extraction stays distinct from authored HTML source, and current processing/extraction state is
  checked before serving cached text. Raw text remains readable when only its parser preview is unavailable, as before. A cancelled storage read cannot seed an incomplete entry.
- Warming an owner's text cache does not let another user read that attachment.

The regex timeout regression uses a worker/main-loop rendezvous, then checks the real matcher's exact
`PATTERN_TIMEOUT` outcome. It does not treat unrelated metadata/storage time as part of the regex execution budget
or infer event-loop responsiveness from scheduler-dependent sleep intervals.


### Plain KB source decoding

The KB source factory's plain text/Markdown/CSV fallback and legacy original-byte decoder also use the bounded
document subprocess. Path reads retain UTF-8 strict decoding with universal newline translation; byte reads retain
UTF-8 strict decoding with original newline bytes represented unchanged in text. CSV files remain complete source
text for their existing character chunker, rather than becoming attachment-style previews. Invalid UTF-8 fails with
the document parser's typed extraction error. There is no silent truncation.

The existing worker admission, CPU/wall/file/output limits, Linux address-space limit and process-group
cancellation/reaping apply. Byte staging uses the existing capacity-bound temporary-file owner. The normal 64 MiB
worker message/result budget also applies to these text results, so oversized extraction fails rather than leaving
an abandoned thread. Public synchronous parser utilities remain supported; current Core native extraction callers
use the worker. External installation callers and deployed process/container limits still need separate inventory.

### Ingestion metadata isolation

Core `FileKnowledgeSource` also sends document metadata extraction to the same
bounded worker. Previously this second pass reopened PDF/DOCX/PPTX in the host,
and parsed HTML/JSON/YAML there even after the source text had been extracted in
a worker. The fixed metadata operation validates Office package expansion before
opening properties and returns the existing metadata fields, UTC dates and counts
through the data-only transport. Source statistics and chunk metadata retain their
existing semantics. It adds one local worker invocation per source file and no
remote/provider calls. Existing parser admission, process-group cancellation,
CPU/wall/output bounds and Linux address-space bounds apply to this second pass.
Failures become the existing per-file chunking/indexing error; text is not silently
truncated or published without its required metadata.

The standalone `MetadataExtractor` and public synchronous utilities remain
supported APIs. Current Core file ingestion calls the bounded facade; installed
extensions calling the standalone methods directly require their own inventory
and migration. Pure reads of worker-captured image bytes and checksums on the host
are not native document parsing. Artifact export is a separate output-generation
path. The retained 1,000-row spreadsheet mode is an explicit extraction/preview
API; current full KB ingestion passes no row limit.

### Viewer HTTP references

The SPA viewer and authenticated thumbnail/media loader use universal
`/api/v1/attachments/{file_id}/content` or `/download`. They pass the existing
artifact/message reference through the shared attachment API service, including
when the document also carries an agent ID. Binary image/PDF/audio views render
only the authenticated blob (or the explicitly supplied external URL); they do
not synthesize an agent named `default` or a raw API media URL.

Changing the file, artifact or destination-message reference invalidates the
previous object URL and pending response. A denied new reference cannot display
retained bytes, and an older completion cannot replace the new view. The Core
agent-scoped public routes retain their agent-ownership check and use the same
post-authorization byte response helper as the universal download. This adoption
does not remove supported public CRUD routes or change attachment authorization.

Qualification uses real disposable PostgreSQL message references, replaced-message
revocation and storage reads outside DB leases; both download routes preserve the
same headers/bytes. The local Chrome check mounts the actual viewer and chat
thumbnail against those Core routes with a scoped test bearer and synthetic
storage. It is separate from deployed application login/adoption evidence.
