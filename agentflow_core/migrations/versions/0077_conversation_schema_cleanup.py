"""Clean up conversation sequence, run, marker, and metadata contracts.

Revision ID: 0077_conversation_schema_cleanup
Revises: 0076_agent_verbosity_defaults
Create Date: 2026-05-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0077_conversation_schema_cleanup"
down_revision = "0076_agent_verbosity_defaults"
branch_labels = None
depends_on = None
backward_compatible = False


_JSONB_OBJECT_DEFAULT = sa.text("'{}'::jsonb")

_MARKER_KIND_CHECK = "kind IN ('needs_approval', 'needs_reply', 'needs_review')"
_MARKER_SOURCE_TYPE_CHECK = "source_type IS NULL OR source_type IN ('approval_request', 'question_request', 'artifact')"
_RETIRED_MARKER_KINDS = (
    "read_cursor",
    "pinned",
    "archived",
    "muted",
    "snoozed",
    "dismissed",
    "notification_level",
    "blocked",
    "scheduled",
    "failed",
    "cancelled",
    "in_progress",
    "complete",
)
_OLD_MARKER_KIND_CHECK = (
    "kind IN ("
    "'read_cursor', "
    "'pinned', "
    "'archived', "
    "'muted', "
    "'snoozed', "
    "'dismissed', "
    "'notification_level', "
    "'needs_reply', "
    "'needs_approval', "
    "'needs_review', "
    "'blocked', "
    "'scheduled', "
    "'failed', "
    "'cancelled', "
    "'in_progress', "
    "'complete'"
    ")"
)

_PART_TYPE_CHECK = (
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
_OLD_PART_TYPE_CHECK = (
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


def _require_unique_conversation_seq() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM conversation_parts
                    GROUP BY conversation_id, seq
                    HAVING count(*) > 1
                ) THEN
                    RAISE EXCEPTION
                        'Cannot make conversation_parts(conversation_id, seq) unique while duplicate seq rows exist';
                END IF;
            END $$;
            """
        )
    )


def _repair_duplicate_conversation_part_seq() -> None:
    op.execute(
        sa.text(
            """
            WITH affected_conversations AS (
                SELECT conversation_id
                FROM conversation_parts
                GROUP BY conversation_id, seq
                HAVING count(*) > 1
            ),
            renumbered AS (
                SELECT
                    p.id,
                    (
                        min(p.seq) OVER (PARTITION BY p.conversation_id)
                        + row_number() OVER (
                            PARTITION BY p.conversation_id
                            ORDER BY
                                p.seq,
                                CASE
                                    WHEN p.part_type = 'user' THEN 0
                                    WHEN p.part_type = 'tool_request' THEN 10
                                    WHEN p.part_type = 'sub_agent_request' THEN 10
                                    WHEN p.part_type = 'tool_response' THEN 20
                                    WHEN p.part_type = 'sub_agent_response' THEN 20
                                    WHEN p.part_type = 'agent_reasoning' THEN 30
                                    WHEN p.part_type = 'agent_text' THEN 40
                                    WHEN p.part_type = 'system_event' THEN 50
                                    ELSE 90
                                END,
                                p.started_at NULLS LAST,
                                p.completed_at NULLS LAST,
                                p.id
                        )
                        - 1
                    )::integer AS repaired_seq
                FROM conversation_parts AS p
                JOIN affected_conversations AS affected
                  ON affected.conversation_id = p.conversation_id
            )
            UPDATE conversation_parts AS p
            SET seq = renumbered.repaired_seq
            FROM renumbered
            WHERE p.id = renumbered.id
              AND p.seq IS DISTINCT FROM renumbered.repaired_seq
            """
        )
    )


def _sync_next_conversation_part_seq() -> None:
    op.execute(
        sa.text(
            """
            UPDATE conversations AS c
            SET next_conversation_part_seq = GREATEST(c.next_conversation_part_seq, parts.max_seq + 1)
            FROM (
                SELECT conversation_id, max(seq) AS max_seq
                FROM conversation_parts
                GROUP BY conversation_id
            ) AS parts
            WHERE c.id = parts.conversation_id
              AND c.next_conversation_part_seq < parts.max_seq + 1
            """
        )
    )


def _require_jsonb_object_bag(table: str, column: str, constraint_name: str) -> None:
    op.execute(
        sa.text(
            f"""
            DO $$
            DECLARE
                invalid_count integer;
            BEGIN
                SELECT count(*) INTO invalid_count
                FROM {table}
                WHERE {column} IS NOT NULL
                  AND jsonb_typeof({column}) NOT IN ('object', 'null');

                IF invalid_count > 0 THEN
                    RAISE EXCEPTION
                        'Cannot make {table}.{column} a non-null JSON object bag: % rows contain non-object JSONB',
                        invalid_count;
                END IF;
            END $$;
            """
        )
    )
    op.execute(
        sa.text(
            f"""
            UPDATE {table}
            SET {column} = '{{}}'::jsonb
            WHERE {column} IS NULL OR jsonb_typeof({column}) = 'null'
            """
        )
    )
    op.alter_column(
        table,
        column,
        existing_type=postgresql.JSONB(),
        nullable=False,
        server_default=_JSONB_OBJECT_DEFAULT,
    )
    op.create_check_constraint(
        constraint_name,
        table,
        f"jsonb_typeof({column}) = 'object'",
    )


