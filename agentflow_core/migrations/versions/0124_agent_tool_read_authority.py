"""Derive agent tool names and counts from active assignment rows.

Revision ID: 0124_agent_tool_read_authority
Revises: 0123_agent_tool_assignment_authority
Create Date: 2026-07-09
"""

from alembic import op
import sqlalchemy as sa

revision = "0124_agent_tool_read_authority"
down_revision = "0123_agent_tool_assignment_authority"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Reflection is an internal, flag-gated capability rather than an assignable
    # tool. The 0123 foreign key cascades this deletion to every legacy
    # agent_tools row so it cannot inflate direct-assignment counts.
    op.execute("DELETE FROM tools WHERE is_system_tool = true AND name = 'reflection'")
    op.execute(
        """
        UPDATE agents
        SET extra_metadata = (COALESCE(extra_metadata::jsonb, '{}'::jsonb) - 'tool_assignments')::json
        WHERE COALESCE(extra_metadata::jsonb, '{}'::jsonb) ? 'tool_assignments'
        """
    )
    op.execute(
        """
        UPDATE conversations
        SET extra_metadata = jsonb_set(
            extra_metadata,
            '{agent_lab,targets}',
            COALESCE(
                (
                    SELECT jsonb_agg(target.value - 'tool_count' ORDER BY target.ordinality)
                    FROM jsonb_array_elements(extra_metadata->'agent_lab'->'targets')
                        WITH ORDINALITY AS target(value, ordinality)
                ),
                '[]'::jsonb
            ),
            false
        )
        WHERE extra_metadata @> '{"agent_lab":{"record_type":"session"}}'::jsonb
          AND jsonb_typeof(extra_metadata->'agent_lab'->'targets') = 'array'
        """
    )
    op.execute(
        """
        UPDATE conversations
        SET extra_metadata = jsonb_set(
            extra_metadata,
            '{agent_lab,target}',
            (extra_metadata->'agent_lab'->'target') - 'tool_count'::text,
            false
        )
        WHERE extra_metadata @> '{"agent_lab":{"record_type":"child"}}'::jsonb
          AND jsonb_typeof(extra_metadata->'agent_lab'->'target') = 'object'
        """
    )
    op.drop_column("agents", "tool_count")


def downgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("tool_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(
        """
        WITH assignment_snapshots AS (
            SELECT
                agents.id AS agent_id,
                COALESCE(
                    jsonb_agg(tools.name ORDER BY tools.name)
                        FILTER (WHERE tools.name IS NOT NULL),
                    '[]'::jsonb
                ) AS tool_names
            FROM agents
            LEFT JOIN agent_tools
              ON agent_tools.agent_id = agents.id
             AND agent_tools.is_active = true
            LEFT JOIN tools
              ON tools.name = agent_tools.tool_name
             AND tools.is_active = true
            GROUP BY agents.id
        )
        UPDATE agents
        SET
            tool_count = jsonb_array_length(assignment_snapshots.tool_names),
            extra_metadata = jsonb_set(
                COALESCE(agents.extra_metadata::jsonb, '{}'::jsonb),
                '{tool_assignments}',
                assignment_snapshots.tool_names,
                true
            )::json
        FROM assignment_snapshots
        WHERE assignment_snapshots.agent_id = agents.id
        """
    )
    op.execute(
        """
        UPDATE conversations
        SET extra_metadata = jsonb_set(
            extra_metadata,
            '{agent_lab,targets}',
            COALESCE(
                (
                    SELECT jsonb_agg(
                        target.value || jsonb_build_object(
                            'tool_count',
                            (
                                SELECT COUNT(*)
                                FROM agent_tools
                                JOIN tools ON tools.name = agent_tools.tool_name
                                WHERE agent_tools.agent_id = target.value->>'agent_id'
                                  AND agent_tools.is_active = true
                                  AND tools.is_active = true
                            )
                        )
                        ORDER BY target.ordinality
                    )
                    FROM jsonb_array_elements(extra_metadata->'agent_lab'->'targets')
                        WITH ORDINALITY AS target(value, ordinality)
                ),
                '[]'::jsonb
            ),
            false
        )
        WHERE extra_metadata @> '{"agent_lab":{"record_type":"session"}}'::jsonb
          AND jsonb_typeof(extra_metadata->'agent_lab'->'targets') = 'array'
        """
    )
    op.execute(
        """
        UPDATE conversations AS conversation
        SET extra_metadata = jsonb_set(
            conversation.extra_metadata,
            '{agent_lab,target}',
            conversation.extra_metadata->'agent_lab'->'target' || jsonb_build_object(
                'tool_count',
                (
                    SELECT COUNT(*)
                    FROM agent_tools
                    JOIN tools ON tools.name = agent_tools.tool_name
                    WHERE agent_tools.agent_id = conversation.extra_metadata->'agent_lab'->'target'->>'agent_id'
                      AND agent_tools.is_active = true
                      AND tools.is_active = true
                )
            ),
            false
        )
        WHERE conversation.extra_metadata @> '{"agent_lab":{"record_type":"child"}}'::jsonb
          AND jsonb_typeof(conversation.extra_metadata->'agent_lab'->'target') = 'object'
        """
    )
