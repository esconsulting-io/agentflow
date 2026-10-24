"""Index the durable lookup from a cached-result id to its tool_response part, and record cache provenance.

Ref-bound views (``<line_chart ref="cr_…" …/>``) resolve their rows from the
tool_response conversation part that persisted the full tool output, found via
``extra_metadata.cached_tool_result.cache_id``. The partial expression index keeps
that lookup a single bounded index probe per (conversation, cache id).

``cached_results.tool_name`` / ``tool_call_id`` let the stream-time validator
resolve a dataset during the short window before the outbox has applied the
tool_response part; the durable part remains the source of truth.
"""

from alembic import op
import sqlalchemy as sa

revision = "0264_dataset_source_lookup"
down_revision = "0263_agent_retrieval_mode"
branch_labels = None
depends_on = None

_INDEX = "idx_cp_cached_result_lookup"


def upgrade() -> None:
    op.add_column("cached_results", sa.Column("tool_name", sa.String(length=255), nullable=True))
    op.add_column("cached_results", sa.Column("tool_call_id", sa.String(length=255), nullable=True))
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON conversation_parts "
                "(conversation_id, ((extra_metadata -> 'cached_tool_result' ->> 'cache_id'))) "
                "WHERE part_type = 'tool_response' AND extra_metadata ? 'cached_tool_result'"
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}"))
    op.drop_column("cached_results", "tool_call_id")
    op.drop_column("cached_results", "tool_name")
