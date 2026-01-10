"""
Abstract database interface for AgentFlow.

This module defines the base interface that all database implementations must follow,
enabling support for PostgreSQL, Snowflake, and other database backends.
"""

from abc import ABC, abstractmethod
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from pydantic import BaseModel

from framework.models.enums import ExecutionType, MessageRole

if TYPE_CHECKING:
    from framework.models.agent_models import AgentConfig


class DatabaseConfig(BaseModel):
    """Configuration for database connections."""

    database_type: str  # "postgresql", "snowflake", "sqlite"
    connection_string: str
    pool_size: int = 10
    max_overflow: int = 20
    pool_timeout: int = 30
    pool_recycle: int = 3600
    echo: bool = False  # SQLAlchemy echo for debugging


class ConversationData(BaseModel):
    """Data structure for conversation records."""

    conversation_id: str
    tenant_id: str  # Required for multi-tenant isolation
    user_id: str | None = None  # Optional - NULL for system conversations
    title: str | None = None
    agent_id: str | None = None
    agent_config: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    is_active: bool = True


class MessageData(BaseModel):
    """Data structure for message records."""

    message_id: str
    conversation_id: str
    role: MessageRole
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    parent_call_id: str | None = None
    call_depth: int = 0
    timestamp: datetime
    metadata: dict[str, Any] | None = None
    llm_params: dict[str, Any] | None = None
    seq: int = 0  # Monotonically increasing within conversation
    call_id: str | None = None  # This execution's ID (NULL for user messages)
    root_call_id: str | None = None  # Links to root execution (same as call_id for root messages)


class ToolCallData(BaseModel):
    """Data structure for tool call records."""

    call_id: str
    conversation_id: str
    message_id: str | None = None
    tool_name: str
    execution_type: ExecutionType
    input_data: dict[str, Any]
    output_data: dict[str, Any] | None = None
    error_info: dict[str, Any] | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    call_depth: int = 0
    started_at: datetime
    completed_at: datetime | None = None
    duration_ms: int | None = None
    status: str = "running"  # running, completed, failed, cancelled
    display_metadata: dict[str, Any] | None = None  # icon, icon_color, animation_type, content_type, etc.
    seq: int = 0  # Monotonically increasing within conversation


class ExecutionMetricData(BaseModel):
    """Data structure for execution metrics."""

    metric_id: str
    call_id: str
    conversation_id: str
    execution_type: ExecutionType
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_cost: float = 0.0
    llm_calls: int = 0
    models_used: list[str] = []
    duration_ms: int | None = None
    success: bool = True
    error_type: str | None = None
    error_message: str | None = None
    custom_metrics: dict[str, Any] | None = None
    timestamp: datetime


class AttachmentData(BaseModel):
    """Data structure for attachment records."""

    attachment_id: str
    conversation_id: str
    message_id: str
    filename: str
    file_type: str
    file_size: int
    content_type: str
    file_path: str
    metadata: dict[str, Any] | None = None
    uploaded_at: datetime


# AgentData is now replaced by AgentConfig from framework.models.agent_models
# This provides a single source of truth for agent configuration and persistence


class TenantData(BaseModel):
    """Data structure for tenant records."""

    id: str
    name: str
    auth0_tenant_id: str | None = None
    created_at: datetime
    updated_at: datetime
    is_active: bool = True
    metadata: dict[str, Any] | None = None


class UserData(BaseModel):
    """Data structure for user records."""

    id: str
    tenant_id: str
    auth0_user_id: str
    email: str
    created_at: datetime
    updated_at: datetime
    is_active: bool = True
    metadata: dict[str, Any] | None = None


