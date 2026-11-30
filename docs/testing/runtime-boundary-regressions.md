# Runtime boundary regressions

## Complete history at the compaction boundary

Automatic compaction keeps the existing context-window threshold. Once compaction is necessary, the current turn
waits for the summary before sending another agent request. A stale checkpoint supplies the prior summary, but
never substitutes for uncovered messages. Provider failure, an empty summary, or a missing summarizer stops the
turn instead of silently returning a shortened history. The original history remains unchanged.

Detached cold-start/refresh scheduling and its rollout arguments have been removed. Existing checkpoints remain
readable. Current checkpoints are reused without another summarizer call. Summary requests keep each assistant
tool batch with its results and fit the aggregate batch to the summarizer's budget. Full saved tool output remains
available through its retrieval ID.

Admitted root turns capture their source before summarization. The checkpoint, hidden context marker and visible
timeline event commit atomically only if the canonical source, previous checkpoint and root ownership still match.
Source validation uses the same fitted tool batches as the summarizer. Canonical child-notice result serialization
retains its complete provenance and excludes only the declared per-model preview. A failed source check stops the turn.

Authoritative regression checks:

- `test_compaction_waits_for_complete_coverage_in_the_same_turn`: a gated summarizer cannot return incomplete
  history, for either a cold start or a stale checkpoint, including a tail with synthetic sequence keys.
- `test_failed_compaction_never_returns_incomplete_context`: summary failure never becomes silent history loss.
- `test_long_conversation_compacts_once_and_keeps_replying`: a conversation that crosses the threshold compacts
  once, carries tool-call and artifact ids, and keeps replying with system + handoff + current turn.
- `test_compaction_waits_for_verified_source_and_commits_events_atomically`: real PostgreSQL/root ownership
  preserves source checks and atomic event writes while the caller waits.
- `test_a_refreshed_checkpoint_after_an_image_compaction_persists`: image references survive incremental
  compaction and are durable when the same call returns.

Tests that required a background gap, a next-turn summary, or dropping history after failure were removed or
replaced with these contracts.

## Superseded archival re-embedding

Queued jobs already coalesce and resolve the tenant's current model when they start. A model change queues
replacement work in the same transaction. There is no model-specific queued payload to migrate or delete.

Each bulk embedding write takes a shared lock on the singleton tenant model configuration and requires the
selected embedding model to equal the batch's model. Policy mutations take the conflicting update lock. The
shared lock lasts through the memory update and commit; no provider request runs while holding it. A superseded
worker stops at this boundary and records a completed job with `result.status = "superseded"` rather than
overwriting newer vectors or continuing through more pages.

For `N` memories and page size 32, provider calls and bulk writes remain bounded by `ceil(N / 32)`. The fence adds
one configuration query per written page, never one query per memory. Existing content/kind/model predicates still
protect edited, deleted and already-current rows.

`test_an_old_reembedding_job_cannot_overwrite_the_new_models_vectors` pauses an old worker at provider dispatch,
changes the model through the production settings service, finishes a replacement on another worker, then
releases the old worker. It checks exact vector/provenance preservation and the superseded outcome.

## Other retained boundaries

- Attachment `view_file` remains dispatchable without KB search tools; its source resolver still owns KB access.
- MCP and OAuth connections use validated numeric public destinations while retaining the original HTTP origin,
  TLS hostname and certificate validation. Environment proxies cannot replace destination resolution.
- Live cancellation registrations are retired by their execution lifetime, with renewed distributed mirrors;
  elapsed age alone does not establish that an execution stopped.
- An explicit save leaves the complete pending review window eligible. The PostgreSQL scheduler regression verifies
  that the saved fact exists once, unrelated facts are written and the cursor reaches the reviewed sequence.
- Explicit forget suppression is consumed once across workers through Redis; uncertain write
  acknowledgements do not create a second local suppression token.

No schema or dependency migration is required. Old checkpoints remain usable. Rollback means reverting the code;
it also restores the previous compaction-gap and stale-worker behavior, so it is not a data-repair operation.
