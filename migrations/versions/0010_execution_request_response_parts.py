"""Expand conversation_parts for execution request/response rows.

Revision ID: 0010_exec_request_response
Revises: 0009_bg_model_default
Create Date: 2026-03-10
"""

from __future__ import annotations

from alembic import op

revision = "0010_exec_request_response"
down_revision = "0009_bg_model_default"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("DELETE FROM conversation_parts WHERE part_type IN ('tool', 'sub_agent')")

    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_type",
        "conversation_parts",
        "part_type IN ("
        "'user', "
        "'system', "
        "'agent', "
        "'tool_request', "
        "'tool_response', "
        "'sub_agent_request', "
        "'sub_agent_response'"
        ")",
    )

    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_status",
        "conversation_parts",
        "status IS NULL OR status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
    )


def downgrade() -> None:
    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_status",
        "conversation_parts",
        "status IS NULL OR status IN ('running', 'completed', 'failed', 'cancelled')",
    )

    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_type",
        "conversation_parts",
        "part_type IN ('user', 'system', 'agent', 'tool', 'sub_agent')",
    )
