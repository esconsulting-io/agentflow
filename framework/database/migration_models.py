"""
SQLAlchemy models for Alembic migrations only.

These models are used solely for database schema generation and migrations.
Runtime database operations use Pydantic models (AgentConfig, etc.) defined
in framework.models.agent_models.

DO NOT use these models for runtime database operations.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

Base = declarative_base()


class Agent(Base):
    """Agent table storing agent configurations. FOR MIGRATIONS ONLY."""

    __tablename__ = "agents"

    agent_id = Column(String(255), primary_key=True)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    icon = Column(String(100))
    icon_type = Column(String(50), nullable=False, server_default='heroicon')
    agent_type = Column(String(50), nullable=False, server_default="generic")
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    created_by_user_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_system_agent = Column(Boolean, default=False, nullable=False)
    implementation_type = Column(String(50), default='code', nullable=False)
    tool_count = Column(Integer, default=0, nullable=False)
    sub_agent_count = Column(Integer, default=0, nullable=False)
    llm_config = Column(JSON)
    system_prompt = Column(Text)
    custom_instructions = Column(Text)
    additional_context = Column(JSON)
    examples = Column(JSON)
    max_turns = Column(Integer, default=10, nullable=False)
    enable_planning = Column(Boolean, default=False, nullable=False)
    enable_reasoning = Column(Boolean, default=False, nullable=False)
    enable_reflection = Column(Boolean, default=False, nullable=False)
    enable_retrieval = Column(Boolean, default=False, nullable=False)
    max_reflection_attempts = Column(Integer, default=3, nullable=False)
    planning_config = Column(JSON)
    reasoning_config = Column(JSON)
    reflection_config = Column(JSON)
    retrieval_config = Column(JSON)
    knowledge_bases = Column(JSON)
    max_conversation_messages = Column(Integer, default=50, nullable=False)
    target_conversation_messages = Column(Integer, default=30, nullable=False)
    preserve_recent_turns = Column(Integer, default=10, nullable=False)
    extra_metadata = Column(JSON)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    # Relationships
    conversations = relationship("Conversation", back_populates="agent", cascade="all, delete-orphan")
    tenant = relationship("Tenant")
    created_by_user = relationship("User")

    # Indexes
    __table_args__ = (
        Index("idx_agents_name", "name"),
        Index("idx_agents_is_active", "is_active"),
        Index("idx_agents_created_at", "created_at"),
        Index("idx_agent_type", "agent_type"),
        Index("idx_agents_icon_type", "icon_type"),
        Index("idx_agents_enable_planning", "enable_planning"),
        Index("idx_agents_enable_reasoning", "enable_reasoning"),
        Index("idx_agents_enable_reflection", "enable_reflection"),
        Index("idx_agents_enable_retrieval", "enable_retrieval"),
        Index("idx_agents_tenant_id", "tenant_id"),
        Index("idx_agents_system_agent", "is_system_agent"),
        Index("idx_agents_implementation_type", "implementation_type"),
        Index("idx_agents_tenant_system", "tenant_id", "is_system_agent"),
    )


class Conversation(Base):
    """Conversation table storing chat sessions. FOR MIGRATIONS ONLY."""

    __tablename__ = "conversations"

    conversation_id = Column(String(255), primary_key=True)
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    title = Column(String(500))
    agent_id = Column(String(255), ForeignKey("agents.agent_id", ondelete="SET NULL"))
    agent_config = Column(JSON)
    extra_metadata = Column(JSON)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    # Relationships
    agent = relationship("Agent", back_populates="conversations")
    tenant = relationship("Tenant")
    user = relationship("User")
    messages = relationship("Message", back_populates="conversation", cascade="all, delete-orphan")
    tool_calls = relationship("ToolCall", back_populates="conversation", cascade="all, delete-orphan")
    execution_metrics = relationship("ExecutionMetric", back_populates="conversation", cascade="all, delete-orphan")
    attachments = relationship("Attachment", back_populates="conversation", cascade="all, delete-orphan")

    # Indexes
    __table_args__ = (
        Index("idx_conversations_agent_id", "agent_id"),
        Index("idx_conversations_created_at", "created_at"),
        Index("idx_conversations_is_active", "is_active"),
        Index("idx_conversations_tenant_id", "tenant_id"),
        Index("idx_conversations_user_id", "user_id"),
        Index("idx_conversations_tenant_user", "tenant_id", "user_id"),
        Index("idx_conversations_tenant_updated", "tenant_id", "updated_at"),
    )


class Message(Base):
    """Message table storing individual chat messages. FOR MIGRATIONS ONLY."""

    __tablename__ = "messages"

    message_id = Column(String(255), primary_key=True)
    conversation_id = Column(
        String(255),
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    role = Column(String(50), nullable=False)  # user, assistant, tool, system
    content = Column(Text, nullable=False)
    tool_calls = Column(JSON)  # Structured tool call information
    tool_call_id = Column(String(255))
    parent_call_id = Column(String(255))
    call_depth = Column(Integer, default=0)
    timestamp = Column(DateTime, default=func.now(), nullable=False)
    extra_metadata = Column(JSON)
    llm_params = Column(JSON)  # LLM configuration snapshot for this message
    seq = Column(Integer, nullable=False)  # Monotonically increasing within conversation
    call_id = Column(String(255))  # This execution's ID (NULL for user messages)
    root_call_id = Column(String(255))  # Links to root execution (same as call_id for root messages)

    # Relationships
    conversation = relationship("Conversation", back_populates="messages")
    attachments = relationship("Attachment", back_populates="message", cascade="all, delete-orphan")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant', 'tool', 'system')", name="check_message_role"),
        CheckConstraint("call_depth >= 0", name="check_call_depth_positive"),
        Index("idx_messages_conversation_id", "conversation_id"),
        Index("idx_messages_timestamp", "timestamp"),
        Index("idx_messages_role", "role"),
        Index("idx_messages_tool_call_id", "tool_call_id"),
        Index("idx_messages_parent_call_id", "parent_call_id"),
        Index("idx_messages_conversation_seq", "conversation_id", "seq"),
        Index("idx_messages_root_call_id", "root_call_id"),
    )


class ToolCall(Base):
    """Tool call table storing tool execution records. FOR MIGRATIONS ONLY."""

    __tablename__ = "tool_calls"

    call_id = Column(String(255), primary_key=True)
    conversation_id = Column(
        String(255),
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id = Column(String(255), ForeignKey("messages.message_id", ondelete="SET NULL"))
    tool_name = Column(String(255), nullable=False)
    execution_type = Column(String(50), nullable=False)  # tool, agent, sub_agent
    input_data = Column(JSON, nullable=False)
    output_data = Column(JSON)
    error_info = Column(JSON)
    parent_call_id = Column(String(255))
    root_call_id = Column(String(255))
    call_depth = Column(Integer, default=0)
    started_at = Column(DateTime, default=func.now(), nullable=False)
    completed_at = Column(DateTime)
    duration_ms = Column(Integer)
    status = Column(String(50), default="running", nullable=False)  # running, completed, failed, cancelled
    display_metadata = Column(JSON)  # Stores icon, icon_color, animation_type, etc. for UI rendering
    seq = Column(Integer, nullable=False)  # Monotonically increasing within conversation

    # Relationships
    conversation = relationship("Conversation", back_populates="tool_calls")
    message = relationship("Message")
    execution_metrics = relationship("ExecutionMetric", back_populates="tool_call", cascade="all, delete-orphan")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint(
            "execution_type IN ('tool', 'agent', 'sub_agent')",
            name="check_execution_type",
        ),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')",
            name="check_tool_call_status",
        ),
        CheckConstraint("call_depth >= 0", name="check_tool_call_depth_positive"),
        CheckConstraint("duration_ms >= 0", name="check_duration_positive"),
        Index("idx_tool_calls_conversation_id", "conversation_id"),
        Index("idx_tool_calls_tool_name", "tool_name"),
        Index("idx_tool_calls_status", "status"),
        Index("idx_tool_calls_started_at", "started_at"),
        Index("idx_tool_calls_parent_call_id", "parent_call_id"),
        Index("idx_tool_calls_root_call_id", "root_call_id"),
        Index("idx_tool_calls_execution_type", "execution_type"),
        Index("idx_tool_calls_conversation_seq", "conversation_id", "seq"),
    )


class ExecutionMetric(Base):
    """Execution metrics table storing performance and LLM usage data. FOR MIGRATIONS ONLY."""

    __tablename__ = "execution_metrics"

    metric_id = Column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    call_id = Column(
        String(255),
        ForeignKey("tool_calls.call_id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = Column(
        String(255),
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    execution_type = Column(String(50), nullable=False)

    # Token and cost metrics
    total_tokens = Column(Integer, default=0)
    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    total_cost = Column(Float, default=0.0)
    llm_calls = Column(Integer, default=0)
    models_used = Column(JSON)  # List of model names used

    # Performance metrics
    duration_ms = Column(Integer)
    success = Column(Boolean, default=True)
    error_type = Column(String(255))
    error_message = Column(Text)

    # Custom metrics
    custom_metrics = Column(JSON)
    timestamp = Column(DateTime, default=func.now(), nullable=False)

    # Relationships
    conversation = relationship("Conversation", back_populates="execution_metrics")
    tool_call = relationship("ToolCall", back_populates="execution_metrics")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint("total_tokens >= 0", name="check_total_tokens_positive"),
        CheckConstraint("input_tokens >= 0", name="check_input_tokens_positive"),
        CheckConstraint("output_tokens >= 0", name="check_output_tokens_positive"),
        CheckConstraint("total_cost >= 0", name="check_total_cost_positive"),
        CheckConstraint("llm_calls >= 0", name="check_llm_calls_positive"),
        CheckConstraint("duration_ms >= 0", name="check_metric_duration_positive"),
        Index("idx_execution_metrics_conversation_id", "conversation_id"),
        Index("idx_execution_metrics_call_id", "call_id"),
        Index("idx_execution_metrics_execution_type", "execution_type"),
        Index("idx_execution_metrics_timestamp", "timestamp"),
        Index("idx_execution_metrics_success", "success"),
    )


class Attachment(Base):
    """Attachment table storing file attachments linked to messages. FOR MIGRATIONS ONLY."""

    __tablename__ = "attachments"

    attachment_id = Column(String(255), primary_key=True)
    conversation_id = Column(
        String(255),
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id = Column(
        String(255),
        ForeignKey("messages.message_id", ondelete="CASCADE"),
        nullable=False,
    )
    filename = Column(String(500), nullable=False)
    file_type = Column(String(50), nullable=False)
    file_size = Column(Integer, nullable=False)
    content_type = Column(String(255))
    file_path = Column(String(1000), nullable=False)
    extra_metadata = Column(JSON)
    uploaded_at = Column(DateTime, default=func.now(), nullable=False)

    # Relationships
    conversation = relationship("Conversation", back_populates="attachments")
    message = relationship("Message", back_populates="attachments")

    # Constraints and indexes
    __table_args__ = (
        CheckConstraint("file_size >= 0", name="check_file_size_positive"),
        Index("idx_attachments_conversation_id", "conversation_id"),
        Index("idx_attachments_message_id", "message_id"),
        Index("idx_attachments_file_type", "file_type"),
        Index("idx_attachments_uploaded_at", "uploaded_at"),
    )


class KnowledgeBaseModel(Base):
    """Knowledge base metadata table. FOR MIGRATIONS ONLY."""

    __tablename__ = "knowledge_bases"

    id = Column(postgresql.UUID(as_uuid=True), primary_key=True)
    name = Column(String(255), unique=True, nullable=False)
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    is_public = Column(Boolean, default=False, nullable=False)
    created_by_user_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    description = Column(Text)
    config = Column(postgresql.JSONB, nullable=False)
    s3_bucket = Column(String(255))
    s3_prefix = Column(String(500))
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    extra_metadata = Column(postgresql.JSONB)

    # Relationships
    tenant = relationship("Tenant")
    created_by_user = relationship("User")
    documents = relationship("KBDocumentModel", back_populates="knowledge_base", cascade="all, delete-orphan")

    # Indexes
    __table_args__ = (
        Index("idx_knowledge_bases_name", "name", unique=True),
        Index("idx_knowledge_bases_is_active", "is_active"),
        Index("idx_knowledge_bases_created_at", "created_at"),
        Index("idx_knowledge_bases_tenant_id", "tenant_id"),
        Index("idx_knowledge_bases_public", "is_public"),
        Index("idx_knowledge_bases_tenant_public", "tenant_id", "is_public"),
        Index("idx_knowledge_bases_created_by", "created_by_user_id"),
    )


class KBDocumentModel(Base):
    """Knowledge base document chunks with vector embeddings. FOR MIGRATIONS ONLY."""

    __tablename__ = "kb_documents"

    id = Column(String(255), primary_key=True)
    kb_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False)
    document_id = Column(String(255), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    chunk_metadata = Column(postgresql.JSONB)
    
    # File tracking for incremental updates
    source_file = Column(String(500), nullable=False)
    s3_key = Column(String(1000))
    file_hash = Column(String(64))
    file_modified_at = Column(DateTime)
    s3_etag = Column(String(255))
    
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    # Relationship
    knowledge_base = relationship("KnowledgeBaseModel", back_populates="documents")

    # Constraints and indexes
    __table_args__ = (
        sa.UniqueConstraint('kb_id', 'document_id', 'chunk_index', name='uq_kb_document_chunk'),
        Index("idx_kb_documents_kb_id", "kb_id"),
        Index("idx_kb_documents_document_id", "document_id"),
        Index("idx_kb_documents_kb_chunk", "kb_id", "chunk_index"),
        Index("idx_kb_documents_file_hash", "file_hash"),
        Index("idx_kb_documents_s3_key", "s3_key"),
    )
    
    # Note: Vector column embedding VECTOR(1536) will be added dynamically by PGVectorDB
    # when it knows the embedding dimension from the embedder model


class EnrichmentCacheModel(Base):
    """Enrichment cache for LLM enrichment results. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "enrichment_cache"
    
    id = Column(postgresql.UUID(as_uuid=True), primary_key=True)
    cache_key = Column(Text, nullable=False, unique=True, index=True)
    content_hash = Column(Text, nullable=False, index=True)
    schema_hash = Column(Text, nullable=False)
    enriched_metadata = Column(postgresql.JSONB, nullable=False)
    model_used = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now(), nullable=False)
    accessed_at = Column(DateTime(timezone=True), default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    access_count = Column(Integer, default=0, nullable=False)
    
    # Indexes
    __table_args__ = (
        Index("idx_enrichment_cache_content_schema", "content_hash", "schema_hash"),
        Index("idx_enrichment_cache_expires", "expires_at"),
    )


class Tenant(Base):
    """Tenant table for multi-tenancy support. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "tenants"
    
    id = Column(postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()'))
    name = Column(String(255), nullable=False, unique=True)
    auth0_tenant_id = Column(String(255), unique=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    extra_metadata = Column(postgresql.JSONB)
    
    # Relationships
    users = relationship("User", back_populates="tenant", cascade="all, delete-orphan")
    tenant_settings = relationship("TenantSettings", back_populates="tenant", uselist=False, cascade="all, delete-orphan")
    user_settings = relationship("UserSettings", back_populates="tenant", cascade="all, delete-orphan")
    
    # Indexes
    __table_args__ = (
        Index("idx_tenants_name", "name", unique=True),
        Index("idx_tenants_auth0_tenant_id", "auth0_tenant_id"),
        Index("idx_tenants_is_active", "is_active"),
    )


class User(Base):
    """User table for authentication and user management. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "users"
    
    id = Column(postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()'))
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    auth0_user_id = Column(String(255), nullable=False, unique=True)
    email = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    extra_metadata = Column(postgresql.JSONB)
    
    # Relationships
    tenant = relationship("Tenant", back_populates="users")
    user_settings = relationship("UserSettings", back_populates="user", uselist=False, cascade="all, delete-orphan")
    
    # Indexes
    __table_args__ = (
        Index("idx_users_tenant_id", "tenant_id"),
        Index("idx_users_auth0_user_id", "auth0_user_id", unique=True),
        Index("idx_users_email", "email"),
        Index("idx_users_is_active", "is_active"),
    )


class TenantSettings(Base):
    """Tenant-level default settings. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "tenant_settings"
    
    id = Column(postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()'))
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True)
    settings = Column(postgresql.JSONB, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    
    # Relationships
    tenant = relationship("Tenant", back_populates="tenant_settings")
    
    # Indexes
    __table_args__ = (
        Index("idx_tenant_settings_tenant_id", "tenant_id", unique=True),
    )


class UserSettings(Base):
    """User-level settings overrides. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "user_settings"
    
    id = Column(postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()'))
    user_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    settings = Column(postgresql.JSONB, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
    
    # Relationships
    user = relationship("User", back_populates="user_settings")
    tenant = relationship("Tenant", back_populates="user_settings")
    
    # Indexes
    __table_args__ = (
        Index("idx_user_settings_user_id", "user_id", unique=True),
        Index("idx_user_settings_tenant_id", "tenant_id"),
    )


class ToolModel(Base):
    """Tool table for persistent tool storage. FOR MIGRATIONS ONLY.
    
    Tools can be:
    - System tools: Code-based tools from tools/ directory (is_system_tool=True)
    - User tools: Created via UI/API, tenant-scoped (is_system_tool=False)
    """
    
    __tablename__ = "tools"
    
    tool_id = Column(postgresql.UUID(as_uuid=True), primary_key=True)
    agent_id = Column(String(255), ForeignKey("agents.agent_id", ondelete="CASCADE"), nullable=False)
    tenant_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    created_by_user_id = Column(postgresql.UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    
    # Tool identification
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    
    # Tool implementation
    function_code = Column(Text, nullable=True)  # For dynamic tools; None for code-based tools
    
    # Tool configuration (JSON)
    configuration = Column(JSONB, nullable=True)
    # configuration includes: tags, group, icon, icon_color, icon_variant, animation_type,
    # args_schema, param_descriptions, examples, secure_execution, execution_timeout,
    # llm_usage, credentials, approval_config
    
    # Classification
    is_system_tool = Column(Boolean, default=False, nullable=False)
    tool_type = Column(String(50), default='custom', nullable=False)
    # tool_type: 'custom', 'integration', 'utility', 'research', 'internal', etc.
    
    # Metadata
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    extra_metadata = Column(JSONB, nullable=True)
    
    # Relationships
    agent = relationship("Agent")
    tenant = relationship("Tenant")
    created_by_user = relationship("User")
    
    # Indexes
    __table_args__ = (
        Index("idx_tools_agent_id", "agent_id"),
        Index("idx_tools_tenant_id", "tenant_id"),
        Index("idx_tools_name", "name"),
        Index("idx_tools_system_tool", "is_system_tool"),
        Index("idx_tools_is_active", "is_active"),
        Index("idx_tools_tool_type", "tool_type"),
        Index("idx_tools_created_by_user", "created_by_user_id"),
        Index("idx_tools_tenant_system", "tenant_id", "is_system_tool"),
        Index("idx_tools_agent_active", "agent_id", "is_active"),
        Index("idx_tools_agent_name_unique", "agent_id", "name", unique=True),
    )


class LLMConfigurationModel(Base):
    """Tenant LLM configuration for API key management. FOR MIGRATIONS ONLY."""
    
    __tablename__ = "llm_configurations"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    uuid = Column(String(36), unique=True, nullable=False, index=True)
    tenant_id = Column(String(255), nullable=False, index=True)
    provider = Column(String(50), nullable=False)  # Enum handled by migration
    encrypted_api_key = Column(Text, nullable=True)
    key_source = Column(String(50), nullable=False, server_default='syncly')  # Enum handled by migration
    model_preferences = Column(JSONB, nullable=True)
    rate_limits = Column(JSONB, nullable=True)
    is_active = Column(Boolean, nullable=False, server_default=sa.text('true'), index=True)
    created_by_user_id = Column(String(255), nullable=False)
    updated_by_user_id = Column(String(255), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now())
    deleted_at = Column(DateTime, nullable=True)
    
    # Indexes
    __table_args__ = (
        Index('ix_llm_configs_tenant_provider', 'tenant_id', 'provider'),
        Index('ix_llm_configs_deleted', 'deleted_at'),
    )
