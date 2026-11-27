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
