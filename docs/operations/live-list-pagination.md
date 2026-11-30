# Live list continuation

New live collection consumers use opaque `cursor`/`limit` pages with `items` and `next_cursor`. A null cursor ends the
walk. Retry the same cursor after an error; publish the rows and next cursor together only after success. A cursor
carries a position rather than referring to a row, so deleting or hiding the anchor does not invalidate continuation.
Authorization is repeated on every request and the cursor is bound to its caller, tenant, partition and collection.
It is not an authorization credential or a frozen database snapshot.

| Resource | Current production flow and disposition |
| --- | --- |
| Evaluation runs | `GET /evals/runs/page`, SDK `evals.runs.page`, and the Runs UI use immutable `(created_at DESC, id DESC)`. Status updates do not move a row. New runs ahead of the cursor appear on refresh. The page query and coverage aggregates are bounded to the requested page, with no full-population count. |
| Saved question sets | `GET /evals/question-sets/page` and SDK `evals.question_sets.page` page saved database sets in immutable creation order. The Lab write-target picker uses this page instead of advancing offsets through packaged read-only sets. Editing a set does not move its position; mutation still requires current owner authority and the exact revision. |
| Packaged question-set catalog | Existing `/evals/question-sets` retains its packaged-plus-saved catalog shape for compatibility. It is a legacy offset window, not a stable live iterator. Packaged contributions themselves are process-loaded read-only definitions. The actual write-target continuation no longer uses this mixed-prefix window. |
| Lab sessions | `GET /agent-lab/sessions/page`, SDK `agent_lab.page_sessions`, and the Lab sidebar reuse the canonical conversation keyset query with the exact owned-parent metadata/access filters. Order remains `(updated_at DESC, id DESC)`. A previously unseen session that becomes active ahead of the cursor is discovered on refresh; this preserves recent-activity semantics without promising snapshot membership. `total` remains for the sidebar count and does not control continuation. |
| Lab mock-tool chooser | `GET /agent-lab/tool-mock-catalog/page` and the actual editor use `(tool_name ASC, tool_id ASC)` positions. Availability is read again from the current database; hiding the anchor does not skip its successor. New/renamed tools ahead of the cursor appear on refresh. Admin authorization precedes decoding and catalog reads. Existing full-registry materialization remains; this change adds no per-tool database or provider requests. |
| Lab proposals and receipts | These are bounded persisted arrays for a single session/request with their own proposal IDs and revisions, not an offset collection walk. No new pagination protocol is introduced. |
| KB documents and source inventory | Existing canonical `/knowledge-bases/{id}/documents` and `/sources` already use cursor pages, including deleted-anchor continuation and current access checks. Retained `/files` compatibility delegates to the same document query. |
| KB catalog | Current SPA catalog consumers request one bounded array through `getKnowledgeBases`; they do not advance an offset. SDK `knowledge_bases.list` retains its explicit legacy offset window and existing array response. No speculative alternate endpoint or unknown-consumer removal was made. It does not promise stable traversal during insertion/deletion. |
| Batch and background-task lists | SDK methods expose explicit legacy windows; no current SPA offset continuation was found. Existing APIs and owner/tenant filters remain. A manual offset window is not a live iterator guarantee. Adding an unused second collection surface would not fix an observed consumer flow. |
| Batch outputs/results | Offset is an intentional position in the batch's fixed input/result slots (`item_index`), including partial results and retry. The existing SDK results iterator retains this meaningful random access. It is not an offset over newly inserted jobs. |
| Active markers | The current SPA receives the authoritative current marker projection with conversation revisions/invalidations; it does not offset-walk active markers while resolving them. The SDK's explicit `/markers` window remains for existing callers and is not a snapshot iterator. |
| Conversation history and run windows | Existing message-sequence/revision readers own live continuation and invalidation after replacement. Explicit historical offset windows retain their random-access meaning; they do not become an implicit immutable snapshot. |

Legacy offset endpoints remain for existing or unknown callers; they are not used as a fallback when a canonical
cursor fails. The new canonical clients send the opaque token unchanged and preserve the last accepted page on error.
No cursor repairs, generation dispatch, policy expansion or credential persistence are involved.

Migration `0432_evaluation_cursor_index` adds concurrent `(created_at DESC, id DESC)` indexes for saved question sets
and public evaluation runs. The public-run partial predicate excludes skill previews and is a fixed SQL literal so
prepared plans can use it. Completed concurrent builds survive retry; invalid interrupted builds are rebuilt. Existing
rows and migration bytes are retained. Upgrade tenant indexes before adopting new deep-list clients; rollback can drop
these optional indexes without changing stored input, results or cursors.
