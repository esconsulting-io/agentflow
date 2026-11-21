"""Finish knowledge-base creations started by the web process before creation moved to the batch worker.

The previous release built file KBs inside the create request and crawled website KBs in a web-process background
task, with the ``kb_processing_reaper`` scheduled job finishing or deleting stale website rows. A web process that
stopped mid-creation left an inactive, unpublished row whose processing status is ``queued``, ``processing``,
``cleanup_pending`` or ``publish_pending``. No job owns such a row, and the reaper is removed, so this migration
terminalizes every one of them:

- A website row whose atomic index was already written (``publish_pending``, or ``processing`` under the
  ``atomic-v1`` protocol, with chunks) is published, as the reaper would have done. It is not assigned to any agent.
- Every other such row is kept as an empty index with processing status ``failed``, so its owner sees it in the
  management catalog and can delete it, retry its files, or create it again. A website row records the interruption
  and requires a refresh; a file row's unfinished sources are marked failed with the same message.

System-managed KBs are excluded. The ``kb_processing_reaper`` scheduled job is deactivated because its handler is no
longer registered; deactivation keeps its run history, as migration 0199 does for retired jobs.

``backward_compatible = True``: the previous release reads both terminal states.

Revision ID: 0357_finish_inflight_kb_creations
Revises: 0356_drop_kb_creation_operations
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0357_finish_inflight_kb_creations"
down_revision = "0356_drop_kb_creation_operations"
branch_labels = None
depends_on = None
backward_compatible = True

_INTERRUPTED = "Creation was interrupted before it finished. Retry the files, refresh, or create it again."

_IN_FLIGHT = """
    kb.is_active = false
    AND kb.source_index_empty = false
    AND COALESCE(kb.extra_metadata->>'managed_by', '') <> 'system_kb'
    AND kb.config->'source_config'->>'processing_status'
        IN ('queued', 'processing', 'cleanup_pending', 'publish_pending')
"""


def upgrade() -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE knowledge_bases AS kb
            SET is_active = true,
                config = jsonb_set(
                    kb.config,
                    '{{source_config}}',
                    (kb.config->'source_config' || jsonb_build_object('processing_status', 'ready'))
                        #- '{{website,processing_error}}'
                        #- '{{website,provisional_publication_protocol}}',
                    true
                ),
                updated_at = CURRENT_TIMESTAMP
            WHERE {_IN_FLIGHT}
              AND kb.config->>'source_type' = 'website'
              AND (
                  kb.config->'source_config'->>'processing_status' = 'publish_pending'
                  OR (
                      kb.config->'source_config'->>'processing_status' = 'processing'
                      AND kb.config->'source_config'->'website'->>'provisional_publication_protocol' = 'atomic-v1'
                  )
              )
              AND EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id = kb.id)
            """
        )
    )
    op.execute(
        sa.text(
            f"""
            UPDATE kb_source_files AS s
            SET state = 'failed', error_message = :message, updated_at = CURRENT_TIMESTAMP
            FROM knowledge_bases AS kb
            WHERE s.kb_id = kb.id
              AND s.state IN ('uploaded', 'queued', 'processing')
              AND {_IN_FLIGHT}
            """
        ).bindparams(message=_INTERRUPTED)
    )
    op.execute(
        sa.text(
            f"""
            UPDATE knowledge_bases AS kb
            SET source_index_empty = true,
                config = jsonb_set(
                    kb.config,
                    '{{source_config}}',
                    (kb.config->'source_config' || jsonb_build_object('processing_status', 'failed'))
                        || CASE
                            WHEN kb.config->>'source_type' = 'website' THEN jsonb_build_object(
                                'website',
                                (COALESCE(kb.config->'source_config'->'website', '{{}}'::jsonb)
                                    - 'provisional_publication_protocol')
                                    || jsonb_build_object(
                                        'processing_error', CAST(:message AS text), 'needs_refresh', true
                                    )
                            )
                            ELSE '{{}}'::jsonb
                        END,
                    true
                ),
                updated_at = CURRENT_TIMESTAMP
            WHERE {_IN_FLIGHT}
            """
        ).bindparams(message=_INTERRUPTED)
    )
    op.execute(
        sa.text(
            """
            UPDATE scheduled_jobs
            SET active = false, next_run_at = NULL, updated_at = now()
            WHERE job_type = 'kb_processing_reaper'
              AND active
            """
        )
    )


def downgrade() -> None:
    # The terminal states are valid for the previous release; the reaper row is reactivated by tenant bootstrap.
    pass
