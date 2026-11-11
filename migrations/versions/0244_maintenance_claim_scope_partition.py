"""Retain the exact conversation partition on maintenance claims.

Scoped conversations remain excluded from enrollment. This column prepares the
durable claim and reconciliation contract so a later activation cannot lose or
reconstruct scope from ambient request context after a crash.

Revision ID: 0244_maintenance_claim_scope_partition
Revises: 0243_personal_wiki_scope_partition
Create Date: 2026-09-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0244_maintenance_claim_scope_partition"
down_revision = "0243_personal_wiki_scope_partition"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    # The DDL before the autocommit boundary must be retry-safe: a failed or
    # timed-out validation leaves the column and NOT VALID constraint committed
    # so a later migration run can resume at validation.
    op.execute("ALTER TABLE conversation_maintenance_progress ADD COLUMN IF NOT EXISTS claim_scope_partition_key TEXT")
    # Enforce new writes immediately without holding a strong table lock for a
    # historical-row scan. Validation uses PostgreSQL's weaker validation lock.
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint AS constraint_metadata
                JOIN pg_class AS relation ON relation.oid = constraint_metadata.conrelid
                JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = current_schema()
                  AND relation.relname = 'conversation_maintenance_progress'
                  AND constraint_metadata.conname = 'maintenance_claim_scope_check'
            ) THEN
                ALTER TABLE conversation_maintenance_progress
                    ADD CONSTRAINT maintenance_claim_scope_check
                    CHECK (claim_token IS NOT NULL OR claim_scope_partition_key IS NULL) NOT VALID;
            END IF;
        END $$;
        """
    )
    # Entering the autocommit block commits the brief ACCESS EXCLUSIVE DDL
    # above. PostgreSQL can then validate under its weaker lock instead of
    # retaining the earlier lock for the full historical scan.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = '30s'")
        try:
            op.execute(
                "ALTER TABLE conversation_maintenance_progress VALIDATE CONSTRAINT maintenance_claim_scope_check"
            )
        finally:
            op.execute("SET lock_timeout = DEFAULT")
            op.execute("SET statement_timeout = DEFAULT")


def downgrade() -> None:
    # The check and destructive DDL must share one exclusive lock. Without it,
    # a worker can acquire a scoped claim after the check and before the column
    # is dropped, silently discarding the claim's fencing metadata.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("LOCK TABLE conversation_maintenance_progress IN ACCESS EXCLUSIVE MODE")
    scoped_claim_exists = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM conversation_maintenance_progress "
            "WHERE claim_token IS NOT NULL AND claim_scope_partition_key IS NOT NULL)"
        )
    )
    if scoped_claim_exists:
        raise RuntimeError("Cannot downgrade maintenance claim scoping while a scoped claim is active.")
    op.drop_constraint(
        "maintenance_claim_scope_check",
        "conversation_maintenance_progress",
        type_="check",
    )
    op.drop_column("conversation_maintenance_progress", "claim_scope_partition_key")
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")
