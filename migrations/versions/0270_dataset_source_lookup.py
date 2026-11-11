"""Index the durable lookup from a cached-result id to its tool_response part, and record cache provenance.

Ref-bound views (``<line_chart ref="cr_…" …/>``) resolve their rows from the
tool_response conversation part that persisted the full tool output, found via
``extra_metadata.cached_tool_result.cache_id``. The partial expression index keeps
that lookup a single bounded index probe per (conversation, cache id).

``cached_results.tool_name`` / ``tool_call_id`` let the stream-time validator
resolve a dataset during the short window before the outbox has applied the
tool_response part; the durable part remains the source of truth. Cache-ref artifact
tags read only provenance-bearing rows, so live rows written before this revision are
backfilled from the tool_response part that recorded their cache id. A live row with
no such part yet (a write still in flight during the deploy) cannot be attributed;
it expires within its TTL and a ref to it asks the model to re-run the tool.
"""

from alembic import op
import sqlalchemy as sa

revision = "0270_dataset_source_lookup"
down_revision = "0269_skill_artifact_requirements"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEX = "idx_cp_cached_result_lookup"

BACKFILL_CACHE_PROVENANCE = sa.text(
    """
    UPDATE cached_results AS cr
    SET tool_name = cp.tool_name, tool_call_id = cp.call_id
    FROM conversation_parts AS cp
    WHERE cr.tool_call_id IS NULL
      AND (cr.expires_at IS NULL OR cr.expires_at > now())
      AND cp.conversation_id = cr.conversation_id
      AND cp.part_type = 'tool_response'
      AND cp.extra_metadata ? 'cached_tool_result'
      AND (cp.extra_metadata -> 'cached_tool_result' ->> 'cache_id') = cr.id
    """
)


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
    op.execute(BACKFILL_CACHE_PROVENANCE)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}"))
    op.drop_column("cached_results", "tool_call_id")
    op.drop_column("cached_results", "tool_name")
