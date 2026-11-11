"""Repair persisted Agent Lab sessions after the replay projection was removed.

Revision ID: 0200_repair_agent_lab_session_data
Revises: 0199_retire_budget_capture_fence
"""

from __future__ import annotations

from alembic import op

revision = "0200_repair_agent_lab_session_data"
down_revision = "0199_retire_budget_capture_fence"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        """
        WITH first_messages AS (
            SELECT DISTINCT ON (conversation_id)
                conversation_id,
                btrim(content) AS prompt
            FROM conversation_parts
            WHERE part_type = 'system_event'
              AND extra_metadata @> '{"agent_lab_event":"message"}'::jsonb
              AND content IS NOT NULL
              AND btrim(content) <> ''
              AND replaced_at IS NULL
            ORDER BY conversation_id, seq
        )
        UPDATE conversations AS conversation
        SET
            title = CASE
                WHEN char_length(first_messages.prompt) > 60
                    THEN left(first_messages.prompt, 57) || '...'
                ELSE first_messages.prompt
            END
        FROM first_messages
        WHERE conversation.id = first_messages.conversation_id
          AND conversation.origin_type = 'agent_lab'
          AND conversation.extra_metadata @> '{"agent_lab":{"record_type":"session"}}'::jsonb
          AND conversation.title IN ('Agent Lab', 'New Conversation')
          AND conversation.extra_metadata->'agent_lab'->>'title_mode' IS DISTINCT FROM 'manual'
        """
    )
    op.execute(
        """
        WITH repaired_parts AS (
            SELECT
                part.id,
                jsonb_agg(
                    CASE
                        WHEN jsonb_typeof(lane.value) = 'object'
                            THEN lane.value - 'content' - 'observed'
                        ELSE lane.value
                    END
                    ORDER BY lane.ordinality
                ) AS lanes
            FROM conversation_parts AS part
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                        THEN part.extra_metadata->'lanes'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS lane(value, ordinality)
            WHERE part.part_type = 'system_event'
              AND part.extra_metadata @> '{"agent_lab_event":"message"}'::jsonb
              AND jsonb_typeof(part.extra_metadata->'lanes') = 'array'
            GROUP BY part.id
            HAVING bool_or(
                jsonb_typeof(lane.value) = 'object'
                AND (lane.value ? 'content' OR lane.value ? 'observed')
            )
        )
        UPDATE conversation_parts AS part
        SET extra_metadata = jsonb_set(part.extra_metadata, '{lanes}', repaired_parts.lanes, false)
        FROM repaired_parts
        WHERE part.id = repaired_parts.id
        """
    )


def downgrade() -> None:
    # The removed replay-only fields and overwritten placeholder titles cannot
    # be restored without reintroducing the abandoned persisted contract.
    pass
