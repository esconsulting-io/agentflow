"""Build Teams thread uniqueness and pending-order indexes without blocking writes."""

from alembic import op
import sqlalchemy as sa

revision = "0334_teams_thread_indexes"
down_revision = "0333_teams_thread_origin"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_teams_thread_origin",
            "conversations",
            ["origin_id"],
            unique=True,
            postgresql_where=sa.text("origin_type = 'teams_thread'"),
            postgresql_concurrently=True,
        )
        op.create_index(
            "idx_teams_turn_pending_thread",
            "batch_jobs",
            [sa.text("(metadata->'config'->>'thread_id')"), "created_at", "id"],
            postgresql_where=sa.text("metadata->>'operation' = 'teams_turn' AND status IN ('queued', 'processing')"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("idx_teams_turn_pending_thread", "batch_jobs", postgresql_concurrently=True)
        op.drop_index("uq_teams_thread_origin", "conversations", postgresql_concurrently=True)
