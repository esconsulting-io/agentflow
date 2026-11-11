"""Add renewable ownership fencing for submitted provider batch polling.

Revision ID: 0183_provider_batch_poll_fencing
Revises: 0182_move_about_user_into_current_user
"""

from alembic import op
import sqlalchemy as sa

revision = "0183_provider_batch_poll_fencing"
down_revision = "0182_move_about_user_into_current_user"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # The columns are additive and all submitted rows remain readable during
    # migration, but the worker binary cutover still requires the repository's
    # strict-maintenance deployment mode. A previous worker does not know how
    # to honor this ownership group. New workers atomically populate or clear
    # the complete group after that coordinated cutover.
    op.add_column("batch_jobs", sa.Column("provider_poll_token", sa.Uuid(), nullable=True))
    op.add_column(
        "batch_jobs",
        sa.Column("provider_poll_generation", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.add_column("batch_jobs", sa.Column("provider_poll_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("batch_jobs", sa.Column("provider_poll_owner_id", sa.Text(), nullable=True))
    op.add_column(
        "batch_jobs",
        sa.Column("provider_poll_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("batch_jobs", sa.Column("provider_poll_heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_batch_jobs_provider_poll_generation_non_negative",
        "batch_jobs",
        "provider_poll_generation >= 0",
    )
    op.create_check_constraint(
        "ck_batch_jobs_provider_poll_claim_complete",
        "batch_jobs",
        "(provider_poll_token IS NULL AND provider_poll_started_at IS NULL "
        "AND provider_poll_owner_id IS NULL AND provider_poll_lease_expires_at IS NULL "
        "AND provider_poll_heartbeat_at IS NULL) OR "
        "(provider_poll_token IS NOT NULL AND provider_poll_started_at IS NOT NULL "
        "AND provider_poll_owner_id IS NOT NULL AND provider_poll_owner_id <> '' "
        "AND provider_poll_lease_expires_at IS NOT NULL AND provider_poll_heartbeat_at IS NOT NULL)",
    )
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY idx_batch_jobs_provider_poll_available
                ON batch_jobs (
                    (metadata->>'tenant_id'),
                    provider_poll_lease_expires_at,
                    created_at
                )
                WHERE status = 'submitted' AND metadata ? 'provider_batch'
                """
            )
        )


def downgrade() -> None:
    # Removing these columns while a worker owns a submitted poll would erase
    # its fence and make the prior race live again. A drained deployment can
    # downgrade safely because the migration contains no data rewrite.
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM batch_jobs
                    WHERE status = 'submitted'
                      AND provider_poll_token IS NOT NULL
                ) THEN
                    RAISE EXCEPTION
                        '0183 downgrade requires submitted provider poll leases to be drained';
                END IF;
            END $$
            """
        )
    )
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_provider_poll_available"))
    op.drop_constraint("ck_batch_jobs_provider_poll_claim_complete", "batch_jobs", type_="check")
    op.drop_constraint("ck_batch_jobs_provider_poll_generation_non_negative", "batch_jobs", type_="check")
    op.drop_column("batch_jobs", "provider_poll_heartbeat_at")
    op.drop_column("batch_jobs", "provider_poll_lease_expires_at")
    op.drop_column("batch_jobs", "provider_poll_owner_id")
    op.drop_column("batch_jobs", "provider_poll_started_at")
    op.drop_column("batch_jobs", "provider_poll_generation")
    op.drop_column("batch_jobs", "provider_poll_token")
