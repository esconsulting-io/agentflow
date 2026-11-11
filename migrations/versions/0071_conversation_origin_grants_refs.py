"""Normalize conversation origins, access grants, and context refs.

Revision ID: 0071_conversation_origin_grants_refs
Revises: 0070_tenant_agent_display_names
Create Date: 2026-05-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0071_conversation_origin_grants_refs"
down_revision = "0070_tenant_agent_display_names"
branch_labels = None
depends_on = None
backward_compatible = False


_ORIGIN_TYPES = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
)

_MARKER_KINDS = (
    "pinned",
    "archived",
    "muted",
    "snoozed",
    "dismissed",
    "notification_level",
    "needs_reply",
    "needs_approval",
    "needs_review",
    "blocked",
    "scheduled",
    "failed",
    "cancelled",
    "in_progress",
    "complete",
)


def _json_to_jsonb(table: str, column: str) -> None:
    """Convert JSON-ish columns to JSONB while stripping escaped null bytes."""
    op.execute(
        sa.text(
            f"""
            ALTER TABLE {table}
            ALTER COLUMN {column} TYPE jsonb
            USING CASE
                WHEN {column} IS NULL OR {column}::text = 'null' THEN NULL
                ELSE replace({column}::text, chr(92) || 'u0000', '')::jsonb
            END
            """
        )
    )


def upgrade() -> None:
    op.drop_index("idx_conversations_user_unread", table_name="conversations")
    op.drop_index("ix_conversations_user_source_source_id", table_name="conversations")
    op.drop_index("idx_conversations_source_lookup", table_name="conversations")
    op.drop_index("idx_conversations_source", table_name="conversations")
    op.drop_index("idx_conversations_user_updated", table_name="conversations")
    op.drop_index("idx_conversations_user_id", table_name="conversations")

    op.alter_column("conversations", "user_id", new_column_name="owner_user_id")
    op.alter_column("conversations", "source", new_column_name="origin_type")
    op.alter_column("conversations", "source_id", new_column_name="origin_id")
    op.alter_column("conversations", "source_metadata", new_column_name="origin_metadata")

    _json_to_jsonb("conversations", "extra_metadata")
    _json_to_jsonb("conversations", "origin_metadata")
    _json_to_jsonb("conversation_parts", "enrichment_data")
    _json_to_jsonb("conversation_parts", "input_data")
    _json_to_jsonb("conversation_parts", "output_data")
    _json_to_jsonb("conversation_parts", "error_info")
    _json_to_jsonb("conversation_parts", "display_metadata")
    _json_to_jsonb("conversation_parts", "extra_metadata")

    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET origin_metadata = COALESCE(NULLIF(origin_metadata, 'null'::jsonb), '{}'::jsonb)
                || jsonb_strip_nulls(
                    jsonb_build_object(
                        'surface',
                            CASE
                                WHEN origin_type = 'playground' THEN 'playground'
                                WHEN origin_type = 'sidebar' THEN 'sidebar'
                                WHEN origin_type = 'day-at-a-glance' THEN 'day_at_a_glance'
                                ELSE NULL
                            END
                    )
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET origin_type = CASE
                WHEN origin_type IS NULL OR trim(origin_type) = '' THEN 'user_chat'
                WHEN origin_type = 'playground' THEN 'user_chat'
                WHEN origin_type = 'sidebar' THEN 'embedded_chat'
                WHEN origin_type = 'journey' THEN 'workflow_chat'
                WHEN origin_type = 'day-at-a-glance' THEN 'system_chat'
                WHEN origin_type = 'direct_tool' THEN 'direct_tool_chat'
                WHEN origin_type = 'direct_sub_agent' THEN 'direct_sub_agent_chat'
                WHEN origin_type IN (
                    'user_chat',
                    'embedded_chat',
                    'workflow_chat',
                    'system_chat',
                    'direct_tool_chat',
                    'direct_sub_agent_chat'
                ) THEN origin_type
                ELSE 'embedded_chat'
            END
            """
        )
    )
    op.create_index("idx_conversations_owner_user_id", "conversations", ["owner_user_id"])
    op.create_index("idx_conversations_owner_updated", "conversations", ["owner_user_id", "updated_at"])
    op.create_index("idx_conversations_origin_type", "conversations", ["origin_type"])
    op.create_index(
        "idx_conversations_origin_lookup",
        "conversations",
        ["origin_type", "origin_id"],
        postgresql_where=sa.text("origin_id IS NOT NULL"),
    )
    op.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT id, origin_id,
                    row_number() OVER (
                        PARTITION BY owner_user_id, origin_type, origin_id
                        ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST, id
                    ) AS rn
                FROM conversations
                WHERE owner_user_id IS NOT NULL AND origin_id IS NOT NULL
            )
            UPDATE conversations c
            SET origin_metadata = COALESCE(c.origin_metadata, '{}'::jsonb)
                    || jsonb_build_object('pre_normalized_origin_id', c.origin_id, 'origin_dedupe_rank', ranked.rn),
                origin_id = NULL
            FROM ranked
            WHERE c.id = ranked.id AND ranked.rn > 1
            """
        )
    )
    op.create_index(
        "ix_conversations_owner_origin_origin_id",
        "conversations",
        ["owner_user_id", "origin_type", "origin_id"],
        unique=True,
        postgresql_where=sa.text("origin_id IS NOT NULL"),
    )
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        f"origin_type IS NULL OR origin_type IN {tuple(_ORIGIN_TYPES)!r}",
    )

    op.create_table(
        "conversation_grants",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("grantee_type", sa.String(length=32), nullable=False),
        sa.Column("grantee_id", sa.String(length=255), nullable=False),
        sa.Column("access_level", sa.String(length=32), nullable=False),
        sa.Column("grant_source", sa.String(length=64), nullable=True),
        sa.Column("granted_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("grantee_type IN ('user', 'tenant')", name="check_conversation_grant_grantee_type"),
        sa.CheckConstraint(
            "access_level IN ('owner', 'editor', 'viewer')",
            name="check_conversation_grant_access_level",
        ),
        sa.CheckConstraint(
            "grantee_type != 'tenant' OR (grantee_id = '*' AND access_level = 'viewer')",
            name="check_conversation_grant_tenant_viewer",
        ),
        sa.CheckConstraint(
            "access_level != 'owner' OR (grantee_type = 'user' AND grant_source = 'owner')",
            name="check_conversation_grant_owner_source",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_conversation_grants_active_grantee",
        "conversation_grants",
        ["conversation_id", "grantee_type", "grantee_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "idx_conversation_grants_grantee",
        "conversation_grants",
        ["grantee_type", "grantee_id", "access_level"],
    )
    op.create_index("idx_conversation_grants_conversation", "conversation_grants", ["conversation_id"])

    op.create_table(
        "conversation_user_state",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("last_read_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_conversation_user_state_user",
        "conversation_user_state",
        ["conversation_id", "user_id"],
        unique=True,
    )
    op.create_index("idx_conversation_user_state_user_read", "conversation_user_state", ["user_id", "last_read_at"])

    op.execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_owner_' || md5(id || ':' || 'owner' || ':' || owner_user_id),
                id,
                'user',
                owner_user_id,
                'owner',
                'owner',
                owner_user_id,
                created_at,
                updated_at
            FROM conversations
            WHERE owner_user_id IS NOT NULL AND trim(owner_user_id) <> ''
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_trigger_' || md5(id || ':' || 'workflow_trigger' || ':' || triggered_user_id),
                id,
                'user',
                triggered_user_id,
                'viewer',
                'workflow_trigger',
                owner_user_id,
                created_at,
                updated_at
            FROM (
                SELECT
                    id,
                    owner_user_id,
                    NULLIF(trim(extra_metadata->>'triggered_by_user_id'), '') AS triggered_user_id,
                    created_at,
                    updated_at
                FROM conversations
                WHERE extra_metadata ? 'triggered_by_user_id'
            ) c
            WHERE triggered_user_id IS NOT NULL
              AND triggered_user_id IS DISTINCT FROM owner_user_id
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO conversation_user_state (
                id, conversation_id, user_id, last_read_at, created_at, updated_at
            )
            SELECT
                'cus_' || md5(id || ':' || 'read' || ':' || owner_user_id),
                id,
                owner_user_id,
                last_read_at,
                created_at,
                updated_at
            FROM conversations
            WHERE owner_user_id IS NOT NULL
              AND trim(owner_user_id) <> ''
              AND last_read_at IS NOT NULL
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO conversation_user_state (
                id, conversation_id, user_id, last_read_at, created_at, updated_at
            )
            SELECT
                'cus_' || md5(conversation_id || ':' || 'read' || ':' || user_id),
                conversation_id,
                user_id,
                updated_at,
                created_at,
                updated_at
            FROM conversation_markers
            WHERE kind = 'read_cursor'
              AND user_id IS NOT NULL
              AND trim(user_id) <> ''
            ON CONFLICT (conversation_id, user_id) DO UPDATE
            SET last_read_at = GREATEST(conversation_user_state.last_read_at, EXCLUDED.last_read_at),
                updated_at = GREATEST(conversation_user_state.updated_at, EXCLUDED.updated_at)
            """
        )
    )
    op.create_table(
        "conversation_context_refs",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("ref_system", sa.String(length=64), nullable=False),
        sa.Column("ref_type", sa.String(length=64), nullable=False),
        sa.Column("ref_id", sa.String(length=255), nullable=False),
        sa.Column("relationship", sa.String(length=64), nullable=False, server_default="related"),
        sa.Column("label", sa.String(length=255), nullable=True),
        sa.Column("extra_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_conversation_context_refs_ref",
        "conversation_context_refs",
        ["conversation_id", "ref_system", "ref_type", "ref_id", "relationship"],
        unique=True,
    )
    op.create_index(
        "idx_conversation_context_refs_lookup",
        "conversation_context_refs",
        ["ref_system", "ref_type", "ref_id"],
    )
    op.create_index("idx_conversation_context_refs_conversation", "conversation_context_refs", ["conversation_id"])
    op.execute(
        sa.text(
            """
            INSERT INTO conversation_context_refs (
                id, conversation_id, ref_system, ref_type, ref_id, relationship, label, extra_metadata,
                created_at, updated_at
            )
            SELECT
                'ccr_' || md5(
                    id
                    || ':' || 'syncly' || ':'
                    || COALESCE(
                        origin_metadata->>'record_type',
                        origin_metadata->>'primary_object_kind',
                        extra_metadata->>'record_type',
                        extra_metadata->>'primary_object_kind',
                        extra_metadata->>'object_type'
                    )
                    || ':'
                    || COALESCE(
                        origin_metadata->>'record_id',
                        origin_metadata->>'primary_object_id',
                        extra_metadata->>'record_id',
                        extra_metadata->>'primary_object_id',
                        extra_metadata->>'object_id'
                    )
                    || ':' || 'primary'
                ),
                id,
                'syncly',
                COALESCE(
                    origin_metadata->>'record_type',
                    origin_metadata->>'primary_object_kind',
                    extra_metadata->>'record_type',
                    extra_metadata->>'primary_object_kind',
                    extra_metadata->>'object_type'
                ),
                COALESCE(
                    origin_metadata->>'record_id',
                    origin_metadata->>'primary_object_id',
                    extra_metadata->>'record_id',
                    extra_metadata->>'primary_object_id',
                    extra_metadata->>'object_id'
                ),
                'primary',
                COALESCE(
                    origin_metadata->>'record_name',
                    origin_metadata->>'primary_object_name',
                    extra_metadata->>'record_name',
                    extra_metadata->>'primary_object_name',
                    extra_metadata->>'object_name'
                ),
                jsonb_strip_nulls(
                    jsonb_build_object(
                        'account_id',
                            COALESCE(
                                origin_metadata->>'account_id',
                                origin_metadata->>'primary_object_account_id',
                                extra_metadata->>'account_id',
                                extra_metadata->>'primary_object_account_id'
                            ),
                        'account_name',
                            COALESCE(
                                origin_metadata->>'account_name',
                                origin_metadata->>'primary_object_account_name',
                                extra_metadata->>'account_name',
                                extra_metadata->>'primary_object_account_name'
                            )
                    )
                ),
                created_at,
                updated_at
            FROM conversations
            WHERE COALESCE(
                    origin_metadata->>'record_type',
                    origin_metadata->>'primary_object_kind',
                    extra_metadata->>'record_type',
                    extra_metadata->>'primary_object_kind',
                    extra_metadata->>'object_type'
                ) IS NOT NULL
              AND COALESCE(
                    origin_metadata->>'record_id',
                    origin_metadata->>'primary_object_id',
                    extra_metadata->>'record_id',
                    extra_metadata->>'primary_object_id',
                    extra_metadata->>'object_id'
                ) IS NOT NULL
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH account_refs AS (
                SELECT
                    id,
                    COALESCE(
                        origin_metadata->>'account_id',
                        origin_metadata->>'primary_object_account_id',
                        extra_metadata->>'account_id',
                        extra_metadata->>'primary_object_account_id'
                    ) AS account_id,
                    COALESCE(
                        origin_metadata->>'account_name',
                        origin_metadata->>'primary_object_account_name',
                        extra_metadata->>'account_name',
                        extra_metadata->>'primary_object_account_name'
                    ) AS account_name,
                    COALESCE(
                        origin_metadata->>'record_type',
                        origin_metadata->>'primary_object_kind',
                        extra_metadata->>'record_type',
                        extra_metadata->>'primary_object_kind',
                        extra_metadata->>'object_type'
                    ) AS primary_type,
                    COALESCE(
                        origin_metadata->>'record_id',
                        origin_metadata->>'primary_object_id',
                        extra_metadata->>'record_id',
                        extra_metadata->>'primary_object_id',
                        extra_metadata->>'object_id'
                    ) AS primary_id,
                    created_at,
                    updated_at
                FROM conversations
                WHERE origin_type = 'workflow_chat'
            )
            INSERT INTO conversation_context_refs (
                id, conversation_id, ref_system, ref_type, ref_id, relationship, label,
                created_at, updated_at
            )
            SELECT
                'ccr_' || md5(id || ':' || 'syncly' || ':' || 'account' || ':' || account_id || ':' || 'account'),
                id,
                'syncly',
                'account',
                account_id,
                'account',
                account_name,
                created_at,
                updated_at
            FROM account_refs
            WHERE account_id IS NOT NULL
              AND (primary_type IS DISTINCT FROM 'account' OR primary_id IS DISTINCT FROM account_id)
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH journey_refs AS (
                SELECT
                    id,
                    COALESCE(
                        origin_metadata->>'journey_uuid',
                        extra_metadata->>'journey_uuid',
                        extra_metadata->>'playbook_uuid',
                        extra_metadata->>'playbookUuid',
                        extra_metadata->'source_ref'->>'playbookUuid'
                    ) AS journey_uuid,
                    COALESCE(
                        origin_metadata->>'journey_name',
                        extra_metadata->>'journey_name',
                        extra_metadata->>'playbook_name'
                    ) AS journey_name,
                    created_at,
                    updated_at
                FROM conversations
                WHERE origin_type = 'workflow_chat'
            )
            INSERT INTO conversation_context_refs (
                id, conversation_id, ref_system, ref_type, ref_id, relationship, label,
                created_at, updated_at
            )
            SELECT
                'ccr_' || md5(id || ':' || 'syncly' || ':' || 'journey' || ':' || journey_uuid || ':' || 'workflow'),
                id,
                'syncly',
                'journey',
                journey_uuid,
                'workflow',
                journey_name,
                created_at,
                updated_at
            FROM journey_refs
            WHERE journey_uuid IS NOT NULL
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            WITH instance_refs AS (
                SELECT
                    id,
                    COALESCE(
                        origin_metadata->>'instance_uuid',
                        extra_metadata->>'instance_uuid',
                        origin_id,
                        origin_metadata->>'pre_normalized_origin_id'
                    ) AS instance_uuid,
                    COALESCE(
                        origin_metadata->>'journey_name',
                        extra_metadata->>'journey_name',
                        extra_metadata->>'playbook_name'
                    ) AS journey_name,
                    created_at,
                    updated_at
                FROM conversations
                WHERE origin_type = 'workflow_chat'
            )
            INSERT INTO conversation_context_refs (
                id, conversation_id, ref_system, ref_type, ref_id, relationship, label,
                created_at, updated_at
            )
            SELECT
                'ccr_' || md5(
                    id
                    || ':' || 'syncly' || ':'
                    || 'journey_instance'
                    || ':' || instance_uuid
                    || ':' || 'workflow_instance'
                ),
                id,
                'syncly',
                'journey_instance',
                instance_uuid,
                'workflow_instance',
                journey_name,
                created_at,
                updated_at
            FROM instance_refs
            WHERE instance_uuid IS NOT NULL
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET origin_metadata = NULLIF(
                COALESCE(origin_metadata, '{}'::jsonb)
                - 'surface'
                - 'entrypoint'
                - 'journey_uuid'
                - 'journey_name'
                - 'journey_version'
                - 'instance_uuid'
                - 'node_key'
                - 'node_label'
                - 'correlation_id'
                - 'trigger_type'
                - 'entry_trigger_id'
                - 'conversation_type'
                - 'record_type'
                - 'record_id'
                - 'record_name'
                - 'account_id'
                - 'account_name'
                - 'primary_object_kind'
                - 'primary_object_id'
                - 'primary_object_name'
                - 'primary_object_account_id'
                - 'primary_object_account_name',
                '{}'::jsonb
            )
            WHERE origin_type = 'workflow_chat'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET extra_metadata = NULLIF(
                COALESCE(extra_metadata, '{}'::jsonb)
                - 'journey_uuid'
                - 'journey_name'
                - 'journey_version'
                - 'instance_uuid'
                - 'node_key'
                - 'node_label'
                - 'correlation_id'
                - 'trigger_type'
                - 'entry_trigger_id'
                - 'conversation_type'
                - 'record_type'
                - 'record_id'
                - 'record_name'
                - 'object_type'
                - 'object_id'
                - 'object_name'
                - 'account_id'
                - 'account_name'
                - 'primary_object_kind'
                - 'primary_object_id'
                - 'primary_object_name'
                - 'primary_object_account_id'
                - 'primary_object_account_name',
                '{}'::jsonb
            )
            WHERE origin_type = 'workflow_chat'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET extra_metadata = NULLIF(
                COALESCE(extra_metadata, '{}'::jsonb)
                - 'source'
                - 'source_id'
                - 'source_metadata'
                - 'source_ref'
                - 'triggered_by_user_id'
                - 'playbook_uuid'
                - 'playbookUuid'
                - 'playbook_name'
                - 'workflow_type',
                '{}'::jsonb
            )
            """
        )
    )

    op.drop_column("conversations", "agent_config")
    op.drop_column("conversations", "last_read_at")

    op.execute(sa.text("DELETE FROM conversation_markers WHERE kind = 'read_cursor'"))
    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_kind",
        "conversation_markers",
        f"kind IN {tuple(_MARKER_KINDS)!r}",
    )