class TenantSettingsData(BaseModel):
    """Data structure for tenant settings records."""

    id: str
    tenant_id: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class UserSettingsData(BaseModel):
    """Data structure for user settings records."""

    id: str
    user_id: str
    tenant_id: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class DatabaseInterface(ABC):
    """Abstract interface for database operations."""

    def __init__(self, config: DatabaseConfig):
        self.config = config

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the database connection and schema."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Close the database connection."""
        pass

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if the database is healthy and reachable."""
        pass

    # Conversation operations
    @abstractmethod
    async def create_conversation(self, conversation: ConversationData) -> ConversationData:
        """Create a new conversation."""
        pass

    @abstractmethod
    async def get_conversation(self, conversation_id: str) -> ConversationData | None:
        """Get a conversation by ID."""
        pass

    @abstractmethod
    async def update_conversation(self, conversation_id: str, updates: dict[str, Any]) -> ConversationData | None:
        """Update a conversation."""
        pass

    @abstractmethod
    async def list_conversations(
        self, 
        tenant_id: str,
        user_id: str | None = None,
        limit: int = 50, 
        offset: int = 0, 
        agent_id: str | None = None
    ) -> list[ConversationData]:
        """List conversations with pagination, filtered by tenant and optionally by user."""
        pass

    @abstractmethod
    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        pass

    # Message operations
    @abstractmethod
    async def create_message(self, message: MessageData) -> MessageData:
        """Create a new message."""
        pass

    @abstractmethod
    async def get_message(self, message_id: str) -> MessageData | None:
        """Get a message by ID."""
        pass

    @abstractmethod
    async def get_conversation_messages(
        self, conversation_id: str, limit: int = 100, offset: int = 0
    ) -> list[MessageData]:
        """Get messages for a conversation."""
        pass

    @abstractmethod
    async def update_message(self, message_id: str, updates: dict[str, Any]) -> MessageData | None:
        """Update a message."""
        pass

    @abstractmethod
    async def delete_message(self, message_id: str) -> bool:
        """Delete a message."""
        pass

    # Tool call operations
    @abstractmethod
    async def create_tool_call(self, tool_call: ToolCallData) -> ToolCallData:
        """Create a new tool call record."""
        pass

    @abstractmethod
    async def get_tool_call(self, call_id: str) -> ToolCallData | None:
        """Get a tool call by ID."""
        pass

    @abstractmethod
    async def update_tool_call(self, call_id: str, updates: dict[str, Any]) -> ToolCallData | None:
        """Update a tool call."""
        pass

    @abstractmethod
    async def get_conversation_tool_calls(
        self, conversation_id: str, limit: int = 100, offset: int = 0
    ) -> list[ToolCallData]:
        """Get tool calls for a conversation."""
        pass

    @abstractmethod
    async def get_tool_call_hierarchy(self, root_call_id: str) -> list[ToolCallData]:
        """Get the full hierarchy of tool calls for a root call."""
        pass

    # Execution metrics operations
    @abstractmethod
    async def create_execution_metric(self, metric: ExecutionMetricData) -> ExecutionMetricData:
        """Create a new execution metric record."""
        pass

    @abstractmethod
    async def get_execution_metrics(self, call_id: str) -> list[ExecutionMetricData]:
        """Get execution metrics for a call."""
        pass

    @abstractmethod
    async def get_conversation_metrics(self, conversation_id: str) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        pass

    @abstractmethod
    async def get_metrics_summary(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        pass

    # Attachment operations
    @abstractmethod
    async def create_attachment(self, attachment: AttachmentData) -> AttachmentData:
        """Create a new attachment record."""
        pass

    @abstractmethod
    async def get_attachment(self, attachment_id: str) -> AttachmentData | None:
        """Get an attachment by ID."""
        pass

    @abstractmethod
    async def get_message_attachments(self, message_id: str) -> list[AttachmentData]:
        """Get attachments for a message."""
        pass

    @abstractmethod
    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        pass

    # Bulk operations
    @abstractmethod
    async def bulk_create_messages(self, messages: list[MessageData]) -> list[MessageData]:
        """Create multiple messages in a single transaction."""
        pass

    @abstractmethod
    async def bulk_create_tool_calls(self, tool_calls: list[ToolCallData]) -> list[ToolCallData]:
        """Create multiple tool calls in a single transaction."""
        pass

    @abstractmethod
    async def bulk_create_agents(self, agents: list["AgentConfig"]) -> list["AgentConfig"]:
        """Create multiple agents in a single transaction."""
        pass

    # Search and analytics
    @abstractmethod
    async def search_conversations(self, query: str, limit: int = 20) -> list[ConversationData]:
        """Search conversations by content."""
        pass

    @abstractmethod
    async def get_usage_stats(self, start_date: datetime, end_date: datetime) -> dict[str, Any]:
        """Get usage statistics for a date range."""
        pass

    # Agent operations
    @abstractmethod
    async def create_agent(self, agent: "AgentConfig") -> "AgentConfig":
        """Create a new agent."""
        pass

    @abstractmethod
    async def get_agent(self, agent_id: str) -> Optional["AgentConfig"]:
        """Get an agent by ID."""
        pass

    @abstractmethod
    async def get_agent_by_name(self, name: str) -> Optional["AgentConfig"]:
        """Get an agent by name."""
        pass

    @abstractmethod
    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> Optional["AgentConfig"]:
        """Update an agent."""
        pass

    @abstractmethod
    async def list_agents(self, limit: int = 50, offset: int = 0, active_only: bool = True) -> list["AgentConfig"]:
        """List agents with pagination."""
        pass

    @abstractmethod
    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        pass

    @abstractmethod
    async def search_agents(self, query: str, limit: int = 20) -> list["AgentConfig"]:
        """Search agents by name or description."""
        pass

    @abstractmethod
    async def get_agents_by_capability(self, capability: str, limit: int = 20) -> list["AgentConfig"]:
        """Get agents that have a specific capability enabled."""
        pass

    @abstractmethod
    async def get_agent_stats(self) -> dict[str, Any]:
        """Get aggregated statistics about agents."""
        pass

    # Tenant operations
    @abstractmethod
    async def create_tenant(self, tenant: TenantData) -> TenantData:
        """Create a new tenant."""
        pass

    @abstractmethod
    async def get_tenant(self, tenant_id: str) -> TenantData | None:
        """Get a tenant by ID."""
        pass

    @abstractmethod
    async def get_tenant_by_name(self, name: str) -> TenantData | None:
        """Get a tenant by name."""
        pass

    @abstractmethod
    async def get_tenant_by_auth0_id(self, auth0_tenant_id: str) -> TenantData | None:
        """Get a tenant by Auth0 tenant ID."""
        pass

    @abstractmethod
    async def update_tenant(self, tenant_id: str, updates: dict[str, Any]) -> TenantData | None:
        """Update a tenant."""
        pass

    # User operations
    @abstractmethod
    async def create_user(self, user: UserData) -> UserData:
        """Create a new user."""
        pass

    @abstractmethod
    async def get_user(self, user_id: str) -> UserData | None:
        """Get a user by ID."""
        pass

    @abstractmethod
    async def get_user_by_auth0_id(self, auth0_user_id: str) -> UserData | None:
        """Get a user by Auth0 user ID."""
        pass

    @abstractmethod
    async def update_user(self, user_id: str, updates: dict[str, Any]) -> UserData | None:
        """Update a user."""
        pass

    # Tenant settings operations
    @abstractmethod
    async def get_tenant_settings(self, tenant_id: str) -> TenantSettingsData | None:
        """Get tenant settings by tenant ID."""
        pass

    @abstractmethod
    async def upsert_tenant_settings(self, tenant_id: str, settings: dict[str, Any]) -> TenantSettingsData:
        """Create or update tenant settings."""
        pass

    # User settings operations
    @abstractmethod
    async def get_user_settings(self, user_id: str) -> UserSettingsData | None:
        """Get user settings by user ID."""
        pass

    @abstractmethod
    async def upsert_user_settings(self, user_id: str, tenant_id: str, settings: dict[str, Any]) -> UserSettingsData:
        """Create or update user settings."""
        pass

    # Merged settings
    @abstractmethod
    async def get_merged_settings(self, user_id: str, tenant_id: str) -> dict[str, Any]:
        """Get merged settings (tenant defaults + user overrides)."""
        pass

    # Access control operations
    @abstractmethod
    async def verify_conversation_access(
        self, conversation_id: str, tenant_id: str, user_id: str | None = None
    ) -> bool:
        """Verify user/tenant has access to conversation."""
        pass

    @abstractmethod
    async def verify_kb_access(self, kb_id: str, tenant_id: str) -> bool:
        """Verify tenant has access to knowledge base (public or owned)."""
        pass
