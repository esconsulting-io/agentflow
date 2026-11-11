"""Rename stored system context rows to system events.

Revision ID: 0047_system_event_part_type
Revises: 0046_prompt_blocks
Create Date: 2026-05-01
"""

from __future__ import annotations

from alembic import op

revision = "0047_system_event_part_type"
down_revision = "0046_prompt_blocks"
branch_labels = None
depends_on = None
backward_compatible = False


_SYSTEM_EVENT_PART_TYPE_CHECK = (
    "part_type IN ("
    "'user', "
    "'system', "
    "'agent_text', "
    "'agent_reasoning', "
    "'tool_request', "
    "'tool_response', "
    "'sub_agent_request', "
    "'sub_agent_response', "
    "'system_event'"
    ")"
)

_SYSTEM_CONTEXT_PART_TYPE_CHECK = (
    "part_type IN ("
    "'user', "
    "'system', "
    "'agent_text', "
    "'agent_reasoning', "
    "'tool_request', "
    "'tool_response', "
    "'sub_agent_request', "
    "'sub_agent_response', "
    "'system_context'"
    ")"
)


def upgrade() -> None:
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.execute("UPDATE conversation_parts SET part_type = 'system_event' WHERE part_type = 'system_context'")
    op.create_check_constraint("check_part_type", "conversation_parts", _SYSTEM_EVENT_PART_TYPE_CHECK)


def downgrade() -> None:
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.execute("UPDATE conversation_parts SET part_type = 'system_context' WHERE part_type = 'system_event'")
    op.create_check_constraint("check_part_type", "conversation_parts", _SYSTEM_CONTEXT_PART_TYPE_CHECK)
