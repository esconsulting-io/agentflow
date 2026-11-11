"""Add indexes for the admin Usage metrics dashboard.

Revision ID: 0115_usage_metrics_indexes
Revises: 0114_agent_lab_trace_phase_payloads
Create Date: 2026-07-02

``GET /api/v1/admin/usage/metrics`` repeatedly aggregates recent
``conversation_parts`` rows by day, hour, user, agent, tool, and sub-agent.
The baseline table indexes are mostly single-column, so these dashboard
queries can devolve into broad scans as conversation history grows. The
partial indexes below match the endpoint's metric row sets while avoiding
indexing unrelated transcript/system rows.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0115_usage_metrics_indexes"
down_revision = "0114_agent_lab_trace_phase_payloads"
branch_labels = None
depends_on = None
backward_compatible = False


_USAGE_INDEX_STATEMENTS: tuple[str, ...] = (
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_tool_request_started
    ON conversation_parts (started_at, conversation_id, parent_call_id)
    INCLUDE (tool_name, status, duration_ms, completed_at)
    WHERE part_type = 'tool_request';
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_sub_agent_request_started
    ON conversation_parts (started_at, conversation_id, call_id)
    INCLUDE (id, tool_name, status, duration_ms, completed_at)
    WHERE part_type = 'sub_agent_request';
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_sub_agent_call_lookup
    ON conversation_parts (part_type, conversation_id, call_id)
    WHERE call_id IS NOT NULL;
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_parent_child_metrics
    ON conversation_parts (conversation_id, parent_call_id, part_type)
    INCLUDE (id, completed_at, duration_ms)
    WHERE parent_call_id IS NOT NULL
      AND part_type IN ('agent_reasoning', 'agent_text', 'tool_request');
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_root_agent_steps_started
    ON conversation_parts (started_at, part_type)
    INCLUDE (completed_at, duration_ms, feedback, feedback_updated_at)
    WHERE parent_call_id IS NULL
      AND part_type IN ('agent_reasoning', 'agent_text');
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_root_agent_feedback
    ON conversation_parts (feedback_updated_at, conversation_id)
    INCLUDE (feedback, started_at)
    WHERE part_type = 'agent_text'
      AND parent_call_id IS NULL
      AND feedback IS NOT NULL;
    """,
    """
    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversation_runs_usage_started
    ON conversation_runs (started_at)
    INCLUDE (completed_at)
    WHERE completed_at IS NOT NULL;
    """,
)

_DROP_USAGE_INDEX_STATEMENTS: tuple[str, ...] = (
    "DROP INDEX CONCURRENTLY IF EXISTS idx_conversation_runs_usage_started;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_root_agent_feedback;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_root_agent_steps_started;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_parent_child_metrics;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_sub_agent_call_lookup;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_sub_agent_request_started;",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_tool_request_started;",
)


def _execute_concurrent_index_statements(statements: tuple[str, ...]) -> None:
    for statement in statements:
        with op.get_context().autocommit_block():
            op.execute(sa.text(statement))


def upgrade() -> None:
    _execute_concurrent_index_statements(_USAGE_INDEX_STATEMENTS)


def downgrade() -> None:
    _execute_concurrent_index_statements(_DROP_USAGE_INDEX_STATEMENTS)
