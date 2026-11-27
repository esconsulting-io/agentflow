# Catalog writes and document-page regression contracts

`tests/integration/test_catalog_bulk_and_deletion.py` owns PostgreSQL coverage for:

- Deleting an Agent Lab experiment, its owned candidates and dependent rows in one transaction. Failure to record cleanup must roll back every deletion. Candidate references cannot delete another experiment's conversations.
- Retrying cache cleanup through the existing persistence outbox after deletion commits. Cache outages cannot resurrect conversations or lose cleanup intent.
- Cleanup works with one admitted tenant session and one pool slot. Its tenant-scoped cache deletion uses one SQL statement for one or twenty conversations, shares the outbox transaction, and rolls back when history invalidation fails. Stream notifications remain after commit.
- Assigning one tool to one or twenty agents with the same SQL statement count. User assignment ownership and saved overrides survive; a missing agent rolls back the entire requested selection.
- Replacing parent relationships using at most one insert, one removal and one count update, independent of parent count. Existing graph locking, cycle rejection and tool-requirement convergence remain authoritative.

`tests/integration/knowledge/test_document_pages.py` owns the database/API page contract:

- `/api/v1/knowledge-bases/{id}/files` returns the existing array shape, with a default limit of 100 and maximum of 500. `X-Next-Cursor`, exposed through CORS, exists only when another page is available. Pass it unchanged as `after`.
- Pages use document-ID order, independent of update timestamps. Removing the cursor's source document does not prevent continuation. Invalid limits and malformed cursors return 422.
- Managed-file visibility is evaluated before page selection. Denied files do not consume slots. Aggregation of content bytes and metadata happens for selected documents rather than the entire KB.
- Full internal document listing remains available for KB maintenance; browser requests are bounded. This is a keyset continuation, not a snapshot: documents inserted behind a cursor appear on refresh.

For toolkit imports, existing persistence/restore coverage remains in `test_customer_toolkit_service.py`; sorted tool locks now use the shared batched `acquire_locks` implementation.

## Rollout

Deploy the SPA continuation consumer first. The current backend returns the full array without a cursor, so the updated client continues to work before the Core rollout. The new backend returns the same array plus a continuation header; users then request another page through the existing Load more interaction. No dual response parser is needed.

No schema migration or persisted identity change is introduced. The new `cleanup_deleted_conversations` outbox handler must remain available until its pending rows drain; inspect pending cleanup before rolling back to an older Core package. Older workers retain unknown-handler rows for retry rather than deleting them. Other catalog writes retain existing transaction/lock order.
