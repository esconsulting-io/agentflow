"""Add typed, fenced ownership to locally processed batch jobs.

Revision ID: 0169_batch_job_claim_fencing
Revises: 0168_merge_guardrail_and_scheduled_wakeup_heads
"""

from alembic import op
import sqlalchemy as sa

revision = "0169_batch_job_claim_fencing"
down_revision = "0168_merge_guardrail_and_scheduled_wakeup_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("batch_jobs", sa.Column("claim_token", sa.Uuid(), nullable=True))
    op.add_column("batch_jobs", sa.Column("claim_generation", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("batch_jobs", sa.Column("claim_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("batch_jobs", sa.Column("claim_owner_id", sa.Text(), nullable=True))
    op.add_column("batch_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("batch_jobs", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("batch_jobs", sa.Column("failed_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("batch_jobs", sa.Column("abandonment_reason", sa.Text(), nullable=True))

    # Strict maintenance stops every API and worker process before this migration.
    # Async operations can have an external side effect that committed before its
    # item/result projection. Replaying them would manufacture certainty and can
    # duplicate work, so deployment must drain them first.
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM batch_jobs
                    WHERE status = 'processing'
                      AND metadata->>'operation' IN (
                          'child_message_wake',
                          'sub_agent_async',
                          'tool_async',
                          'goal_check_now',
                          'goal_continuation_follow_up',
                          'goal_progress_follow_up',
                          'goal_start_follow_up',
                          'goal_checkpoint_after_run',
                          'goal_timer',
                          'goal_system_recheck'
                      )
                ) THEN
                    RAISE EXCEPTION
                        '0169 requires all processing async batch jobs to be drained before migration';
                END IF;
            END $$
            """
        )
    )

    # The current worker replaced goal_system_recheck with goal_timer. Preserve
    # queued waits created by the previous revision by translating their payload
    # in place; processing attempts remain blocked by the drain guard above.
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET metadata = jsonb_set(
                jsonb_set(metadata, '{operation}', '"goal_timer"'::jsonb),
                '{config}',
                metadata->'config' || jsonb_build_object(
                    'branch_id', 'system_recheck',
                    'wake_reason', 'system_recheck',
                    'wake_payload', jsonb_build_object(
                        'purpose', 'System re-check: the previous turn ended without a declared next step.',
                        'root_call_id', metadata->'config'->>'root_call_id'
                    )
                )
            )
            WHERE status = 'queued'
              AND metadata->>'operation' = 'goal_system_recheck'
            """
        )
    )

    # No stopped process still owns the remaining processing rows. Make their
    # abandonment explicit instead of manufacturing a token for a dead attempt.
    op.execute(
        sa.text(
            """
            UPDATE batch_job_items AS item
            SET status = CASE
                    WHEN job.metadata->'config'->>'managed_by' = 'request_task'
                        OR job.metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN 'failed'
                    ELSE 'pending'
                END,
                result = NULL,
                error = CASE
                    WHEN job.metadata->'config'->>'managed_by' = 'request_task'
                        THEN 'Processing attempt was abandoned during claim-fencing deployment'
                    WHEN job.metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN 'Provider submission outcome is unknown after claim-fencing deployment'
                    ELSE NULL
                END,
                processed_at = CASE
                    WHEN job.metadata->'config'->>'managed_by' = 'request_task'
                        OR job.metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN NOW()
                    ELSE NULL
                END
            FROM batch_jobs AS job
            WHERE item.job_id = job.id
              AND job.status = 'processing'
              AND item.status IN ('pending', 'processing')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET failed_attempts = CASE
                    WHEN metadata ? 'failed_attempts' THEN (metadata->>'failed_attempts')::integer
                    ELSE 0
                END,
                status = CASE
                    WHEN status = 'processing' AND metadata->'config'->>'managed_by' = 'request_task'
                        THEN 'failed'
                    WHEN status = 'processing' AND metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN 'failed'
                    WHEN status = 'processing' THEN 'queued'
                    ELSE status
                END,
                error = CASE
                    WHEN status = 'processing' AND metadata->'config'->>'managed_by' = 'request_task'
                        THEN 'Processing attempt was abandoned during claim-fencing deployment'
                    WHEN status = 'processing' AND metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN 'Provider submission outcome is unknown after claim-fencing deployment'
                    ELSE error
                END,
                completed_at = CASE
                    WHEN status = 'processing' AND metadata->'config'->>'managed_by' = 'request_task'
                        THEN NOW()
                    WHEN status = 'processing' AND metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN NOW()
                    ELSE completed_at
                END,
                processed_items = CASE
                    WHEN status = 'processing' AND (
                        metadata->'config'->>'managed_by' = 'request_task'
                        OR metadata->'config'->>'execution_mode' = 'provider_batch'
                    ) THEN total_items
                    WHEN status = 'processing' THEN (
                        SELECT COUNT(*)
                        FROM batch_job_items
                        WHERE job_id = batch_jobs.id
                          AND status IN ('completed', 'failed', 'cancelled')
                    )
                    ELSE processed_items
                END,
                started_at = CASE WHEN status = 'processing' THEN NULL ELSE started_at END,
                run_after = CASE
                    WHEN status = 'processing' AND COALESCE(metadata->'config'->>'managed_by', '') <> 'request_task'
                        AND COALESCE(metadata->'config'->>'execution_mode', '') <> 'provider_batch'
                        THEN NOW()
                    ELSE run_after
                END,
                abandonment_reason = CASE
                    WHEN status = 'processing' AND metadata->'config'->>'execution_mode' = 'provider_batch'
                        THEN 'provider_submission_outcome_unknown'
                    WHEN status = 'processing' THEN 'claim_fencing_deployment'
                    ELSE NULL
                END,
                metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at' - 'failed_attempts'
            WHERE status = 'processing'
               OR metadata ? 'processing_lease_at'
               OR metadata ? 'failed_attempts'
            """
        )
    )
    op.create_check_constraint(
        "ck_batch_jobs_failed_attempts_non_negative",
        "batch_jobs",
        "failed_attempts >= 0",
    )
    op.create_check_constraint(
        "ck_batch_jobs_claim_generation_non_negative",
        "batch_jobs",
        "claim_generation >= 0",
    )
    op.create_check_constraint(
        "ck_batch_jobs_processing_claim_complete",
        "batch_jobs",
        "(status = 'processing' AND claim_token IS NOT NULL AND claim_started_at IS NOT NULL "
        "AND claim_owner_id IS NOT NULL AND claim_owner_id <> '' "
        "AND lease_expires_at IS NOT NULL AND heartbeat_at IS NOT NULL) OR "
        "(status <> 'processing' AND claim_token IS NULL AND claim_started_at IS NULL "
        "AND lease_expires_at IS NULL AND heartbeat_at IS NULL)",
    )
    op.create_index(
        "idx_batch_jobs_processing_lease_expiry",
        "batch_jobs",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'processing'"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "0169 cannot be downgraded safely: removing claim tokens would re-enable stale-worker writes. "
        "Forward-fix instead."
    )
