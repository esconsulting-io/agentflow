"""Add trace phase conversation part types.

Revision ID: 0106_trace_phase_part_types
Revises: 0105_repair_goal_foundation_schema
Create Date: 2026-06-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0106_trace_phase_part_types"
down_revision = "0105_repair_goal_foundation_schema"
branch_labels = None
depends_on = None
backward_compatible = False


_PART_TYPE_CHECK = (
    "part_type IN ("
    "'user', "
    "'agent_text', "
    "'agent_reasoning', "
    "'tool_request', "
    "'tool_response', "
    "'sub_agent_request', "
    "'sub_agent_response', "
    "'phase_request', "
    "'phase_response', "
    "'system_event'"
    ")"
)

_OLD_PART_TYPE_CHECK = (
    "part_type IN ("
    "'user', "
    "'agent_text', "
    "'agent_reasoning', "
    "'tool_request', "
    "'tool_response', "
    "'sub_agent_request', "
    "'sub_agent_response', "
    "'system_event'"
    ")"
)

_TRACE_PHASE_ROWS_EXIST_SQL = sa.text(
    """
    SELECT EXISTS (
        SELECT 1
        FROM conversation_parts
        WHERE part_type IN ('phase_request', 'phase_response')
        LIMIT 1
    )
    """
)


def upgrade() -> None:
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_type", "conversation_parts", _PART_TYPE_CHECK)


def downgrade() -> None:
    has_trace_phase_rows = op.get_bind().execute(_TRACE_PHASE_ROWS_EXIST_SQL).scalar()
    if has_trace_phase_rows:
        raise RuntimeError(
            "Cannot downgrade 0106_trace_phase_part_types while trace phase conversation parts exist. "
            "Archive or explicitly delete phase_request/phase_response rows before downgrading."
        )
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_type", "conversation_parts", _OLD_PART_TYPE_CHECK)
