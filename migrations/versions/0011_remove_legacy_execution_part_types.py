"""Remove legacy tool/sub_agent conversation part types.

Revision ID: 0011_remove_legacy_execution_part_types
Revises: 0010_exec_request_response
Create Date: 2026-03-12
"""

from __future__ import annotations

from alembic import op


revision = "0011_remove_legacy_execution_part_types"
down_revision = "0010_exec_request_response"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM conversation_parts "
        "WHERE part_type IN ('tool', 'sub_agent')"
    )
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


def downgrade() -> None:
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_type",
        "conversation_parts",
        "part_type IN ("
        "'user', "
        "'system', "
        "'agent', "
        "'tool', "
        "'sub_agent', "
        "'tool_request', "
        "'tool_response', "
        "'sub_agent_request', "
        "'sub_agent_response'"
        ")",
    )
