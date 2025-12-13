"""
PostgreSQL implementation of the database interface.

This module provides the concrete implementation for PostgreSQL database operations.
"""

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import and_, desc, func, or_, select, text, case, cast, Integer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from framework.database.base import (
    AttachmentData,
    ConversationData,
    DatabaseConfig,
    DatabaseInterface,
    ExecutionMetricData,
    MessageData,
    TenantData,
    TenantSettingsData,
    ToolCallData,
    UserData,
    UserSettingsData,
)
from framework.database.migration_models import (
    Agent,
    Attachment,
    Conversation,
    ExecutionMetric,
    KnowledgeBaseModel,
    Message,
    Tenant,
    TenantSettings,
    ToolCall,
    ToolModel,
    User,
    UserSettings,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class PostgreSQLDatabase(DatabaseInterface):
    """PostgreSQL implementation of the database interface."""

    def __init__(self, config: DatabaseConfig):
        super().__init__(config)
        self.engine = None
        self.async_session_factory = None

    async def initialize(self) -> None:
        """Initialize the PostgreSQL connection and schema."""
        try:
            # Create async engine
            self.engine = create_async_engine(
                self.config.connection_string,
                pool_size=self.config.pool_size,
                max_overflow=self.config.max_overflow,
                pool_timeout=self.config.pool_timeout,
                pool_recycle=self.config.pool_recycle,
                echo=self.config.echo,
            )

            # Create session factory
            self.async_session_factory = sessionmaker(bind=self.engine, class_=AsyncSession, expire_on_commit=False)

            # Note: Tables are created by Alembic migrations, not auto-creation
            # This prevents conflicts between SQLAlchemy auto-creation and Alembic migrations

            logger.info("PostgreSQL database initialized successfully")

        except Exception as e:
            logger.error(f"Failed to initialize PostgreSQL database: {e}")
            raise

    async def close(self) -> None:
        """Close the database connection."""
        if self.engine:
            await self.engine.dispose()
            logger.info("PostgreSQL database connection closed")

    async def health_check(self) -> bool:
        """Check if the database is healthy and reachable."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(text("SELECT 1"))
                return result.scalar() == 1
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False

    # Conversation operations
    async def create_conversation(self, conversation: ConversationData) -> ConversationData:
        """Create a new conversation."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = Conversation(
                    conversation_id=conversation.conversation_id,
                    tenant_id=conversation.tenant_id,
                    user_id=conversation.user_id,
                    title=conversation.title,
                    agent_id=conversation.agent_id,
                    agent_config=conversation.agent_config,
                    extra_metadata=conversation.metadata,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    is_active=conversation.is_active,
                )
                session.add(db_conversation)
                await session.commit()
                await session.refresh(db_conversation)

                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation {conversation.conversation_id}: {e}")
            raise

    async def get_conversation(self, conversation_id: str) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                return self._conversation_to_data(db_conversation) if db_conversation else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation {conversation_id}: {e}")
            raise

    async def update_conversation(self, conversation_id: str, updates: dict[str, Any]) -> ConversationData | None:
        """Update a conversation."""
        logger.info(f"🔄 PostgreSQLDatabase.update_conversation called for {conversation_id}")
        logger.debug(f"📝 Updates to apply: {updates}")

        try:
            async with self.async_session_factory() as session:
                logger.debug(f"🔍 Looking up conversation {conversation_id} in database")
                db_conversation = await session.get(Conversation, conversation_id)
                if not db_conversation:
                    logger.error(f"❌ Conversation {conversation_id} not found in database")
                    return None

                logger.info(f"✅ Found conversation {conversation_id} in database")

                # Apply updates
                for key, value in updates.items():
                    if hasattr(db_conversation, key):
                        old_value = getattr(db_conversation, key)
                        setattr(db_conversation, key, value)
                        logger.info(f"📝 Updated {key}: '{old_value}' → '{value}'")
                    else:
                        logger.warning(f"⚠️ Field '{key}' not found on conversation model")

                db_conversation.updated_at = datetime.utcnow()
                logger.debug(f"⏰ Updated timestamp to: {db_conversation.updated_at}")

                logger.debug("💾 Committing changes to database...")
                await session.commit()
                logger.debug("✅ Changes committed successfully")

                await session.refresh(db_conversation)
                logger.debug("🔄 Refreshed conversation data from database")

                result = self._conversation_to_data(db_conversation)
                logger.info(f"✅ Successfully updated conversation {conversation_id} in database")
                return result

        except SQLAlchemyError as e:
            logger.error(
                f"❌ SQLAlchemy error updating conversation {conversation_id}: {e}",
                exc_info=True,
            )
            raise

    async def list_conversations(
        self, tenant_id: str, user_id: str | None = None, limit: int = 50, offset: int = 0, agent_id: str | None = None
    ) -> list[ConversationData]:
        """List conversations with pagination, filtered by tenant and optionally by user."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation).where(
                    Conversation.is_active == True,
                    Conversation.tenant_id == tenant_id
                )

                if user_id:
                    stmt = stmt.where(Conversation.user_id == user_id)

                if agent_id:
                    stmt = stmt.where(Conversation.agent_id == agent_id)

                stmt = stmt.order_by(desc(Conversation.updated_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                conversations = result.scalars().all()

                return [self._conversation_to_data(conv) for conv in conversations]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversations: {e}")
            raise

    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                if not db_conversation:
                    return False

                await session.delete(db_conversation)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete conversation {conversation_id}: {e}")
            raise

    # Message operations
    async def create_message(self, message: MessageData) -> MessageData:
        """Create a new message."""
        try:
            async with self.async_session_factory() as session:
                db_message = Message(
                    message_id=message.message_id,
                    conversation_id=message.conversation_id,
                    role=message.role.value,
                    content=message.content,
                    tool_calls=message.tool_calls,
                    tool_call_id=message.tool_call_id,
                    parent_call_id=message.parent_call_id,
                    call_depth=message.call_depth,
                    timestamp=message.timestamp,
                    extra_metadata=message.metadata,
                    llm_params=message.llm_params,
                )
                session.add(db_message)
                await session.commit()
                await session.refresh(db_message)

                return self._message_to_data(db_message)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create message {message.message_id}: {e}")
            raise

    async def get_message(self, message_id: str) -> MessageData | None:
        """Get a message by ID."""
        try:
            async with self.async_session_factory() as session:
                db_message = await session.get(Message, message_id)
                return self._message_to_data(db_message) if db_message else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get message {message_id}: {e}")
            raise

    # Tool Call Operations
    async def create_tool_call(self, tool_call_data: ToolCallData | dict[str, Any]) -> ToolCallData | None:
        """Create a new tool call record."""
        try:
            async with self.async_session_factory() as session:
                # Handle both ToolCallData objects and dicts for backward compatibility
                if isinstance(tool_call_data, ToolCallData):
                    # Pydantic model - access attributes
                    db_tool_call = ToolCall(
                        call_id=tool_call_data.call_id,
                        conversation_id=tool_call_data.conversation_id,
                        message_id=tool_call_data.message_id,
                        tool_name=tool_call_data.tool_name,
                        execution_type=tool_call_data.execution_type.value if hasattr(tool_call_data.execution_type, 'value') else tool_call_data.execution_type,
                        input_data=tool_call_data.input_data,
                        output_data=tool_call_data.output_data,
                        error_info=tool_call_data.error_info,
                        parent_call_id=tool_call_data.parent_call_id,
                        root_call_id=tool_call_data.root_call_id,
                        call_depth=tool_call_data.call_depth,
                        started_at=tool_call_data.started_at,
                        completed_at=tool_call_data.completed_at,
                        status=tool_call_data.status,
                        duration_ms=tool_call_data.duration_ms,
                        display_metadata=tool_call_data.display_metadata,
                    )
                    call_id_for_log = tool_call_data.call_id
                else:
                    # Dict - access via subscript (backward compatibility)
                    db_tool_call = ToolCall(
                        call_id=tool_call_data["call_id"],
                        conversation_id=tool_call_data["conversation_id"],
                        message_id=tool_call_data.get("message_id"),
                        tool_name=tool_call_data["tool_name"],
                        execution_type=tool_call_data["execution_type"],
                        input_data=tool_call_data["input_data"],
                        output_data=tool_call_data.get("output_data"),
                        error_info=tool_call_data.get("error_info"),
                        parent_call_id=tool_call_data.get("parent_call_id"),
                        root_call_id=tool_call_data.get("root_call_id"),
                        call_depth=tool_call_data.get("call_depth", 0),
                        status=tool_call_data.get("status", "running"),
                        duration_ms=tool_call_data.get("duration_ms"),
                        display_metadata=tool_call_data.get("display_metadata"),
                    )
                    call_id_for_log = tool_call_data["call_id"]

                session.add(db_tool_call)
                await session.commit()
                await session.refresh(db_tool_call)

                logger.info(f"✅ Successfully created tool call {call_id_for_log} in database")
                return self._tool_call_to_data(db_tool_call)

        except SQLAlchemyError as e:
            logger.error(
                f"❌ SQLAlchemy error creating tool call: {e}",
                exc_info=True,
            )
            raise

    async def update_tool_call(self, call_id: str, updates: dict[str, Any]) -> Any | None:
        """Update an existing tool call record."""
        try:
            async with self.async_session_factory() as session:
                db_tool_call = await session.get(ToolCall, call_id)
                if not db_tool_call:
                    logger.error(f"❌ Tool call {call_id} not found in database")
                    return None

                # Apply updates
                for key, value in updates.items():
                    if hasattr(db_tool_call, key):
                        old_value = getattr(db_tool_call, key)

                        # Handle datetime conversion for timestamp fields
                        if key in ["completed_at", "started_at"] and isinstance(value, str):
                            try:
                                from datetime import datetime

                                # Parse ISO format timestamp string to datetime object
                                parsed_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                                # Convert to naive UTC datetime to match database storage
                                value = parsed_dt.replace(tzinfo=None)
                            except (ValueError, AttributeError) as e:
                                logger.error(f"❌ Failed to parse {key} timestamp '{value}': {e}")
                                # Skip this update if timestamp parsing fails
                                continue

                        setattr(db_tool_call, key, value)
                    else:
                        logger.warning(f"⚠️ Field '{key}' not found on tool call model")

                # Update completed_at if status is completed/failed/cancelled
                if updates.get("status") in ["completed", "failed", "cancelled"] and not db_tool_call.completed_at:
                    db_tool_call.completed_at = datetime.utcnow()

                await session.commit()

                await session.refresh(db_tool_call)

                result = self._tool_call_to_data(db_tool_call)
                return result

        except SQLAlchemyError as e:
            logger.error(f"❌ SQLAlchemy error updating tool call {call_id}: {e}", exc_info=True)
            raise

    async def list_tool_calls(self, conversation_id: str, limit: int = 100, offset: int = 0) -> list[Any]:
        """List tool calls for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ToolCall).where(ToolCall.conversation_id == conversation_id)
                stmt = stmt.order_by(desc(ToolCall.started_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                tool_calls = result.scalars().all()

                return [self._tool_call_to_data(tc) for tc in tool_calls]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list tool calls: {e}")
            raise

    async def get_tool_call(self, call_id: str) -> Any | None:
        """Get a specific tool call record."""
        try:
            async with self.async_session_factory() as session:
                db_tool_call = await session.get(ToolCall, call_id)
                if db_tool_call:
                    return self._tool_call_to_data(db_tool_call)
                return None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool call {call_id}: {e}")
            raise

    def _tool_call_to_data(self, db_tool_call: ToolCall) -> dict[str, Any]:
        """Convert database ToolCall model to data dictionary."""
        return {
            "call_id": db_tool_call.call_id,
            "conversation_id": db_tool_call.conversation_id,
            "message_id": db_tool_call.message_id,
            "tool_name": db_tool_call.tool_name,
            "execution_type": db_tool_call.execution_type,
            "input_data": db_tool_call.input_data,
            "output_data": db_tool_call.output_data,
            "error_info": db_tool_call.error_info,
            "parent_call_id": db_tool_call.parent_call_id,
            "root_call_id": db_tool_call.root_call_id,
            "call_depth": db_tool_call.call_depth,
            "started_at": db_tool_call.started_at,
            "completed_at": db_tool_call.completed_at,
            "duration_ms": db_tool_call.duration_ms,
            "status": db_tool_call.status,
            "display_metadata": db_tool_call.display_metadata,
        }

    async def get_conversation_messages(
        self, conversation_id: str, limit: int = 100, offset: int = 0
    ) -> list[MessageData]:
        """Get messages for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.timestamp)
                    .limit(limit)
                    .offset(offset)
                )

                result = await session.execute(stmt)
                messages = result.scalars().all()

                return [self._message_to_data(msg) for msg in messages]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get messages for conversation {conversation_id}: {e}")
            raise

    async def update_message(self, message_id: str, updates: dict[str, Any]) -> MessageData | None:
        """Update a message."""
        try:
            async with self.async_session_factory() as session:
                db_message = await session.get(Message, message_id)
                if not db_message:
                    return None

                for key, value in updates.items():
                    if hasattr(db_message, key):
                        setattr(db_message, key, value)

                await session.commit()
                await session.refresh(db_message)

                return self._message_to_data(db_message)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update message {message_id}: {e}")
            raise

    async def delete_message(self, message_id: str) -> bool:
        """Delete a message."""
        try:
            async with self.async_session_factory() as session:
                db_message = await session.get(Message, message_id)
                if not db_message:
                    return False

                await session.delete(db_message)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete message {message_id}: {e}")
            raise

    # Tool call operations
    async def get_conversation_tool_calls(
        self, conversation_id: str, limit: int = 100, offset: int = 0
    ) -> list[ToolCallData]:
        """Get tool calls for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ToolCall)
                    .where(ToolCall.conversation_id == conversation_id)
                    .order_by(ToolCall.started_at)
                    .limit(limit)
                    .offset(offset)
                )

                result = await session.execute(stmt)
                tool_calls = result.scalars().all()

                return [self._tool_call_to_data(tc) for tc in tool_calls]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool calls for conversation {conversation_id}: {e}")
            raise

    async def get_tool_call_hierarchy(self, root_call_id: str) -> list[ToolCallData]:
        """Get the full hierarchy of tool calls for a root call."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ToolCall)
                    .where(ToolCall.root_call_id == root_call_id)
                    .order_by(ToolCall.call_depth, ToolCall.started_at)
                )

                result = await session.execute(stmt)
                tool_calls = result.scalars().all()

                return [self._tool_call_to_data(tc) for tc in tool_calls]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool call hierarchy for {root_call_id}: {e}")
            raise

    # Execution metrics operations
    async def create_execution_metric(self, metric: ExecutionMetricData) -> ExecutionMetricData:
        """Create a new execution metric record."""
        try:
            async with self.async_session_factory() as session:
                db_metric = ExecutionMetric(
                    metric_id=metric.metric_id,
                    call_id=metric.call_id,
                    conversation_id=metric.conversation_id,
                    execution_type=metric.execution_type.value,
                    total_tokens=metric.total_tokens,
                    input_tokens=metric.input_tokens,
                    output_tokens=metric.output_tokens,
                    total_cost=metric.total_cost,
                    llm_calls=metric.llm_calls,
                    models_used=metric.models_used,
                    duration_ms=metric.duration_ms,
                    success=metric.success,
                    error_type=metric.error_type,
                    error_message=metric.error_message,
                    custom_metrics=metric.custom_metrics,
                    timestamp=metric.timestamp,
                )
                session.add(db_metric)
                await session.commit()
                await session.refresh(db_metric)

                return self._execution_metric_to_data(db_metric)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create execution metric {metric.metric_id}: {e}")
            raise

    async def get_execution_metrics(self, call_id: str) -> list[ExecutionMetricData]:
        """Get execution metrics for a call."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ExecutionMetric)
                    .where(ExecutionMetric.call_id == call_id)
                    .order_by(ExecutionMetric.timestamp)
                )

                result = await session.execute(stmt)
                metrics = result.scalars().all()

                return [self._execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get execution metrics for call {call_id}: {e}")
            raise

    async def get_conversation_metrics(self, conversation_id: str) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ExecutionMetric)
                    .where(ExecutionMetric.conversation_id == conversation_id)
                    .order_by(ExecutionMetric.timestamp)
                )

                result = await session.execute(stmt)
                metrics = result.scalars().all()

                return [self._execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation metrics for {conversation_id}: {e}")
            raise

    async def get_metrics_summary(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(
                    func.sum(ExecutionMetric.total_tokens).label("total_tokens"),
                    func.sum(ExecutionMetric.input_tokens).label("input_tokens"),
                    func.sum(ExecutionMetric.output_tokens).label("output_tokens"),
                    func.sum(ExecutionMetric.total_cost).label("total_cost"),
                    func.sum(ExecutionMetric.llm_calls).label("llm_calls"),
                    func.count(ExecutionMetric.metric_id).label("total_executions"),
                    # Use boolean cast to integer to avoid SQLAlchemy case/else_ issues across versions
                    func.sum(cast(ExecutionMetric.success, Integer)).label("successful_executions"),
                ).where(ExecutionMetric.conversation_id == conversation_id)

                result = await session.execute(stmt)
                row = result.first()

                if not row:
                    return {}

                return {
                    "total_tokens": row.total_tokens or 0,
                    "input_tokens": row.input_tokens or 0,
                    "output_tokens": row.output_tokens or 0,
                    "total_cost": float(row.total_cost or 0),
                    "llm_calls": row.llm_calls or 0,
                    "total_executions": row.total_executions or 0,
                    "successful_executions": row.successful_executions or 0,
                    "success_rate": ((row.successful_executions / row.total_executions) if row.total_executions else 0),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get metrics summary for conversation {conversation_id}: {e}")
            raise

    # Attachment operations
    async def create_attachment(self, attachment: AttachmentData) -> AttachmentData:
        """Create a new attachment record."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = Attachment(
                    attachment_id=attachment.attachment_id,
                    conversation_id=attachment.conversation_id,
                    message_id=attachment.message_id,
                    filename=attachment.filename,
                    file_type=attachment.file_type,
                    file_size=attachment.file_size,
                    content_type=attachment.content_type,
                    file_path=attachment.file_path,
                    extra_metadata=attachment.metadata,
                    uploaded_at=attachment.uploaded_at,
                )
                session.add(db_attachment)
                await session.commit()
                await session.refresh(db_attachment)

                return self._attachment_to_data(db_attachment)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create attachment {attachment.attachment_id}: {e}")
            raise

    async def get_attachment(self, attachment_id: str) -> AttachmentData | None:
        """Get an attachment by ID."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                return self._attachment_to_data(db_attachment) if db_attachment else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get attachment {attachment_id}: {e}")
            raise

    async def get_message_attachments(self, message_id: str) -> list[AttachmentData]:
        """Get attachments for a message."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Attachment).where(Attachment.message_id == message_id).order_by(Attachment.uploaded_at)

                result = await session.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get attachments for message {message_id}: {e}")
            raise

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    return False

                await session.delete(db_attachment)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete attachment {attachment_id}: {e}")
            raise

    # Agent operations
    async def create_agent(self, agent: "AgentConfig") -> "AgentConfig":
        """Create a new agent."""
        try:
            async with self.async_session_factory() as session:
                # Determine agent_type (defaults to 'generic' via database column default)
                agent_type = getattr(agent, "agent_type", None) or "generic"

                db_agent = Agent(
                    agent_id=agent.agent_id,
                    name=agent.name,
                    description=agent.description,
                    icon=agent.icon,
                    agent_type=agent_type,
                    tenant_id=getattr(agent, 'tenant_id', None),
                    created_by_user_id=getattr(agent, 'created_by_user_id', None),
                    is_system_agent=getattr(agent, 'is_system_agent', False),
                    implementation_type=getattr(agent, 'implementation_type', 'code'),
                    tool_count=agent.tool_count,
                    sub_agent_count=agent.sub_agent_count,
                    llm_config=agent.llm_config,
                    system_prompt=agent.system_prompt,
                    custom_instructions=agent.custom_instructions,
                    additional_context=agent.additional_context,
                    examples=agent.examples,
                    max_turns=agent.max_turns,
                    enable_planning=agent.enable_planning,
                    enable_reasoning=agent.enable_reasoning,
                    enable_reflection=agent.enable_reflection,
                    enable_retrieval=agent.enable_retrieval,
                    max_reflection_attempts=agent.max_reflection_attempts,
                    planning_config=agent.planning_config,
                    reasoning_config=agent.reasoning_config,
                    reflection_config=agent.reflection_config,
                    retrieval_config=agent.retrieval_config,
                    knowledge_bases=agent.knowledge_bases,
                    max_conversation_messages=agent.max_conversation_messages,
                    target_conversation_messages=agent.target_conversation_messages,
                    preserve_recent_turns=agent.preserve_recent_turns,
                    extra_metadata=agent.metadata,
                    created_at=agent.created_at,
                    updated_at=agent.updated_at,
                    is_active=agent.is_active,
                )
                session.add(db_agent)
                await session.commit()
                await session.refresh(db_agent)

                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create agent {agent.agent_id}: {e}")
            raise

    async def get_agent(self, agent_id: str) -> Optional["AgentConfig"]:
        """Get an agent by ID."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent {agent_id}: {e}")
            raise

    async def get_agent_by_name(self, name: str) -> Optional["AgentConfig"]:
        """Get an agent by name."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Agent).where(Agent.name == name, Agent.is_active == True)
                result = await session.execute(stmt)
                db_agent = result.scalar_one_or_none()
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent by name {name}: {e}")
            raise

    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> Optional["AgentConfig"]:
        """Update an agent."""
        logger.info(f"🔄 PostgreSQLDatabase.update_agent called for {agent_id}")
        logger.debug(f"📝 Updates to apply: {updates}")

        try:
            async with self.async_session_factory() as session:
                logger.debug(f"🔍 Looking up agent {agent_id} in database")
                db_agent = await session.get(Agent, agent_id)
                if not db_agent:
                    logger.error(f"❌ Agent {agent_id} not found in database")
                    return None

                logger.info(f"✅ Found agent {agent_id} in database")

                # Apply updates
                for key, value in updates.items():
                    if hasattr(db_agent, key):
                        old_value = getattr(db_agent, key)
                        setattr(db_agent, key, value)
                        logger.info(f"📝 Updated {key}: '{old_value}' → '{value}'")
                    else:
                        logger.warning(f"⚠️ Field '{key}' not found on agent model")

                db_agent.updated_at = datetime.utcnow()
                logger.debug(f"⏰ Updated timestamp to: {db_agent.updated_at}")

                logger.debug("💾 Committing changes to database...")
                await session.commit()
                logger.debug("✅ Changes committed successfully")

                await session.refresh(db_agent)
                logger.debug("🔄 Refreshed agent data from database")

                result = self._agent_to_data(db_agent)
                logger.info(f"✅ Successfully updated agent {agent_id} in database")
                return result

        except SQLAlchemyError as e:
            logger.error(f"❌ SQLAlchemy error updating agent {agent_id}: {e}", exc_info=True)
            raise

    async def list_agents(self, limit: int = 50, offset: int = 0, active_only: bool = True) -> list["AgentConfig"]:
        """List agents with pagination."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.is_active == True)

                stmt = stmt.order_by(desc(Agent.updated_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list agents: {e}")
            raise

    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                if not db_agent:
                    return False

                await session.delete(db_agent)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete agent {agent_id}: {e}")
            raise

    async def upsert_agent(self, agent_data: dict[str, Any]) -> "AgentConfig":
        """
        Insert or update an agent based on agent_id or name.
        
        If agent_id is provided and exists, updates that agent.
        If name is provided and exists, updates that agent.
        Otherwise, creates a new agent.
        
        Args:
            agent_data: Dictionary with agent fields. Must include either 'agent_id' or 'name'.
            
        Returns:
            The created or updated AgentConfig.
        """
        try:
            async with self.async_session_factory() as session:
                db_agent = None
                
                # Try to find existing agent by ID first, then by name
                if agent_data.get("agent_id"):
                    db_agent = await session.get(Agent, agent_data["agent_id"])
                
                if not db_agent and agent_data.get("name"):
                    stmt = select(Agent).where(Agent.name == agent_data["name"])
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()
                
                now = datetime.utcnow()
                
                if db_agent:
                    # Update existing agent
                    for key, value in agent_data.items():
                        if key in ("agent_id", "created_at"):
                            continue  # Don't update these
                        if hasattr(db_agent, key) and value is not None:
                            setattr(db_agent, key, value)
                    db_agent.updated_at = now
                    logger.info(f"Updated agent '{db_agent.name}' (ID: {db_agent.agent_id})")
                else:
                    # Create new agent
                    import uuid
                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    
                    db_agent = Agent(
                        agent_id=agent_id,
                        name=agent_data.get("name"),
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        icon_type=agent_data.get("icon_type", "heroicon"),
                        agent_type=agent_data.get("agent_type", "generic"),
                        tenant_id=agent_data.get("tenant_id"),
                        created_by_user_id=agent_data.get("created_by_user_id"),
                        is_system_agent=agent_data.get("is_system_agent", False),
                        implementation_type=agent_data.get("implementation_type", "code"),
                        tool_count=agent_data.get("tool_count", 0),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config"),
                        system_prompt=agent_data.get("system_prompt"),
                        custom_instructions=agent_data.get("custom_instructions"),
                        additional_context=agent_data.get("additional_context"),
                        examples=agent_data.get("examples"),
                        max_turns=agent_data.get("max_turns", 10),
                        enable_planning=agent_data.get("enable_planning", False),
                        enable_reasoning=agent_data.get("enable_reasoning", False),
                        enable_reflection=agent_data.get("enable_reflection", False),
                        enable_retrieval=agent_data.get("enable_retrieval", False),
                        max_reflection_attempts=agent_data.get("max_reflection_attempts", 3),
                        planning_config=agent_data.get("planning_config"),
                        reasoning_config=agent_data.get("reasoning_config"),
                        reflection_config=agent_data.get("reflection_config"),
                        retrieval_config=agent_data.get("retrieval_config"),
                        knowledge_bases=agent_data.get("knowledge_bases"),
                        max_conversation_messages=agent_data.get("max_conversation_messages", 50),
                        target_conversation_messages=agent_data.get("target_conversation_messages", 30),
                        preserve_recent_turns=agent_data.get("preserve_recent_turns", 10),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        is_active=agent_data.get("is_active", True),
                    )
                    session.add(db_agent)
                    logger.info(f"Created agent '{db_agent.name}' (ID: {db_agent.agent_id})")
                
                await session.commit()
                await session.refresh(db_agent)
                return self._agent_to_data(db_agent)
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert agent: {e}")
            raise

    async def search_agents(self, query: str, limit: int = 20) -> list["AgentConfig"]:
        """Search agents by name or description."""
        try:
            async with self.async_session_factory() as session:
                search_stmt = (
                    select(Agent)
                    .where(
                        and_(
                            Agent.is_active == True,
                            or_(
                                Agent.name.ilike(f"%{query}%"),
                                Agent.description.ilike(f"%{query}%"),
                            ),
                        )
                    )
                    .order_by(desc(Agent.updated_at))
                    .limit(limit)
                )

                result = await session.execute(search_stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search agents: {e}")
            raise

    async def get_agents_by_capability(self, capability: str, limit: int = 20) -> list["AgentConfig"]:
        """Get agents that have a specific capability enabled."""
        try:
            async with self.async_session_factory() as session:
                capability_map = {
                    "planning": Agent.enable_planning,
                    "reasoning": Agent.enable_reasoning,
                    "reflection": Agent.enable_reflection,
                    "retrieval": Agent.enable_retrieval,
                }

                if capability not in capability_map:
                    logger.warning(f"Unknown capability: {capability}")
                    return []

                stmt = (
                    select(Agent)
                    .where(and_(Agent.is_active == True, capability_map[capability] == True))
                    .order_by(desc(Agent.updated_at))
                    .limit(limit)
                )

                result = await session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agents by capability {capability}: {e}")
            raise

    async def get_agent_stats(self) -> dict[str, Any]:
        """Get aggregated statistics about agents."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(
                    func.count(Agent.agent_id).label("total_agents"),
                    func.sum(cast(Agent.is_active, Integer)).label("active_agents"),
                    func.sum(cast(Agent.enable_planning, Integer)).label("planning_agents"),
                    func.sum(cast(Agent.enable_reasoning, Integer)).label("reasoning_agents"),
                    func.sum(cast(Agent.enable_reflection, Integer)).label("reflection_agents"),
                    func.sum(cast(Agent.enable_retrieval, Integer)).label("retrieval_agents"),
                    func.avg(Agent.tool_count).label("avg_tool_count"),
                    func.avg(Agent.sub_agent_count).label("avg_sub_agent_count"),
                )

                result = await session.execute(stmt)
                row = result.first()

                if not row:
                    return {}

                return {
                    "total_agents": row.total_agents or 0,
                    "active_agents": row.active_agents or 0,
                    "planning_agents": row.planning_agents or 0,
                    "reasoning_agents": row.reasoning_agents or 0,
                    "reflection_agents": row.reflection_agents or 0,
                    "retrieval_agents": row.retrieval_agents or 0,
                    "avg_tool_count": float(row.avg_tool_count or 0),
                    "avg_sub_agent_count": float(row.avg_sub_agent_count or 0),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent stats: {e}")
            raise

    # ==========================================================================
    # Tool operations
    # ==========================================================================

    async def create_tool(self, tool_data: dict[str, Any]) -> dict[str, Any]:
        """Create a new tool."""
        import uuid as uuid_module
        
        try:
            async with self.async_session_factory() as session:
                tool_id = tool_data.get("tool_id") or str(uuid_module.uuid4())
                now = datetime.utcnow()
                
                db_tool = ToolModel(
                    tool_id=tool_id,
                    agent_id=tool_data["agent_id"],
                    tenant_id=tool_data.get("tenant_id"),
                    created_by_user_id=tool_data.get("created_by_user_id"),
                    name=tool_data["name"],
                    description=tool_data.get("description"),
                    function_code=tool_data.get("function_code"),
                    configuration=tool_data.get("configuration"),
                    is_system_tool=tool_data.get("is_system_tool", False),
                    tool_type=tool_data.get("tool_type", "custom"),
                    created_at=now,
                    updated_at=now,
                    is_active=tool_data.get("is_active", True),
                    extra_metadata=tool_data.get("metadata"),
                )
                session.add(db_tool)
                await session.commit()
                await session.refresh(db_tool)
                
                logger.info(f"Created tool '{db_tool.name}' (ID: {db_tool.tool_id})")
                return self._tool_to_data(db_tool)
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to create tool: {e}")
            raise

    async def get_tool(self, tool_id: str) -> dict[str, Any] | None:
        """Get a tool by ID."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                return self._tool_to_data(db_tool) if db_tool else None
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool {tool_id}: {e}")
            raise

    async def get_tool_by_name(self, agent_id: str, name: str) -> dict[str, Any] | None:
        """Get a tool by agent ID and name."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ToolModel).where(
                    and_(
                        ToolModel.agent_id == agent_id,
                        ToolModel.name == name,
                        ToolModel.is_active == True,
                    )
                )
                result = await session.execute(stmt)
                db_tool = result.scalar_one_or_none()
                return self._tool_to_data(db_tool) if db_tool else None
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool by name {name}: {e}")
            raise

    async def update_tool(self, tool_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update a tool."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                if not db_tool:
                    return None
                
                for key, value in updates.items():
                    if key in ("tool_id", "created_at"):
                        continue
                    if hasattr(db_tool, key) and value is not None:
                        setattr(db_tool, key, value)
                
                db_tool.updated_at = datetime.utcnow()
                await session.commit()
                await session.refresh(db_tool)
                
                logger.info(f"Updated tool '{db_tool.name}' (ID: {tool_id})")
                return self._tool_to_data(db_tool)
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to update tool {tool_id}: {e}")
            raise

    async def delete_tool(self, tool_id: str) -> bool:
        """Delete a tool."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                if not db_tool:
                    return False
                
                await session.delete(db_tool)
                await session.commit()
                
                logger.info(f"Deleted tool '{db_tool.name}' (ID: {tool_id})")
                return True
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete tool {tool_id}: {e}")
            raise

    async def list_tools(
        self,
        agent_id: str | None = None,
        tenant_id: str | None = None,
        is_system_tool: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List tools with optional filtering."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ToolModel).where(ToolModel.is_active == True)
                
                if agent_id:
                    stmt = stmt.where(ToolModel.agent_id == agent_id)
                if tenant_id:
                    stmt = stmt.where(
                        or_(
                            ToolModel.tenant_id == tenant_id,
                            ToolModel.is_system_tool == True,
                        )
                    )
                if is_system_tool is not None:
                    stmt = stmt.where(ToolModel.is_system_tool == is_system_tool)
                
                stmt = stmt.order_by(ToolModel.name).limit(limit).offset(offset)
                result = await session.execute(stmt)
                tools = result.scalars().all()
                
                return [self._tool_to_data(t) for t in tools]
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to list tools: {e}")
            raise

    async def upsert_tool(self, tool_data: dict[str, Any]) -> dict[str, Any]:
        """
        Insert or update a tool based on tool_id or (agent_id, name).
        
        Args:
            tool_data: Dictionary with tool fields. Must include agent_id and name.
            
        Returns:
            The created or updated tool data.
        """
        try:
            async with self.async_session_factory() as session:
                db_tool = None
                
                # Try to find existing tool by ID first
                if tool_data.get("tool_id"):
                    db_tool = await session.get(ToolModel, tool_data["tool_id"])
                
                # Try to find by agent_id + name
                if not db_tool and tool_data.get("agent_id") and tool_data.get("name"):
                    stmt = select(ToolModel).where(
                        and_(
                            ToolModel.agent_id == tool_data["agent_id"],
                            ToolModel.name == tool_data["name"],
                        )
                    )
                    result = await session.execute(stmt)
                    db_tool = result.scalar_one_or_none()
                
                now = datetime.utcnow()
                
                if db_tool:
                    # Update existing tool
                    for key, value in tool_data.items():
                        if key in ("tool_id", "created_at"):
                            continue
                        if hasattr(db_tool, key) and value is not None:
                            setattr(db_tool, key, value)
                    db_tool.updated_at = now
                    logger.info(f"Updated tool '{db_tool.name}' (ID: {db_tool.tool_id})")
                else:
                    # Create new tool
                    import uuid as uuid_module
                    tool_id = tool_data.get("tool_id") or str(uuid_module.uuid4())
                    
                    db_tool = ToolModel(
                        tool_id=tool_id,
                        agent_id=tool_data["agent_id"],
                        tenant_id=tool_data.get("tenant_id"),
                        created_by_user_id=tool_data.get("created_by_user_id"),
                        name=tool_data["name"],
                        description=tool_data.get("description"),
                        function_code=tool_data.get("function_code"),
                        configuration=tool_data.get("configuration"),
                        is_system_tool=tool_data.get("is_system_tool", False),
                        tool_type=tool_data.get("tool_type", "custom"),
                        created_at=now,
                        updated_at=now,
                        is_active=tool_data.get("is_active", True),
                        extra_metadata=tool_data.get("metadata"),
                    )
                    session.add(db_tool)
                    logger.info(f"Created tool '{db_tool.name}' (ID: {db_tool.tool_id})")
                
                await session.commit()
                await session.refresh(db_tool)
                return self._tool_to_data(db_tool)
                
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert tool: {e}")
            raise

    def _tool_to_data(self, db_tool: ToolModel) -> dict[str, Any]:
        """Convert SQLAlchemy ToolModel to data dictionary."""
        return {
            "tool_id": str(db_tool.tool_id),
            "agent_id": db_tool.agent_id,
            "tenant_id": str(db_tool.tenant_id) if db_tool.tenant_id else None,
            "created_by_user_id": str(db_tool.created_by_user_id) if db_tool.created_by_user_id else None,
            "name": db_tool.name,
            "description": db_tool.description,
            "function_code": db_tool.function_code,
            "configuration": db_tool.configuration,
            "is_system_tool": db_tool.is_system_tool,
            "tool_type": db_tool.tool_type,
            "created_at": db_tool.created_at,
            "updated_at": db_tool.updated_at,
            "is_active": db_tool.is_active,
            "metadata": db_tool.extra_metadata,
        }

    # Bulk operations
    async def bulk_create_messages(self, messages: list[MessageData]) -> list[MessageData]:
        """Create multiple messages in a single transaction."""
        try:
            async with self.async_session_factory() as session:
                db_messages = []
                for msg in messages:
                    db_message = Message(
                        message_id=msg.message_id,
                        conversation_id=msg.conversation_id,
                        role=msg.role.value,
                        content=msg.content,
                        tool_calls=msg.tool_calls,
                        tool_call_id=msg.tool_call_id,
                        parent_call_id=msg.parent_call_id,
                        call_depth=msg.call_depth,
                        timestamp=msg.timestamp,
                        extra_metadata=msg.metadata,
                    )
                    db_messages.append(db_message)
                    session.add(db_message)

                await session.commit()
                for db_msg in db_messages:
                    await session.refresh(db_msg)

                return [self._message_to_data(db_msg) for db_msg in db_messages]

        except SQLAlchemyError as e:
            logger.error(f"Failed to bulk create messages: {e}")
            raise

    async def bulk_create_tool_calls(self, tool_calls: list[ToolCallData]) -> list[ToolCallData]:
        """Create multiple tool calls in a single transaction."""
        try:
            async with self.async_session_factory() as session:
                db_tool_calls = []
                for tc in tool_calls:
                    db_tool_call = ToolCall(
                        call_id=tc.call_id,
                        conversation_id=tc.conversation_id,
                        message_id=tc.message_id,
                        tool_name=tc.tool_name,
                        execution_type=tc.execution_type.value,
                        input_data=tc.input_data,
                        output_data=tc.output_data,
                        error_info=tc.error_info,
                        parent_call_id=tc.parent_call_id,
                        root_call_id=tc.root_call_id,
                        call_depth=tc.call_depth,
                        started_at=tc.started_at,
                        completed_at=tc.completed_at,
                        duration_ms=tc.duration_ms,
                        status=tc.status,
                    )
                    db_tool_calls.append(db_tool_call)
                    session.add(db_tool_call)

                await session.commit()
                for db_tc in db_tool_calls:
                    await session.refresh(db_tc)

                return [self._tool_call_to_data(db_tc) for db_tc in db_tool_calls]

        except SQLAlchemyError as e:
            logger.error(f"Failed to bulk create tool calls: {e}")
            raise

    async def bulk_create_agents(self, agents: list["AgentConfig"]) -> list["AgentConfig"]:
        """Create multiple agents in a single transaction."""
        try:
            async with self.async_session_factory() as session:
                db_agents = []
                for agent in agents:
                    db_agent = Agent(
                        agent_id=agent.agent_id,
                        name=agent.name,
                        description=agent.description,
                        icon=agent.icon,
                        tool_count=agent.tool_count,
                        sub_agent_count=agent.sub_agent_count,
                        llm_config=agent.llm_config,
                        system_prompt=agent.system_prompt,
                        custom_instructions=agent.custom_instructions,
                        additional_context=agent.additional_context,
                        examples=agent.examples,
                        max_turns=agent.max_turns,
                        enable_planning=agent.enable_planning,
                        enable_reasoning=agent.enable_reasoning,
                        enable_reflection=agent.enable_reflection,
                        enable_retrieval=agent.enable_retrieval,
                        max_reflection_attempts=agent.max_reflection_attempts,
                        planning_config=agent.planning_config,
                        reasoning_config=agent.reasoning_config,
                        reflection_config=agent.reflection_config,
                        retrieval_config=agent.retrieval_config,
                        knowledge_bases=agent.knowledge_bases,
                        max_conversation_messages=agent.max_conversation_messages,
                        target_conversation_messages=agent.target_conversation_messages,
                        preserve_recent_turns=agent.preserve_recent_turns,
                        extra_metadata=agent.metadata,
                        created_at=agent.created_at,
                        updated_at=agent.updated_at,
                        is_active=agent.is_active,
                    )
                    db_agents.append(db_agent)
                    session.add(db_agent)

                await session.commit()
                for db_agent in db_agents:
                    await session.refresh(db_agent)

                return [self._agent_to_data(db_agent) for db_agent in db_agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to bulk create agents: {e}")
            raise

    # Search and analytics
    async def search_conversations(self, query: str, limit: int = 20) -> list[ConversationData]:
        """Search conversations by content."""
        try:
            async with self.async_session_factory() as session:
                search_stmt = (
                    select(Conversation)
                    .join(Message)
                    .where(
                        and_(
                            Conversation.is_active == True,
                            or_(
                                Conversation.title.ilike(f"%{query}%"),
                                Message.content.ilike(f"%{query}%"),
                            ),
                        )
                    )
                    .distinct()
                    .order_by(desc(Conversation.updated_at))
                    .limit(limit)
                )

                result = await session.execute(search_stmt)
                conversations = result.scalars().all()

                return [self._conversation_to_data(conv) for conv in conversations]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search conversations: {e}")
            raise

    async def get_usage_stats(self, start_date: datetime, end_date: datetime) -> dict[str, Any]:
        """Get usage statistics for a date range."""
        try:
            async with self.async_session_factory() as session:
                # Conversation stats
                conv_stmt = select(func.count(Conversation.conversation_id).label("total_conversations")).where(
                    and_(
                        Conversation.created_at >= start_date,
                        Conversation.created_at <= end_date,
                    )
                )

                # Message stats
                msg_stmt = select(func.count(Message.message_id).label("total_messages")).where(
                    and_(Message.timestamp >= start_date, Message.timestamp <= end_date)
                )

                # Metrics stats
                metrics_stmt = select(
                    func.sum(ExecutionMetric.total_tokens).label("total_tokens"),
                    func.sum(ExecutionMetric.total_cost).label("total_cost"),
                    func.count(ExecutionMetric.metric_id).label("total_executions"),
                ).where(
                    and_(
                        ExecutionMetric.timestamp >= start_date,
                        ExecutionMetric.timestamp <= end_date,
                    )
                )

                conv_result = await session.execute(conv_stmt)
                msg_result = await session.execute(msg_stmt)
                metrics_result = await session.execute(metrics_stmt)

                conv_row = conv_result.first()
                msg_row = msg_result.first()
                metrics_row = metrics_result.first()

                return {
                    "total_conversations": conv_row.total_conversations or 0,
                    "total_messages": msg_row.total_messages or 0,
                    "total_tokens": metrics_row.total_tokens or 0,
                    "total_cost": float(metrics_row.total_cost or 0),
                    "total_executions": metrics_row.total_executions or 0,
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get usage stats: {e}")
            raise

    # Tenant operations
    async def create_tenant(self, tenant: TenantData) -> TenantData:
        """Create a new tenant."""
        try:
            async with self.async_session_factory() as session:
                db_tenant = Tenant(
                    id=tenant.id,
                    name=tenant.name,
                    auth0_tenant_id=tenant.auth0_tenant_id,
                    is_active=tenant.is_active,
                    extra_metadata=tenant.metadata,
                )
                session.add(db_tenant)
                await session.commit()
                await session.refresh(db_tenant)
                return self._tenant_to_data(db_tenant)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create tenant {tenant.name}: {e}")
            raise

    async def get_tenant(self, tenant_id: str) -> TenantData | None:
        """Get a tenant by ID."""
        try:
            async with self.async_session_factory() as session:
                db_tenant = await session.get(Tenant, tenant_id)
                return self._tenant_to_data(db_tenant) if db_tenant else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tenant {tenant_id}: {e}")
            raise

    async def get_tenant_by_name(self, name: str) -> TenantData | None:
        """Get a tenant by name."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Tenant).where(Tenant.name == name)
                result = await session.execute(stmt)
                db_tenant = result.scalar_one_or_none()
                return self._tenant_to_data(db_tenant) if db_tenant else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tenant by name {name}: {e}")
            raise

    async def get_tenant_by_auth0_id(self, auth0_tenant_id: str) -> TenantData | None:
        """Get a tenant by Auth0 tenant ID."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Tenant).where(Tenant.auth0_tenant_id == auth0_tenant_id)
                result = await session.execute(stmt)
                db_tenant = result.scalar_one_or_none()
                return self._tenant_to_data(db_tenant) if db_tenant else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tenant by Auth0 ID {auth0_tenant_id}: {e}")
            raise

    async def update_tenant(self, tenant_id: str, updates: dict[str, Any]) -> TenantData | None:
        """Update a tenant."""
        try:
            async with self.async_session_factory() as session:
                db_tenant = await session.get(Tenant, tenant_id)
                if not db_tenant:
                    return None

                for key, value in updates.items():
                    if hasattr(db_tenant, key):
                        setattr(db_tenant, key, value)

                db_tenant.updated_at = datetime.utcnow()
                await session.commit()
                await session.refresh(db_tenant)
                return self._tenant_to_data(db_tenant)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update tenant {tenant_id}: {e}")
            raise

    # User operations
    async def create_user(self, user: UserData) -> UserData:
        """Create a new user."""
        try:
            async with self.async_session_factory() as session:
                db_user = User(
                    id=user.id,
                    tenant_id=user.tenant_id,
                    auth0_user_id=user.auth0_user_id,
                    email=user.email,
                    is_active=user.is_active,
                    extra_metadata=user.metadata,
                )
                session.add(db_user)
                await session.commit()
                await session.refresh(db_user)
                return self._user_to_data(db_user)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create user {user.email}: {e}")
            raise

    async def get_user(self, user_id: str) -> UserData | None:
        """Get a user by ID."""
        try:
            async with self.async_session_factory() as session:
                db_user = await session.get(User, user_id)
                return self._user_to_data(db_user) if db_user else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get user {user_id}: {e}")
            raise

    async def get_user_by_auth0_id(self, auth0_user_id: str) -> UserData | None:
        """Get a user by Auth0 user ID."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(User).where(User.auth0_user_id == auth0_user_id)
                result = await session.execute(stmt)
                db_user = result.scalar_one_or_none()
                return self._user_to_data(db_user) if db_user else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get user by Auth0 ID {auth0_user_id}: {e}")
            raise

    async def update_user(self, user_id: str, updates: dict[str, Any]) -> UserData | None:
        """Update a user."""
        try:
            async with self.async_session_factory() as session:
                db_user = await session.get(User, user_id)
                if not db_user:
                    return None

                for key, value in updates.items():
                    if hasattr(db_user, key):
                        setattr(db_user, key, value)

                db_user.updated_at = datetime.utcnow()
                await session.commit()
                await session.refresh(db_user)
                return self._user_to_data(db_user)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update user {user_id}: {e}")
            raise

    # Tenant settings operations
    async def get_tenant_settings(self, tenant_id: str) -> TenantSettingsData | None:
        """Get tenant settings by tenant ID."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()
                return self._tenant_settings_to_data(db_settings) if db_settings else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tenant settings for {tenant_id}: {e}")
            raise

    async def upsert_tenant_settings(self, tenant_id: str, settings: dict[str, Any]) -> TenantSettingsData:
        """Create or update tenant settings."""
        try:
            async with self.async_session_factory() as session:
                # Try to get existing settings
                stmt = select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()

                if db_settings:
                    # Update existing
                    db_settings.settings = settings
                    db_settings.updated_at = datetime.utcnow()
                else:
                    # Create new
                    db_settings = TenantSettings(
                        tenant_id=tenant_id,
                        settings=settings,
                    )
                    session.add(db_settings)

                await session.commit()
                await session.refresh(db_settings)
                return self._tenant_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert tenant settings for {tenant_id}: {e}")
            raise

    # User settings operations
    async def get_user_settings(self, user_id: str) -> UserSettingsData | None:
        """Get user settings by user ID."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()
                return self._user_settings_to_data(db_settings) if db_settings else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get user settings for {user_id}: {e}")
            raise

    async def upsert_user_settings(self, user_id: str, tenant_id: str, settings: dict[str, Any]) -> UserSettingsData:
        """Create or update user settings."""
        try:
            async with self.async_session_factory() as session:
                # Try to get existing settings
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()

                if db_settings:
                    # Update existing
                    db_settings.settings = settings
                    db_settings.updated_at = datetime.utcnow()
                else:
                    # Create new
                    db_settings = UserSettings(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        settings=settings,
                    )
                    session.add(db_settings)

                await session.commit()
                await session.refresh(db_settings)
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert user settings for {user_id}: {e}")
            raise

    # Merged settings
    async def get_merged_settings(self, user_id: str, tenant_id: str) -> dict[str, Any]:
        """Get merged settings (tenant defaults + user overrides)."""
        try:
            # Get tenant settings
            tenant_settings = await self.get_tenant_settings(tenant_id)
            tenant_dict = tenant_settings.settings if tenant_settings else {}

            # Get user settings
            user_settings = await self.get_user_settings(user_id)
            user_dict = user_settings.settings if user_settings else {}

            # Deep merge: user overrides tenant
            return self._deep_merge_settings(tenant_dict, user_dict)
        except Exception as e:
            logger.error(f"Failed to get merged settings for user {user_id}: {e}")
            raise

    def _deep_merge_settings(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """Deep merge two dictionaries, with override taking precedence."""
        result = base.copy()
        
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                # Recursively merge nested dictionaries
                result[key] = self._deep_merge_settings(result[key], value)
            else:
                # Override value
                result[key] = value
        
        return result

    # Access control operations
    async def verify_conversation_access(
        self, conversation_id: str, tenant_id: str, user_id: str | None = None
    ) -> bool:
        """Verify user/tenant has access to conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation).where(
                    Conversation.conversation_id == conversation_id,
                    Conversation.tenant_id == tenant_id
                )
                
                if user_id:
                    stmt = stmt.where(Conversation.user_id == user_id)
                
                result = await session.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            logger.error(f"Failed to verify conversation access: {e}")
            return False

    async def verify_kb_access(self, kb_id: str, tenant_id: str) -> bool:
        """Verify tenant has access to knowledge base (public or owned)."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(KnowledgeBaseModel).where(
                    KnowledgeBaseModel.id == kb_id,
                    or_(
                        KnowledgeBaseModel.is_public == True,
                        KnowledgeBaseModel.tenant_id == tenant_id
                    )
                )
                
                result = await session.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            logger.error(f"Failed to verify KB access: {e}")
            return False

    # Helper methods to convert SQLAlchemy models to data classes
    def _conversation_to_data(self, db_conversation: Conversation) -> ConversationData:
        """Convert SQLAlchemy Conversation to ConversationData."""
        return ConversationData(
            conversation_id=db_conversation.conversation_id,
            tenant_id=str(db_conversation.tenant_id),
            user_id=str(db_conversation.user_id) if db_conversation.user_id else None,
            title=db_conversation.title,
            agent_id=db_conversation.agent_id,
            agent_config=db_conversation.agent_config,
            metadata=db_conversation.extra_metadata,
            created_at=db_conversation.created_at,
            updated_at=db_conversation.updated_at,
            is_active=db_conversation.is_active,
        )

    def _message_to_data(self, db_message: Message) -> MessageData:
        """Convert SQLAlchemy Message to MessageData."""
        from framework.models.enums import MessageRole

        return MessageData(
            message_id=db_message.message_id,
            conversation_id=db_message.conversation_id,
            role=MessageRole(db_message.role),
            content=db_message.content,
            tool_calls=db_message.tool_calls,
            tool_call_id=db_message.tool_call_id,
            parent_call_id=db_message.parent_call_id,
            call_depth=db_message.call_depth if db_message.call_depth is not None else 0,
            timestamp=db_message.timestamp,
            metadata=db_message.extra_metadata,
            llm_params=db_message.llm_params,
        )

    def _tool_call_to_data(self, db_tool_call: ToolCall) -> ToolCallData:
        """Convert SQLAlchemy ToolCall to ToolCallData."""
        from framework.models.enums import ExecutionType

        return ToolCallData(
            call_id=db_tool_call.call_id,
            conversation_id=db_tool_call.conversation_id,
            message_id=db_tool_call.message_id,
            tool_name=db_tool_call.tool_name,
            execution_type=ExecutionType(db_tool_call.execution_type),
            input_data=db_tool_call.input_data,
            output_data=db_tool_call.output_data,
            error_info=db_tool_call.error_info,
            parent_call_id=db_tool_call.parent_call_id,
            root_call_id=db_tool_call.root_call_id,
            call_depth=db_tool_call.call_depth,
            started_at=db_tool_call.started_at,
            completed_at=db_tool_call.completed_at,
            duration_ms=db_tool_call.duration_ms,
            status=db_tool_call.status,
            display_metadata=db_tool_call.display_metadata,
        )

    def _execution_metric_to_data(self, db_metric: ExecutionMetric) -> ExecutionMetricData:
        """Convert SQLAlchemy ExecutionMetric to ExecutionMetricData."""
        from framework.models.enums import ExecutionType

        return ExecutionMetricData(
            metric_id=db_metric.metric_id,
            call_id=db_metric.call_id,
            conversation_id=db_metric.conversation_id,
            execution_type=ExecutionType(db_metric.execution_type),
            total_tokens=db_metric.total_tokens,
            input_tokens=db_metric.input_tokens,
            output_tokens=db_metric.output_tokens,
            total_cost=db_metric.total_cost,
            llm_calls=db_metric.llm_calls,
            models_used=db_metric.models_used or [],
            duration_ms=db_metric.duration_ms,
            success=db_metric.success,
            error_type=db_metric.error_type,
            error_message=db_metric.error_message,
            custom_metrics=db_metric.custom_metrics,
            timestamp=db_metric.timestamp,
        )

    def _attachment_to_data(self, db_attachment: Attachment) -> AttachmentData:
        """Convert SQLAlchemy Attachment to AttachmentData."""
        return AttachmentData(
            attachment_id=db_attachment.attachment_id,
            conversation_id=db_attachment.conversation_id,
            message_id=db_attachment.message_id,
            filename=db_attachment.filename,
            file_type=db_attachment.file_type,
            file_size=db_attachment.file_size,
            content_type=db_attachment.content_type,
            file_path=db_attachment.file_path,
            metadata=db_attachment.extra_metadata,
            uploaded_at=db_attachment.uploaded_at,
        )

    def _agent_to_data(self, db_agent: Agent) -> "AgentConfig":
        """Convert SQLAlchemy Agent to AgentConfig."""
        from framework.models.agent_models import AgentConfig

        # Extract agent_type from database column
        agent_type = getattr(db_agent, "agent_type", None)

        # Build metadata dictionary with agent_type for backward compatibility
        metadata = db_agent.extra_metadata or {}
        if agent_type:
            metadata = {**metadata, "agent_type": agent_type}

        return AgentConfig(
            agent_id=db_agent.agent_id,
            name=db_agent.name,
            description=db_agent.description,
            icon=db_agent.icon,
            icon_type=getattr(db_agent, 'icon_type', 'heroicon'),
            agent_type=agent_type,
            tenant_id=str(db_agent.tenant_id) if db_agent.tenant_id else None,
            created_by_user_id=str(db_agent.created_by_user_id) if db_agent.created_by_user_id else None,
            is_system_agent=getattr(db_agent, 'is_system_agent', False),
            implementation_type=getattr(db_agent, 'implementation_type', 'code'),
            tool_count=db_agent.tool_count,
            sub_agent_count=db_agent.sub_agent_count,
            llm_config=db_agent.llm_config,
            system_prompt=db_agent.system_prompt,
            custom_instructions=db_agent.custom_instructions,
            additional_context=db_agent.additional_context,
            examples=db_agent.examples,
            max_turns=db_agent.max_turns,
            enable_planning=db_agent.enable_planning,
            enable_reasoning=db_agent.enable_reasoning,
            enable_reflection=db_agent.enable_reflection,
            enable_retrieval=db_agent.enable_retrieval,
            max_reflection_attempts=db_agent.max_reflection_attempts,
            planning_config=db_agent.planning_config,
            reasoning_config=db_agent.reasoning_config,
            reflection_config=db_agent.reflection_config,
            retrieval_config=db_agent.retrieval_config,
            knowledge_bases=db_agent.knowledge_bases,
            max_conversation_messages=db_agent.max_conversation_messages,
            target_conversation_messages=db_agent.target_conversation_messages,
            preserve_recent_turns=db_agent.preserve_recent_turns,
            metadata=metadata,
            created_at=db_agent.created_at,
            updated_at=db_agent.updated_at,
            is_active=db_agent.is_active,
        )

    def _tenant_to_data(self, db_tenant: Tenant) -> TenantData:
        """Convert SQLAlchemy Tenant to TenantData."""
        return TenantData(
            id=str(db_tenant.id),
            name=db_tenant.name,
            auth0_tenant_id=db_tenant.auth0_tenant_id,
            created_at=db_tenant.created_at,
            updated_at=db_tenant.updated_at,
            is_active=db_tenant.is_active,
            metadata=db_tenant.extra_metadata,
        )

    def _user_to_data(self, db_user: User) -> UserData:
        """Convert SQLAlchemy User to UserData."""
        return UserData(
            id=str(db_user.id),
            tenant_id=str(db_user.tenant_id),
            auth0_user_id=db_user.auth0_user_id,
            email=db_user.email,
            created_at=db_user.created_at,
            updated_at=db_user.updated_at,
            is_active=db_user.is_active,
            metadata=db_user.extra_metadata,
        )

    def _tenant_settings_to_data(self, db_settings: TenantSettings) -> TenantSettingsData:
        """Convert SQLAlchemy TenantSettings to TenantSettingsData."""
        return TenantSettingsData(
            id=str(db_settings.id),
            tenant_id=str(db_settings.tenant_id),
            settings=db_settings.settings,
            created_at=db_settings.created_at,
            updated_at=db_settings.updated_at,
        )

    def _user_settings_to_data(self, db_settings: UserSettings) -> UserSettingsData:
        """Convert SQLAlchemy UserSettings to UserSettingsData."""
        return UserSettingsData(
            id=str(db_settings.id),
            user_id=str(db_settings.user_id),
            tenant_id=str(db_settings.tenant_id),
            settings=db_settings.settings,
            created_at=db_settings.created_at,
            updated_at=db_settings.updated_at,
        )
