"""Add indexes for tenant-scale batch queue and listing paths.

Revision ID: 0052_batch_job_scale_indexes
Revises: 0051_merge_gpt52_prompt_heads
Create Date: 2026-05-03
"""

from alembic import op
import sqlalchemy as sa

revision = "0052_batch_job_scale_indexes"
down_revision = "0051_merge_gpt52_prompt_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # These tables can be large on existing tenants. Build concurrently so
    # deploy-time migration does not block batch job writes.
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_batch_jobs_tenant_status_created_at
                ON batch_jobs ((metadata->>'tenant_id'), status, created_at)
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_batch_jobs_owner_tenant_created_at
                ON batch_jobs (created_by_user_id, (metadata->>'tenant_id'), created_at DESC)
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_batch_jobs_owner_tenant_operation_created_at
                ON batch_jobs (created_by_user_id, (metadata->>'tenant_id'), (metadata->>'operation'), created_at DESC)
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_batch_job_items_job_status_item_index
                ON batch_job_items (job_id, status, item_index)
                """
            )
        )
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_job_items_job_status"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_batch_job_items_job_status
                ON batch_job_items (job_id, status)
                """
            )
        )
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_job_items_job_status_item_index"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_owner_tenant_operation_created_at"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_owner_tenant_created_at"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_tenant_status_created_at"))
