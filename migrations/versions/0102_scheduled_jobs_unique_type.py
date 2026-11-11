"""Add a unique constraint on scheduled_jobs (tenant_id, job_type).

One canonical scheduled job per (tenant, job_type). This makes idempotent
bootstrap seeding race-safe via ``ON CONFLICT ... DO NOTHING`` when two tenant
bootstraps run concurrently for the same tenant.

Revision ID: 0102_scheduled_jobs_unique_type
Revises: 0101_execution_metrics_survive_conversation_delete
Create Date: 2026-06-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0102_scheduled_jobs_unique_type"
down_revision = "0101_execution_metrics_survive_conversation_delete"
branch_labels = None
depends_on = None
backward_compatible = False

# Prior bootstrap races could insert more than one row per (tenant_id, job_type)
# before the unique constraint existed. De-duplicate first — keeping the oldest
# row (earliest created_at, tie-broken by id) — so constraint creation succeeds.
_DEDUPE_SQL = """
DELETE FROM scheduled_jobs s
USING (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY tenant_id, job_type
               ORDER BY created_at ASC, id ASC
           ) AS rn
    FROM scheduled_jobs
) dup
WHERE s.id = dup.id
  AND dup.rn > 1
"""


def upgrade() -> None:
    op.execute(sa.text(_DEDUPE_SQL))
    op.create_unique_constraint(
        "uq_scheduled_jobs_tenant_id_job_type",
        "scheduled_jobs",
        ["tenant_id", "job_type"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_scheduled_jobs_tenant_id_job_type",
        "scheduled_jobs",
        type_="unique",
    )