def downgrade() -> None:
    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_kind",
        "conversation_markers",
        f"kind IN {('read_cursor', *_MARKER_KINDS)!r}",
    )

    op.add_column("conversations", sa.Column("last_read_at", sa.DateTime(), nullable=True))
    op.add_column("conversations", sa.Column("agent_config", sa.JSON(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE conversations c
            SET last_read_at = s.last_read_at
            FROM conversation_user_state s
            WHERE s.conversation_id = c.id
              AND s.user_id = c.owner_user_id
            """
        )
    )

    op.drop_index("idx_conversation_context_refs_conversation", table_name="conversation_context_refs")
    op.drop_index("idx_conversation_context_refs_lookup", table_name="conversation_context_refs")
    op.drop_index("uq_conversation_context_refs_ref", table_name="conversation_context_refs")
    op.drop_table("conversation_context_refs")

    op.drop_index("idx_conversation_user_state_user_read", table_name="conversation_user_state")
    op.drop_index("uq_conversation_user_state_user", table_name="conversation_user_state")
    op.drop_table("conversation_user_state")

    op.drop_index("idx_conversation_grants_conversation", table_name="conversation_grants")
    op.drop_index("idx_conversation_grants_grantee", table_name="conversation_grants")
    op.drop_index("uq_conversation_grants_active_grantee", table_name="conversation_grants")
    op.drop_table("conversation_grants")

    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check")
    op.drop_index("ix_conversations_owner_origin_origin_id", table_name="conversations")
    op.drop_index("idx_conversations_origin_lookup", table_name="conversations")
    op.drop_index("idx_conversations_origin_type", table_name="conversations")
    op.drop_index("idx_conversations_owner_updated", table_name="conversations")
    op.drop_index("idx_conversations_owner_user_id", table_name="conversations")

    op.alter_column("conversations", "origin_metadata", new_column_name="source_metadata")
    op.alter_column("conversations", "origin_id", new_column_name="source_id")
    op.alter_column("conversations", "origin_type", new_column_name="source")
    op.alter_column("conversations", "owner_user_id", new_column_name="user_id")

    op.create_index("idx_conversations_user_id", "conversations", ["user_id"])
    op.create_index("idx_conversations_user_updated", "conversations", ["user_id", "updated_at"])
    op.create_index("idx_conversations_source", "conversations", ["source"])
    op.create_index(
        "idx_conversations_source_lookup",
        "conversations",
        ["source", "source_id"],
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "ix_conversations_user_source_source_id",
        "conversations",
        ["user_id", "source", "source_id"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "idx_conversations_user_unread",
        "conversations",
        ["user_id", "last_read_at"],
        postgresql_where=sa.text("is_active = true"),
    )