def _require_supported_marker_kinds() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                invalid_kinds text[];
            BEGIN
                SELECT array_agg(DISTINCT kind ORDER BY kind) INTO invalid_kinds
                FROM conversation_markers
                WHERE kind NOT IN ('needs_approval', 'needs_reply', 'needs_review');

                IF invalid_kinds IS NOT NULL THEN
                    RAISE EXCEPTION
                        'Cannot narrow conversation_markers.kind while unsupported marker kinds exist: %',
                        invalid_kinds;
                END IF;
            END $$;
            """
        )
    )


def _delete_retired_conversation_markers() -> None:
    retired_markers = ", ".join(f"'{kind}'" for kind in _RETIRED_MARKER_KINDS)
    op.execute(
        sa.text(
            f"""
            DELETE FROM conversation_markers
            WHERE kind IN ({retired_markers})
            """
        )
    )


def upgrade() -> None:
    op.alter_column(
        "conversations",
        "next_seq",
        new_column_name="next_conversation_part_seq",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
    )

    _require_jsonb_object_bag("conversations", "extra_metadata", "check_conversations_extra_metadata_object")
    _require_jsonb_object_bag(
        "conversation_parts",
        "display_metadata",
        "check_conversation_parts_display_metadata_object",
    )
    _require_jsonb_object_bag(
        "conversation_parts",
        "extra_metadata",
        "check_conversation_parts_extra_metadata_object",
    )
    _require_jsonb_object_bag(
        "conversation_context_refs",
        "extra_metadata",
        "check_conversation_context_refs_extra_metadata_object",
    )
    _require_jsonb_object_bag(
        "conversation_runs",
        "extra_metadata",
        "check_conversation_runs_extra_metadata_object",
    )
    _require_jsonb_object_bag("conversation_markers", "value", "check_conversation_markers_value_object")

    _delete_retired_conversation_markers()
    _require_supported_marker_kinds()
    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint("check_conversation_marker_kind", "conversation_markers", _MARKER_KIND_CHECK)
    op.create_check_constraint(
        "check_conversation_marker_source_type",
        "conversation_markers",
        _MARKER_SOURCE_TYPE_CHECK,
    )

    op.drop_column("conversation_runs", "last_heartbeat_at")

    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET part_type = 'system_event'
            WHERE part_type IN ('system', 'system_context')
            """
        )
    )
    op.create_check_constraint("check_part_type", "conversation_parts", _PART_TYPE_CHECK)

    _repair_duplicate_conversation_part_seq()
    _sync_next_conversation_part_seq()
    _require_unique_conversation_seq()
    op.drop_index("idx_cp_conversation_seq", table_name="conversation_parts")
    op.create_index("idx_cp_conversation_seq", "conversation_parts", ["conversation_id", "seq"], unique=True)


def downgrade() -> None:
    op.drop_index("idx_cp_conversation_seq", table_name="conversation_parts")
    op.create_index("idx_cp_conversation_seq", "conversation_parts", ["conversation_id", "seq"])

    op.drop_constraint("check_part_type", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_type", "conversation_parts", _OLD_PART_TYPE_CHECK)

    op.add_column("conversation_runs", sa.Column("last_heartbeat_at", sa.DateTime(), nullable=True))

    op.drop_constraint("check_conversation_marker_source_type", "conversation_markers", type_="check")
    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint("check_conversation_marker_kind", "conversation_markers", _OLD_MARKER_KIND_CHECK)

    for table, constraint_name in (
        ("conversation_markers", "check_conversation_markers_value_object"),
        ("conversation_runs", "check_conversation_runs_extra_metadata_object"),
        ("conversation_context_refs", "check_conversation_context_refs_extra_metadata_object"),
        ("conversation_parts", "check_conversation_parts_extra_metadata_object"),
        ("conversation_parts", "check_conversation_parts_display_metadata_object"),
        ("conversations", "check_conversations_extra_metadata_object"),
    ):
        op.drop_constraint(constraint_name, table, type_="check")

    op.alter_column(
        "conversation_markers",
        "value",
        existing_type=postgresql.JSONB(),
        nullable=False,
        server_default=None,
    )

    for table, column in (
        ("conversations", "extra_metadata"),
        ("conversation_parts", "display_metadata"),
        ("conversation_parts", "extra_metadata"),
        ("conversation_context_refs", "extra_metadata"),
    ):
        op.alter_column(table, column, existing_type=postgresql.JSONB(), nullable=True, server_default=None)
    op.alter_column(
        "conversation_runs",
        "extra_metadata",
        existing_type=postgresql.JSONB(),
        nullable=False,
        server_default=None,
    )

    op.alter_column(
        "conversations",
        "next_conversation_part_seq",
        new_column_name="next_seq",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
    )
