"""Index agent-update delivery and scoped Stop independently of delegated-task addressing."""

from alembic import op
import sqlalchemy as sa

revision = "0383_agent_message_indexes"
down_revision = "0382_migrate_retired_canvas_skill_requirements"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEXES = {
    "idx_batch_jobs_agent_message_source": "ON batch_jobs ((metadata->'config'->>'source_conversation_id'), "
    "(metadata->'config'->>'source_call_id')) "
    "WHERE metadata->>'operation' = 'agent_message_wake'",
    "idx_batch_jobs_pending_agent_message": "ON batch_jobs ((metadata->'config'->>'conversation_id')) "
    "WHERE metadata->>'operation' = 'agent_message_wake' AND status IN ('queued', 'processing')",
}


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, definition in _INDEXES.items():
            valid = op.get_bind().scalar(
                sa.text(
                    "SELECT idx.indisvalid FROM pg_index idx JOIN pg_class relation ON relation.oid=idx.indexrelid "
                    "JOIN pg_namespace namespace ON namespace.oid=relation.relnamespace "
                    "WHERE namespace.nspname=current_schema() AND relation.relname=:name"
                ),
                {"name": name},
            )
            if valid is False:
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
            op.execute(sa.text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {definition}"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in _INDEXES:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
