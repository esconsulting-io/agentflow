"""
Conversation Service

Service layer for managing conversations, messages, and chat history.
This layer provides high-level operations that abstract database details.
"""

import uuid
from datetime import datetime
from typing import Any

from framework.database.base import AttachmentData, ConversationData, MessageData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import HistoryMessage
from framework.models.enums import MessageRole

logger = get_logger()


class ConversationService:
    """Service for managing conversations and messages."""

    @staticmethod
    async def create_conversation(
        conversation_id: str | None = None,
        title: str | None = None,
        agent_id: str | None = None,
        agent_config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ConversationData | None:
        """Create a new conversation."""
        if not conversation_id:
            conversation_id = f"conv_{uuid.uuid4().hex[:12]}"

        conversation = ConversationData(
            conversation_id=conversation_id,
            title=title or "New Conversation",
            agent_id=agent_id,
            agent_config=agent_config,
            metadata=metadata or {},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
        )

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot create conversation")
            return None
        return await db.create_conversation(conversation)

    @staticmethod
    async def get_conversation(conversation_id: str) -> ConversationData | None:
        """Get a conversation by ID."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, cannot get conversation")
            return None
        return await db.get_conversation(conversation_id)

    @staticmethod
    async def update_conversation(
        conversation_id: str,
        title: str | None = None,
        agent_config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        is_active: bool | None = None,
    ) -> ConversationData | None:
        """Update a conversation."""
        logger.info(f"ConversationService.update_conversation called for {conversation_id}")
        logger.debug(
            f"Update parameters: title={title}, agent_config={agent_config}, "
            f"metadata={metadata}, is_active={is_active}"
        )

        updates = {}
        if title is not None:
            updates["title"] = title
            logger.info(f"Adding title update: '{title}'")
        if agent_config is not None:
            updates["agent_config"] = agent_config
        if metadata is not None:
            updates["metadata"] = metadata
        if is_active is not None:
            updates["is_active"] = is_active

        if not updates:
            logger.warning(f"No updates provided for conversation {conversation_id}")
            return await ConversationService.get_conversation(conversation_id)

        logger.info(f"Sending updates to database: {updates}")
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot update conversation")
            return None

        result = await db.update_conversation(conversation_id, updates)

        if result:
            logger.info(f"Successfully updated conversation {conversation_id} in database")
            logger.debug(f"Updated conversation data: {result}")
        else:
            logger.error(f"Database update returned None for conversation {conversation_id}")

        return result

    @staticmethod
    async def list_conversations(
        limit: int = 50, offset: int = 0, agent_id: str | None = None
    ) -> list[ConversationData]:
        """List conversations with pagination."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty list")
            return []
        return await db.list_conversations(limit=limit, offset=offset, agent_id=agent_id)

    @staticmethod
    async def delete_conversation(conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot delete conversation")
            return False
        return await db.delete_conversation(conversation_id)

    @staticmethod
    async def search_conversations(query: str, limit: int = 20) -> list[ConversationData]:
        """Search conversations by content."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty search results")
            return []
        return await db.search_conversations(query, limit)

    @staticmethod
    async def add_message(
        conversation_id: str,
        role: MessageRole,
        content: str,
        message_id: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str | None = None,
        parent_call_id: str | None = None,
        call_depth: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> MessageData | None:
        """Add a message to a conversation."""
        if not message_id:
            message_id = f"msg_{uuid.uuid4().hex[:12]}"

        message = MessageData(
            message_id=message_id,
            conversation_id=conversation_id,
            role=role,
            content=content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            parent_call_id=parent_call_id,
            call_depth=call_depth,
            timestamp=datetime.utcnow(),
            metadata=metadata,
        )

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot add message")
            return None

        created_message = await db.create_message(message)

        # Update conversation updated_at timestamp
        await ConversationService.update_conversation(
            conversation_id, metadata={"last_message_at": datetime.utcnow().isoformat()}
        )

        return created_message

    @staticmethod
    async def get_message(message_id: str) -> MessageData | None:
        """Get a message by ID."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, cannot get message")
            return None
        return await db.get_message(message_id)

    # Tool Call Management Methods
    @staticmethod
    async def create_tool_call(tool_call_data: dict[str, Any]) -> Any | None:
        """Create a new tool call record in the database."""
        try:
            logger.info(f"ConversationService.create_tool_call called for {tool_call_data.get('call_id')}")

            db = await get_database()
            if db is None:
                logger.warning("Database not configured, cannot create tool call")
                return None

            result = await db.create_tool_call(tool_call_data)

            if result:
                logger.info(f"Successfully created tool call {tool_call_data.get('call_id')} in database")
                logger.debug(f"Created tool call data: {result}")
            else:
                logger.error(f"Database tool call creation returned None for {tool_call_data.get('call_id')}")

            return result

        except Exception as e:
            logger.error(f"Error creating tool call: {e}", exc_info=True)
            raise

    @staticmethod
    async def update_tool_call(call_id: str, updates: dict[str, Any]) -> Any | None:
        """Update an existing tool call record."""
        try:
            logger.info(f"ConversationService.update_tool_call called for {call_id}")
            logger.debug(f"Update parameters: {updates}")

            db = await get_database()
            if db is None:
                logger.warning("Database not configured, cannot update tool call")
                return None

            result = await db.update_tool_call(call_id, updates)

            if result:
                logger.info(f"Successfully updated tool call {call_id} in database")
                logger.debug(f"Updated tool call data: {result}")
            else:
                logger.error(f"Database tool call update returned None for {call_id}")

            return result

        except Exception as e:
            logger.error(f"Error updating tool call {call_id}: {e}", exc_info=True)
            raise

    @staticmethod
    async def list_tool_calls(conversation_id: str, limit: int = 100, offset: int = 0) -> list[Any]:
        """List tool calls for a conversation."""
        try:
            logger.info(f"ConversationService.list_tool_calls called for conversation {conversation_id}")

            db = await get_database()
            if db is None:
                logger.warning("Database not configured, returning empty tool call list")
                return []

            result = await db.list_tool_calls(conversation_id, limit, offset)

            logger.info(f"Successfully retrieved {len(result)} tool calls for conversation {conversation_id}")
            return result

        except Exception as e:
            logger.error(
                f"Error listing tool calls for conversation {conversation_id}: {e}",
                exc_info=True,
            )
            raise

    @staticmethod
    async def get_tool_call(call_id: str) -> Any | None:
        """Get a specific tool call record."""
        try:
            logger.info(f"ConversationService.get_tool_call called for {call_id}")

            db = await get_database()
            if db is None:
                logger.warning("Database not configured, cannot get tool call")
                return None

            result = await db.get_tool_call(call_id)

            if result:
                logger.info(f"Successfully retrieved tool call {call_id} from database")
            else:
                logger.warning(f"Tool call {call_id} not found in database")

            return result

        except Exception as e:
            logger.error(f"Error getting tool call {call_id}: {e}", exc_info=True)
            raise

    @staticmethod
    async def get_conversation_messages(conversation_id: str, limit: int = 100, offset: int = 0) -> list[MessageData]:
        """Get messages for a conversation."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty message list")
            return []
        return await db.get_conversation_messages(conversation_id, limit, offset)

    @staticmethod
    async def update_message(
        message_id: str,
        content: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MessageData | None:
        """Update a message."""
        updates = {}
        if content is not None:
            updates["content"] = content
        if tool_calls is not None:
            updates["tool_calls"] = tool_calls
        if metadata is not None:
            updates["metadata"] = metadata

        if not updates:
            return await ConversationService.get_message(message_id)

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot update message")
            return None
        return await db.update_message(message_id, updates)

    @staticmethod
    async def delete_message(message_id: str) -> bool:
        """Delete a message."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot delete message")
            return False
        return await db.delete_message(message_id)

    @staticmethod
    async def get_conversation_history(
        conversation_id: str, limit: int = 50, include_tool_calls: bool = True
    ) -> list[HistoryMessage]:
        """Get conversation history as HistoryMessage objects for compatibility."""
        messages = await ConversationService.get_conversation_messages(conversation_id, limit=limit)

        history = []
        for msg in messages:
            history_msg = HistoryMessage(
                role=msg.role,
                content=msg.content,
                message_id=msg.message_id,
                tool_results=None,  # Will be populated if needed
                tool_calls=msg.tool_calls if include_tool_calls else None,
                tool_call_id=msg.tool_call_id,
                parent_call_id=msg.parent_call_id,
                call_depth=msg.call_depth,
                timestamp=msg.timestamp,
                conversation_id=msg.conversation_id,
                error=None,
            )
            history.append(history_msg)

        return history

    @staticmethod
    async def add_user_message(
        conversation_id: str,
        content: str,
        message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MessageData | None:
        """Convenience method to add a user message."""
        return await ConversationService.add_message(
            conversation_id=conversation_id,
            role=MessageRole.USER,
            content=content,
            message_id=message_id,
            metadata=metadata,
        )

    @staticmethod
    async def add_assistant_message(
        conversation_id: str,
        content: str,
        message_id: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MessageData | None:
        """Convenience method to add an assistant message."""
        return await ConversationService.add_message(
            conversation_id=conversation_id,
            role=MessageRole.ASSISTANT,
            content=content,
            message_id=message_id,
            tool_calls=tool_calls,
            metadata=metadata,
        )

    @staticmethod
    async def add_tool_message(
        conversation_id: str,
        content: str,
        tool_call_id: str,
        message_id: str | None = None,
        parent_call_id: str | None = None,
        call_depth: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> MessageData | None:
        """Convenience method to add a tool message."""
        return await ConversationService.add_message(
            conversation_id=conversation_id,
            role=MessageRole.TOOL,
            content=content,
            message_id=message_id,
            tool_call_id=tool_call_id,
            parent_call_id=parent_call_id,
            call_depth=call_depth,
            metadata=metadata,
        )

    @staticmethod
    async def bulk_add_messages(conversation_id: str, messages: list[dict[str, Any]]) -> list[MessageData]:
        """Add multiple messages in a single transaction."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot bulk add messages")
            return []

        message_data_list = []

        for msg in messages:
            message_id = msg.get("message_id") or f"msg_{uuid.uuid4().hex[:12]}"
            message_data = MessageData(
                message_id=message_id,
                conversation_id=conversation_id,
                role=MessageRole(msg["role"]),
                content=msg["content"],
                tool_calls=msg.get("tool_calls"),
                tool_call_id=msg.get("tool_call_id"),
                parent_call_id=msg.get("parent_call_id"),
                call_depth=msg.get("call_depth", 0),
                timestamp=datetime.utcnow(),
                metadata=msg.get("metadata"),
            )
            message_data_list.append(message_data)

        created_messages = await db.bulk_create_messages(message_data_list)

        # Update conversation timestamp
        await ConversationService.update_conversation(
            conversation_id, metadata={"last_message_at": datetime.utcnow().isoformat()}
        )

        return created_messages

    @staticmethod
    async def add_attachment(
        conversation_id: str,
        message_id: str,
        attachment_id: str,
        filename: str,
        file_type: str,
        file_size: int,
        content_type: str,
        file_path: str,
        metadata: dict[str, Any] | None = None,
    ) -> AttachmentData | None:
        """Add an attachment to a message."""
        attachment = AttachmentData(
            attachment_id=attachment_id,
            conversation_id=conversation_id,
            message_id=message_id,
            filename=filename,
            file_type=file_type,
            file_size=file_size,
            content_type=content_type,
            file_path=file_path,
            metadata=metadata or {},
            uploaded_at=datetime.utcnow(),
        )

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot add attachment")
            return None
        return await db.create_attachment(attachment)

    @staticmethod
    async def get_message_attachments(message_id: str) -> list[AttachmentData]:
        """Get attachments for a message."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty attachment list")
            return []
        return await db.get_message_attachments(message_id)

    @staticmethod
    async def get_conversation_stats(conversation_id: str) -> dict[str, Any]:
        """Get statistics for a conversation."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, returning empty stats")
            return {}

        # Get basic conversation info
        conversation = await db.get_conversation(conversation_id)
        if not conversation:
            return {}

        # Get message count
        messages = await db.get_conversation_messages(conversation_id, limit=1000)
        message_count = len(messages)

        # Count by role
        role_counts = {}
        for msg in messages:
            role = msg.role.value
            role_counts[role] = role_counts.get(role, 0) + 1

        # Get latest message timestamp
        latest_message_time = max([msg.timestamp for msg in messages]) if messages else None

        # Get metrics summary
        metrics_summary = await db.get_metrics_summary(conversation_id)

        return {
            "conversation_id": conversation_id,
            "title": conversation.title,
            "created_at": conversation.created_at.isoformat(),
            "updated_at": conversation.updated_at.isoformat(),
            "message_count": message_count,
            "role_counts": role_counts,
            "latest_message_time": (latest_message_time.isoformat() if latest_message_time else None),
            "metrics": metrics_summary,
            "is_active": conversation.is_active,
        }
