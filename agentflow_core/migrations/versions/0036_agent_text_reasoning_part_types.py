"""Split assistant transcript rows into text and reasoning part types.

Revision ID: 0036_agent_text_reasoning_part_types
Revises: 0035_conversation_source_id_backfill
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op

revision = "0036_agent_text_reasoning_part_types"
down_revision = "0035_conversation_source_id_backfill"
branch_labels = None
depends_on = None
backward_compatible = False


_NEW_PART_TYPE_CHECK = (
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

_OLD_PART_TYPE_CHECK = (
    "part_type IN ("
    "'user', "
    "'system', "
    "'agent', "
    "'tool_request', "
    "'tool_response', "
    "'sub_agent_request', "
    "'sub_agent_response', "
    "'system_context'"
    ")"
)

_NEW_FEEDBACK_CHECK = "feedback IS NULL OR (part_type = 'agent_text' AND feedback IN ('thumbs_up', 'thumbs_down'))"
_OLD_FEEDBACK_CHECK = "feedback IS NULL OR (part_type = 'agent' AND feedback IN ('thumbs_up', 'thumbs_down'))"


def upgrade() -> None:
    op.drop_constraint("check_part_feedback", "conversation_parts", type_="check")
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")

    op.execute(
        """
        UPDATE conversation_parts
        SET part_type = 'agent_reasoning'
        WHERE part_type = 'agent'
          AND extra_metadata IS NOT NULL
          AND extra_metadata->>'content_type' = 'reasoning'
        """
    )
    op.execute(
        """
        UPDATE conversation_parts
        SET part_type = 'agent_text'
        WHERE part_type = 'agent'
        """
    )
    op.execute(
        """
        UPDATE conversation_parts
        SET feedback = NULL,
            feedback_updated_at = NULL
        WHERE part_type = 'agent_reasoning'
        """
    )

    op.create_check_constraint("check_part_type", "conversation_parts", _NEW_PART_TYPE_CHECK)
    op.create_check_constraint("check_part_feedback", "conversation_parts", _NEW_FEEDBACK_CHECK)


def downgrade() -> None:
    op.drop_constraint("check_part_feedback", "conversation_parts", type_="check")
    op.drop_constraint("check_part_type", "conversation_parts", type_="check")

    op.execute(
        """
        UPDATE conversation_parts
        SET part_type = 'agent',
            extra_metadata = (
                COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                || jsonb_build_object('content_type', 'reasoning')
            )::json
        WHERE part_type = 'agent_reasoning'
        """
    )
    op.execute(
        """
        UPDATE conversation_parts
        SET part_type = 'agent'
        WHERE part_type = 'agent_text'
        """
    )

    op.create_check_constraint("check_part_type", "conversation_parts", _OLD_PART_TYPE_CHECK)
    op.create_check_constraint("check_part_feedback", "conversation_parts", _OLD_FEEDBACK_CHECK)
