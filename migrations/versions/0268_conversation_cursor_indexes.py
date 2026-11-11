"""Index live conversation pages and their page-only summaries.

Revision ID: 0268_conversation_cursor_indexes
Revises: 0267_catalog_owner_activation

The tenant migration runner applies this revision independently to each tenant
database. Concurrent builds keep conversation/run/feedback writes available.
Retries retain completed indexes and rebuild invalid indexes left by an
interrupted concurrent build.
"""

from alembic import op
import sqlalchemy as sa

revision = "0268_conversation_cursor_indexes"
down_revision = "0267_catalog_owner_activation"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEXES = (
    ("idx_conversations_cursor", "conversations (updated_at DESC, id DESC) WHERE is_active"),
    (
        "idx_conversations_partition_cursor",
        "conversations (scope_partition_key, updated_at DESC, id DESC) WHERE is_active",
    ),
    (
        "idx_conversation_runs_latest",
        "conversation_runs (conversation_id, started_at DESC, id DESC) INCLUDE (status)",
    ),
    (
        "idx_conversation_runs_active_cursor",
        "conversation_runs (conversation_id) WHERE status IN ('queued', 'running')",
    ),
    (
        "idx_conversation_parts_cursor_feedback",
        "conversation_parts (conversation_id, feedback) WHERE part_type = 'agent_text' "
        "AND replaced_at IS NULL AND parent_call_id IS NULL "
        "AND (status IS NULL OR status <> 'pending_reflection') "
        "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'ui_hidden')) IN ('true', '1', 'yes'), false) "
        "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'hidden')) IN ('true', '1', 'yes'), false) "
        "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'injected')) IN ('true', '1', 'yes'), false)",
    ),
)


def upgrade() -> None:
    for name, definition in _INDEXES:
        existing = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT indisvalid, indrelid = to_regclass(:table_name) AS expected_table "
                    "FROM pg_index WHERE indexrelid = to_regclass(:index_name)"
                ),
                {"index_name": name, "table_name": definition.split(" ", 1)[0]},
            )
            .one_or_none()
        )
        if existing is not None:
            if not existing.expected_table:
                raise RuntimeError(f"Index {name} belongs to an unexpected table")
            if existing.indisvalid:
                continue
            with op.get_context().autocommit_block():
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"CREATE INDEX CONCURRENTLY {name} ON {definition}"))


def downgrade() -> None:
    for name, _ in reversed(_INDEXES):
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
