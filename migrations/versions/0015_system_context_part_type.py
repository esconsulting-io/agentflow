"""Add system_context part_type to conversation_parts.

Revision ID: 0015_system_context_part_type
Revises: 0014_scheduled_jobs
Create Date: 2026-03-28
"""

from __future__ import annotations

from alembic import op

revision = "0015_system_context_part_type"
down_revision = "0014_scheduled_jobs"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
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
        "'sub_agent_response', "
        "'system_context'"
        ")",
    )


def downgrade() -> None:
    op.execute("DELETE FROM conversation_parts WHERE part_type = 'system_context'")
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
