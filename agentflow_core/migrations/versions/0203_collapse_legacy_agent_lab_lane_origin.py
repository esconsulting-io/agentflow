"""Collapse legacy Agent Lab lane origins into the canonical Agent Lab origin.

Revision ID: 0203_collapse_legacy_agent_lab_lane_origin
Revises: 0202_separate_embedding_model_availability
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0203_collapse_legacy_agent_lab_lane_origin"
down_revision = "0202_separate_embedding_model_availability"
branch_labels = None
depends_on = None
backward_compatible = False


_AGENT_LAB_LANE_ORIGIN_TYPE = "agent_lab_lane"
_AGENT_LAB_METADATA_KEY = "agent_lab"
_AGENT_LAB_LANE_METADATA_KEY = "agent_lab_lane"
_AGENT_LAB_RECORD_TYPE_KEY = "record_type"
_AGENT_LAB_LANE_RECORD_TYPE = "lane"
_LEGACY_0113_MARKER = "_agentflow_0113_legacy_origin_type"

_ORIGIN_TYPES_WITH_AGENT_LAB = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
)


def _replace_origin_type_constraint() -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    origin_type = sa.column("origin_type")
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        sa.or_(origin_type.is_(None), origin_type.in_(_ORIGIN_TYPES_WITH_AGENT_LAB)),
    )


def upgrade() -> None:
    malformed_count = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT COUNT(*)
                FROM conversations
                WHERE (
                    origin_type = :legacy_origin_type
                    OR (
                        origin_type = 'agent_lab'
                        AND COALESCE(extra_metadata::jsonb, '{}'::jsonb) ? :legacy_lane_key
                    )
                )
                AND (
                    jsonb_typeof(COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :legacy_lane_key) <> 'object'
                    OR jsonb_typeof(
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :legacy_lane_key -> 'session_id'
                    ) <> 'string'
                    OR NULLIF(
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :legacy_lane_key ->> 'session_id',
                        ''
                    ) IS NULL
                    OR jsonb_typeof(
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :legacy_lane_key -> 'target'
                    ) <> 'object'
                )
                """
            ).bindparams(
                legacy_origin_type=_AGENT_LAB_LANE_ORIGIN_TYPE,
                legacy_lane_key=_AGENT_LAB_LANE_METADATA_KEY,
            )
        )
        .scalar_one()
    )
    if malformed_count:
        raise RuntimeError(
            f"Cannot canonicalize {malformed_count} malformed legacy Agent Lab lane conversation(s); "
            "repair their agent_lab_lane metadata before rerunning this migration."
        )

    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET origin_type = 'agent_lab',
                extra_metadata = (
                    (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                        - :legacy_lane_key
                        - :legacy_0113_marker
                    )
                    || jsonb_build_object(
                        :agent_lab_key,
                        (
                            COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :legacy_lane_key
                        )
                        || jsonb_build_object(
                            :record_type_key,
                            :lane_record_type,
                            'target',
                            (
                                COALESCE(
                                    COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                                        -> :legacy_lane_key -> 'target',
                                    '{}'::jsonb
                                ) - 'tool_count'
                            )
                        )
                    )
                )::json
            WHERE origin_type = :legacy_origin_type
               OR (
                    origin_type = 'agent_lab'
                    AND COALESCE(extra_metadata::jsonb, '{}'::jsonb) ? :legacy_lane_key
               )
            """
        ).bindparams(
            agent_lab_key=_AGENT_LAB_METADATA_KEY,
            lane_record_type=_AGENT_LAB_LANE_RECORD_TYPE,
            legacy_0113_marker=_LEGACY_0113_MARKER,
            legacy_lane_key=_AGENT_LAB_LANE_METADATA_KEY,
            legacy_origin_type=_AGENT_LAB_LANE_ORIGIN_TYPE,
            record_type_key=_AGENT_LAB_RECORD_TYPE_KEY,
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET extra_metadata = (
                COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                || jsonb_build_object(
                    :agent_lab_key,
                    (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :agent_lab_key
                    )
                    || jsonb_build_object(
                        :record_type_key,
                        COALESCE(
                            COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                                -> :agent_lab_key ->> :record_type_key,
                            'session'
                        ),
                        'targets',
                        COALESCE(
                            (
                                SELECT jsonb_agg(target - 'tool_count')
                                FROM jsonb_array_elements(
                                    COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                                        -> :agent_lab_key -> 'targets'
                                ) AS target(value)
                            ),
                            '[]'::jsonb
                        )
                    )
                )
            )::json
            WHERE origin_type = 'agent_lab'
              AND jsonb_typeof(COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :agent_lab_key) = 'object'
              AND jsonb_typeof(
                    COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> :agent_lab_key -> 'targets'
                  ) = 'array'
              AND (
                    NOT (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                            -> :agent_lab_key ? :record_type_key
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                            COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                                -> :agent_lab_key -> 'targets'
                        ) AS target(value)
                        WHERE value ? 'tool_count'
                    )
              )
            """
        ).bindparams(
            agent_lab_key=_AGENT_LAB_METADATA_KEY,
            record_type_key=_AGENT_LAB_RECORD_TYPE_KEY,
        )
    )
    _replace_origin_type_constraint()


def downgrade() -> None:
    raise RuntimeError(
        "0203_collapse_legacy_agent_lab_lane_origin cannot be downgraded because it rewrites legacy lane metadata "
        "into the canonical Agent Lab session schema"
    )
