"""Normalize scheduled-task artifact state keys.

Revision ID: 0079_normalize_scheduled_task_artifact_state
Revises: 0078_backfill_invalid_gpt55_mini_models
Create Date: 2026-05-31
"""

from alembic import op
import sqlalchemy as sa

revision = "0079_normalize_scheduled_task_artifact_state"
down_revision = "0078_backfill_invalid_gpt55_mini_models"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET state =
                state
                - 'scheduled_task_uuid'
                - 'scheduled_task_updated_at'
                - 'scheduled_task_saving'
                - 'scheduled_task_saving_at'
                - 'scheduled_task_save_failed_at'
                - 'scheduled_task_schedule_kind'
                - 'scheduled_task_last_run_at'
                - 'scheduled_task_next_run_at'
                - 'scheduled_task_last_error'
                || CASE
                    WHEN state ? 'task_uuid' OR NOT state ? 'scheduled_task_uuid'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('task_uuid', state->'scheduled_task_uuid')
                END
                || CASE
                    WHEN state ? 'backend_updated_at' OR NOT state ? 'scheduled_task_updated_at'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('backend_updated_at', state->'scheduled_task_updated_at')
                END
                || CASE
                    WHEN state ? 'saving' OR NOT state ? 'scheduled_task_saving'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('saving', state->'scheduled_task_saving')
                END
                || CASE
                    WHEN state ? 'saving_at' OR NOT state ? 'scheduled_task_saving_at'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('saving_at', state->'scheduled_task_saving_at')
                END
                || CASE
                    WHEN state ? 'save_failed_at' OR NOT state ? 'scheduled_task_save_failed_at'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('save_failed_at', state->'scheduled_task_save_failed_at')
                END
                || CASE
                    WHEN state ? 'schedule_kind' OR NOT state ? 'scheduled_task_schedule_kind'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('schedule_kind', state->'scheduled_task_schedule_kind')
                END
                || CASE
                    WHEN state ? 'last_run_at' OR NOT state ? 'scheduled_task_last_run_at'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('last_run_at', state->'scheduled_task_last_run_at')
                END
                || CASE
                    WHEN state ? 'next_run_at' OR NOT state ? 'scheduled_task_next_run_at'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('next_run_at', state->'scheduled_task_next_run_at')
                END
                || CASE
                    WHEN state ? 'last_error' OR NOT state ? 'scheduled_task_last_error'
                        THEN '{}'::jsonb
                    ELSE jsonb_build_object('last_error', state->'scheduled_task_last_error')
                END
            WHERE artifact_type = 'draft_scheduled_task'
              AND jsonb_typeof(state) = 'object'
              AND (
                    state ? 'scheduled_task_uuid'
                 OR state ? 'scheduled_task_updated_at'
                 OR state ? 'scheduled_task_saving'
                 OR state ? 'scheduled_task_saving_at'
                 OR state ? 'scheduled_task_save_failed_at'
                 OR state ? 'scheduled_task_schedule_kind'
                 OR state ? 'scheduled_task_last_run_at'
                 OR state ? 'scheduled_task_next_run_at'
                 OR state ? 'scheduled_task_last_error'
              );
            """
        )
    )


def downgrade() -> None:
    # Intentional no-op: the prefixed keys are no longer accepted by the
    # scheduled-task state contract.
    pass
