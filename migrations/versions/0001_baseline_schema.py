"""Baseline schema (squashed)

Revision ID: 0001_baseline_schema
Revises:
Create Date: 2026-02-09

This is a squashed baseline migration for AgentFlow's DB-per-tenant architecture.
It creates the complete schema required by the current codebase.

Key choices:
- No tenant_id columns inside tenant DBs
- Remove redundant agents.knowledge_bases (use agent_kbs junction table)
- Remove unused llm_configurations.rate_limits
- Remove redundant batch_jobs.tenant_id
- Create artifacts table (previously referenced but not created in the old chain)

"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_baseline_schema"
down_revision = None
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # -------------------------------------------------------------------------
    # Extensions required by the schema
    # -------------------------------------------------------------------------
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    # gen_random_uuid() used by some UUID server defaults
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # -------------------------------------------------------------------------
    # Core tables
    # -------------------------------------------------------------------------
    op.create_table(
        "agents",
        sa.Column("agent_id", sa.String(255), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("icon", sa.String(100)),
        sa.Column("icon_type", sa.String(50), nullable=False, server_default="heroicon"),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("is_system_agent", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("tool_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sub_agent_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_config", sa.JSON()),
        sa.Column("system_prompt", sa.Text()),
        sa.Column("custom_instructions", sa.Text()),
        sa.Column("additional_context", sa.JSON()),
        sa.Column("max_turns", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("enable_planning", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enable_reflection", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("max_reflection_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("max_conversation_messages", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("target_conversation_messages", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("extra_metadata", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("idx_agents_name", "agents", ["name"])
    op.create_index("idx_agents_is_active", "agents", ["is_active"])
    op.create_index("idx_agents_created_at", "agents", ["created_at"])
    op.create_index("idx_agents_icon_type", "agents", ["icon_type"])
    op.create_index("idx_agents_enable_planning", "agents", ["enable_planning"])
    op.create_index("idx_agents_enable_reflection", "agents", ["enable_reflection"])
    op.create_index("idx_agents_system_agent", "agents", ["is_system_agent"])
    op.create_index("idx_agents_created_by", "agents", ["created_by_user_id"])

    op.create_table(
        "conversations",
        sa.Column("conversation_id", sa.String(255), primary_key=True),
        sa.Column("user_id", sa.String(255), nullable=True),
        sa.Column("title", sa.String(500)),
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("agent_config", sa.JSON()),
        sa.Column("extra_metadata", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("idx_conversations_agent_id", "conversations", ["agent_id"])
    op.create_index("idx_conversations_created_at", "conversations", ["created_at"])
    op.create_index("idx_conversations_is_active", "conversations", ["is_active"])
    op.create_index("idx_conversations_user_id", "conversations", ["user_id"])
    op.create_index("idx_conversations_user_updated", "conversations", ["user_id", "updated_at"])

    op.create_table(
        "conversation_parts",
        sa.Column("part_id", sa.String(255), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("part_type", sa.String(50), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text()),
        sa.Column("enrichment_data", sa.JSON()),
        sa.Column("call_id", sa.String(255)),
        sa.Column("parent_call_id", sa.String(255)),
        sa.Column("root_call_id", sa.String(255)),
        sa.Column("tool_name", sa.String(255)),
        sa.Column("input_data", sa.JSON()),
        sa.Column("output_data", sa.JSON()),
        sa.Column("error_info", sa.JSON()),
        sa.Column("status", sa.String(50)),
        sa.Column("started_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("display_metadata", sa.JSON()),
        sa.Column("extra_metadata", sa.JSON()),
        sa.CheckConstraint(
            "part_type IN ('user', 'system', 'agent', 'tool', 'sub_agent')",
            name="check_part_type",
        ),
        sa.CheckConstraint(
            "status IS NULL OR status IN ('running', 'completed', 'failed', 'cancelled')",
            name="check_part_status",
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="check_part_duration_positive",
        ),
    )
    op.create_index("idx_cp_conversation_id", "conversation_parts", ["conversation_id"])
    op.create_index("idx_cp_conversation_seq", "conversation_parts", ["conversation_id", "seq"])
    op.create_index("idx_cp_parent_call_id", "conversation_parts", ["parent_call_id"])
    op.create_index("idx_cp_root_call_id", "conversation_parts", ["root_call_id"])
    op.create_index("idx_cp_call_id", "conversation_parts", ["call_id"])
    op.create_index("idx_cp_part_type", "conversation_parts", ["part_type"])
    op.create_index("idx_cp_tool_name", "conversation_parts", ["tool_name"])
    op.create_index("idx_cp_status", "conversation_parts", ["status"])
    op.create_index("idx_cp_started_at", "conversation_parts", ["started_at"])
    op.create_index(
        "idx_cp_conversation_tool_type",
        "conversation_parts",
        ["conversation_id", "tool_name", "part_type"],
    )

    op.create_table(
        "attachments",
        sa.Column("attachment_id", sa.String(255), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.conversation_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "part_id",
            sa.String(255),
            sa.ForeignKey("conversation_parts.part_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("filename", sa.String(500), nullable=False),
        sa.Column("file_type", sa.String(50), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(255)),
        sa.Column("file_path", sa.String(1000), nullable=False),
        sa.Column("extra_metadata", sa.JSON()),
        sa.Column("uploaded_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("file_size >= 0", name="check_file_size_positive"),
    )
    op.create_index("idx_attachments_conversation_id", "attachments", ["conversation_id"])
    op.create_index("idx_attachments_part_id", "attachments", ["part_id"])
    op.create_index("idx_attachments_file_type", "attachments", ["file_type"])
    op.create_index("idx_attachments_uploaded_at", "attachments", ["uploaded_at"])

    op.create_table(
        "artifacts",
        sa.Column("artifact_id", sa.String(36), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("artifact_type", sa.String(50), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("state", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_by_part_id", sa.String(255)),
        sa.Column("updated_by_part_id", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_artifacts_conversation", "artifacts", ["conversation_id"])
    op.create_index("idx_artifacts_type", "artifacts", ["artifact_type"])
    op.create_index("idx_artifacts_created_at", "artifacts", ["created_at"])

    op.create_table(
        "execution_metrics",
        sa.Column("metric_id", sa.String(255), primary_key=True),
        sa.Column("call_id", sa.String(255), nullable=False),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("execution_type", sa.String(50), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_cost", sa.Float(), nullable=False, server_default="0"),
        sa.Column("llm_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("models_used", sa.JSON()),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("success", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("error_type", sa.String(255)),
        sa.Column("error_message", sa.Text()),
        sa.Column("custom_metrics", sa.JSON()),
        sa.Column("timestamp", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("total_tokens >= 0", name="check_total_tokens_positive"),
        sa.CheckConstraint("input_tokens >= 0", name="check_input_tokens_positive"),
        sa.CheckConstraint("output_tokens >= 0", name="check_output_tokens_positive"),
        sa.CheckConstraint("total_cost >= 0", name="check_total_cost_positive"),
        sa.CheckConstraint("llm_calls >= 0", name="check_llm_calls_positive"),
        sa.CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="check_metric_duration_positive"),
    )
    op.create_index("idx_execution_metrics_conversation_id", "execution_metrics", ["conversation_id"])
    op.create_index("idx_execution_metrics_call_id", "execution_metrics", ["call_id"])
    op.create_index("idx_execution_metrics_execution_type", "execution_metrics", ["execution_type"])
    op.create_index("idx_execution_metrics_timestamp", "execution_metrics", ["timestamp"])
    op.create_index("idx_execution_metrics_success", "execution_metrics", ["success"])

    # -------------------------------------------------------------------------
    # Tools + relationships
    # -------------------------------------------------------------------------
    op.create_table(
        "tools",
        sa.Column("tool_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("function_code", sa.Text(), nullable=True),
        sa.Column("configuration", postgresql.JSONB(), nullable=True),
        sa.Column("is_system_tool", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("tool_type", sa.String(50), nullable=False, server_default="custom"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("extra_metadata", postgresql.JSONB(), nullable=True),
        sa.UniqueConstraint("name", name="uq_tools_name"),
    )
    op.create_index("idx_tools_name_unique", "tools", ["name"], unique=True)
    op.create_index("idx_tools_system_tool", "tools", ["is_system_tool"])
    op.create_index("idx_tools_is_active", "tools", ["is_active"])
    op.create_index("idx_tools_tool_type", "tools", ["tool_type"])
    op.create_index("idx_tools_created_by_user", "tools", ["created_by_user_id"])

    op.create_table(
        "agent_subagents",
        sa.Column(
            "parent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "child_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("parent_id != child_id", name="no_self_reference"),
    )
    op.create_index("idx_agent_subagents_parent", "agent_subagents", ["parent_id"])
    op.create_index("idx_agent_subagents_child", "agent_subagents", ["child_id"])
    op.create_index("idx_agent_subagents_active", "agent_subagents", ["parent_id", "is_active"])

    op.create_table(
        "agent_tools",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tool_name", sa.String(255), primary_key=True),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_agent_tools_agent", "agent_tools", ["agent_id"])
    op.create_index("idx_agent_tools_active", "agent_tools", ["is_active"])

    # -------------------------------------------------------------------------
    # Knowledge bases
    # -------------------------------------------------------------------------
    op.create_table(
        "knowledge_bases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("config", postgresql.JSONB(), nullable=False),
        sa.Column("s3_bucket", sa.String(255), nullable=True),
        sa.Column("s3_prefix", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("extra_metadata", postgresql.JSONB(), nullable=True),
        sa.UniqueConstraint("name", name="uq_knowledge_bases_name"),
    )
    op.create_index("idx_knowledge_bases_name", "knowledge_bases", ["name"], unique=True)
    op.create_index("idx_knowledge_bases_is_active", "knowledge_bases", ["is_active"])
    op.create_index("idx_knowledge_bases_created_at", "knowledge_bases", ["created_at"])
    op.create_index("idx_knowledge_bases_public", "knowledge_bases", ["is_public"])
    op.create_index("idx_knowledge_bases_created_by", "knowledge_bases", ["created_by_user_id"])

    # kb_documents uses pgvector type + generated tsvector column; use raw SQL for fidelity.
    op.execute(
        sa.text(
            """
            CREATE TABLE kb_documents (
                id TEXT PRIMARY KEY,
                kb_id UUID NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
                document_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                chunk_metadata JSONB,
                source_file TEXT NOT NULL,
                s3_key TEXT,
                file_hash TEXT,
                file_modified_at TIMESTAMPTZ,
                s3_etag TEXT,
                embedding VECTOR(384),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                content_tsvector TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
                CONSTRAINT uq_kb_document_chunk UNIQUE (kb_id, document_id, chunk_index)
            );
            """
        )
    )
    op.execute(sa.text("CREATE INDEX idx_kb_documents_kb_id ON kb_documents (kb_id)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_document_id ON kb_documents (document_id)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_kb_chunk ON kb_documents (kb_id, chunk_index)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_file_hash ON kb_documents (file_hash)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_s3_key ON kb_documents (s3_key)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_fts ON kb_documents USING GIN(content_tsvector)"))
    op.execute(sa.text("CREATE INDEX idx_kb_documents_meta ON kb_documents USING GIN(chunk_metadata)"))

    op.create_table(
        "agent_kbs",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "kb_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_agent_kbs_agent", "agent_kbs", ["agent_id"])
    op.create_index("idx_agent_kbs_kb", "agent_kbs", ["kb_id"])
    op.create_index("idx_agent_kbs_active", "agent_kbs", ["is_active"])

    # -------------------------------------------------------------------------
    # Settings + prompt configs
    # -------------------------------------------------------------------------
    op.create_table(
        "user_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_user_settings_user_id"),
    )
    op.create_index("idx_user_settings_user_id", "user_settings", ["user_id"], unique=True)

    # -------------------------------------------------------------------------
    # LLM configurations (tenant-scoped by database)
    # -------------------------------------------------------------------------
    op.create_table(
        "llm_configurations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uuid", sa.String(36), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("key_source", sa.String(50), nullable=False, server_default="syncly"),
        sa.Column("model_preferences", postgresql.JSONB(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_user_id", sa.String(255), nullable=False),
        sa.Column("updated_by_user_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("uuid", name="uq_llm_configurations_uuid"),
        sa.CheckConstraint(
            "provider IN ('openai', 'anthropic', 'google', 'xai', 'bedrock', 'openrouter')",
            name="check_llm_provider",
        ),
        sa.CheckConstraint(
            "key_source IN ('syncly', 'tenant')",
            name="check_llm_key_source",
        ),
    )
    op.create_index("ix_llm_configs_uuid", "llm_configurations", ["uuid"])
    op.create_index("ix_llm_configs_provider", "llm_configurations", ["provider"])
    op.create_index("ix_llm_configs_active", "llm_configurations", ["is_active"])
    op.create_index("ix_llm_configs_deleted", "llm_configurations", ["deleted_at"])


def downgrade() -> None:
    # Squashed baseline: no downgrade supported.
    raise NotImplementedError("Downgrade is not supported for the squashed baseline migration.")
