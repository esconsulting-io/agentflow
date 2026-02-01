"""
Conversation service for managing conversations, messages, and chat history.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from framework.database.base import AttachmentData, ConversationData, MessageData
from framework.database.connection import get_database
from framework.database.base import ToolCallData
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import HistoryMessage
from framework.models.enums import MessageRole
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


class ConversationService:
    """Service for managing conversations and messages.
    """

    @staticmethod
    async def create_conversation(user_id: str | None = None, conversation_id: str | None = None,
                                  title: str | None = None, agent_id: str | None = None,
                                  agent_config: dict[str, Any] | None = None, metadata: dict[str, Any] | None = None) -> ConversationData | None:
        """Create a new conversation.
        """
        conversation = ConversationData(
            conversation_id=conversation_id or f"conv_{uuid.uuid4().hex[:12]}",
            user_id=user_id,  # Auth0 user ID string
            title=title or "New Conversation",
            agent_id=agent_id,
            agent_config=agent_config,
            metadata=metadata or {},
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
            is_active=True,
        )
        db = await get_database()
        return await db.create_conversation(conversation)

    @staticmethod
    async def get_conversation(conversation_id: str) -> ConversationData | None:
        """Get a conversation by ID."""
        db = await get_database()
        return await db.get_conversation(conversation_id)

    @staticmethod
    async def update_conversation(conversation_id: str, title: str | None = None, agent_config: dict[str, Any] | None = None,
                                  metadata: dict[str, Any] | None = None, is_active: bool | None = None) -> ConversationData | None:
        """Update a conversation."""
        updates = {}
        if title is not None:
            updates["title"] = title
        if agent_config is not None:
            updates["agent_config"] = agent_config
        if metadata is not None:
            # Merge metadata rather than overwriting (metadata is used for incremental updates like last_message_at).
            existing = await ConversationService.get_conversation(conversation_id)
            merged = dict((existing.metadata or {}) if existing else {})
            merged.update(metadata)
            updates["metadata"] = merged
        if is_active is not None:
            updates["is_active"] = is_active

        if not updates:
            return await ConversationService.get_conversation(conversation_id)
        db = await get_database()
        return await db.update_conversation(conversation_id, updates)

    @staticmethod
    async def list_conversations(user_id: str | None = None, limit: int = 50,
                                 offset: int = 0, agent_id: str | None = None) -> list[ConversationData]:
        """List conversations with pagination.
        """
        db = await get_database()
        return await db.list_conversations(user_id=user_id, limit=limit, offset=offset, agent_id=agent_id)

    @staticmethod
    async def delete_conversation(conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        db = await get_database()
        return await db.delete_conversation(conversation_id)

    @staticmethod
    async def search_conversations(query: str, limit: int = 20) -> list[ConversationData]:
        """Search conversations by content."""
        db = await get_database()
        return await db.search_conversations(query, limit)

    @staticmethod
    async def add_message(conversation_id: str, role: MessageRole, content: str, message_id: str | None = None,
                          tool_calls: list[dict[str, Any]] | None = None, tool_call_id: str | None = None,
                          parent_call_id: str | None = None, call_depth: int = 0, metadata: dict[str, Any] | None = None,
                          llm_params: dict[str, Any] | None = None, seq: int = 0,
                          call_id: str | None = None, root_call_id: str | None = None) -> MessageData | None:
        """Add a message to a conversation."""
        message = MessageData(
            message_id=message_id or f"msg_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            role=role,
            content=content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            parent_call_id=parent_call_id,
            call_depth=call_depth,
            timestamp=utc_now_naive(),
            metadata=metadata,
            llm_params=llm_params,
            seq=seq,
            call_id=call_id,
            root_call_id=root_call_id,
        )
        db = await get_database()
        created_message = await db.create_message(message)
        await ConversationService.update_conversation(conversation_id, metadata={"last_message_at": datetime.now(timezone.utc).isoformat()})
        return created_message

    @staticmethod
    async def get_message(message_id: str) -> MessageData | None:
        """Get a message by ID."""
        db = await get_database()
        return await db.get_message(message_id)

    @staticmethod
    async def create_tool_call(tool_call_data: ToolCallData) -> Any | None:
        """Create a new tool call record."""
        db = await get_database()
        return await db.create_tool_call(tool_call_data)

    @staticmethod
    async def update_tool_call(call_id: str, updates: dict[str, Any]) -> Any | None:
        """Update an existing tool call record."""
        db = await get_database()
        return await db.update_tool_call(call_id, updates)

    @staticmethod
    async def list_tool_calls(conversation_id: str, limit: int = 100, offset: int = 0) -> list[Any]:
        """List tool calls for a conversation."""
        db = await get_database()
        return await db.list_tool_calls(conversation_id, limit, offset)

    @staticmethod
    async def get_tool_call(call_id: str) -> Any | None:
        """Get a specific tool call record."""
        db = await get_database()
        return await db.get_tool_call(call_id)

    @staticmethod
    async def get_conversation_messages(conversation_id: str, limit: int = 100, offset: int = 0) -> list[MessageData]:
        """Get messages for a conversation."""
        db = await get_database()
        return await db.get_conversation_messages(conversation_id, limit, offset)

    @staticmethod
    async def get_max_seq(conversation_id: str) -> int:
        """Get the maximum sequence number for a conversation (for continuing existing conversations)."""
        db = await get_database()
        if hasattr(db, 'get_max_seq'):
            return await db.get_max_seq(conversation_id)
        # Fallback: query messages and tool_calls to find max seq
        messages = await db.get_conversation_messages(conversation_id, limit=1000)
        tool_calls = await db.list_tool_calls(conversation_id, limit=1000)
        max_msg_seq = max((m.seq for m in messages), default=-1)
        max_tc_seq = max((tc.seq for tc in tool_calls), default=-1)
        return max(max_msg_seq, max_tc_seq, -1) + 1  # Return next seq to use

    @staticmethod
    async def update_message(message_id: str, content: str | None = None, tool_calls: list[dict[str, Any]] | None = None,
                             metadata: dict[str, Any] | None = None, llm_params: dict[str, Any] | None = None) -> MessageData | None:
        """Update a message."""
        updates = {
            k: v
            for k, v in {
                "content": content,
                "tool_calls": tool_calls,
                "metadata": metadata,
                "llm_params": llm_params,
            }.items()
            if v is not None
        }
        if not updates:
            return await ConversationService.get_message(message_id)
        db = await get_database()
        return await db.update_message(message_id, updates)

    @staticmethod
    async def delete_message(message_id: str) -> bool:
        """Delete a message."""
        db = await get_database()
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
                tool_results=None,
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
    async def add_user_message(conversation_id: str, content: str, message_id: str | None = None,
                               metadata: dict[str, Any] | None = None, llm_params: dict[str, Any] | None = None,
                               seq: int = 0) -> MessageData | None:
        """Add a user message."""
        return await ConversationService.add_message(conversation_id, MessageRole.USER, content, message_id, metadata=metadata, llm_params=llm_params, seq=seq)

    @staticmethod
    async def add_assistant_message(conversation_id: str, content: str, message_id: str | None = None,
                                    tool_calls: list[dict[str, Any]] | None = None, metadata: dict[str, Any] | None = None,
                                    llm_params: dict[str, Any] | None = None, seq: int = 0,
                                    call_id: str | None = None, root_call_id: str | None = None) -> MessageData | None:
        """Add an assistant message."""
        return await ConversationService.add_message(conversation_id, MessageRole.ASSISTANT, content, message_id, tool_calls, metadata=metadata, llm_params=llm_params, seq=seq, call_id=call_id, root_call_id=root_call_id)

    @staticmethod
    async def bulk_add_messages(conversation_id: str, messages: list[dict[str, Any]]) -> list[MessageData]:
        """Add multiple messages in a single transaction."""
        message_data_list = [
            MessageData(
                message_id=msg.get("message_id") or f"msg_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                role=MessageRole(msg["role"]),
                content=msg["content"],
                tool_calls=msg.get("tool_calls"),
                tool_call_id=msg.get("tool_call_id"),
                parent_call_id=msg.get("parent_call_id"),
                call_depth=msg.get("call_depth", 0),
                timestamp=utc_now_naive(),
                metadata=msg.get("metadata"),
                llm_params=msg.get("llm_params"),
                seq=msg.get("seq", 0),
                call_id=msg.get("call_id"),
                root_call_id=msg.get("root_call_id"),
            )
            for msg in messages
        ]
        db = await get_database()
        created_messages = await db.bulk_create_messages(message_data_list)
        await ConversationService.update_conversation(conversation_id, metadata={"last_message_at": datetime.now(timezone.utc).isoformat()})
        return created_messages

    @staticmethod
    async def add_attachment(conversation_id: str, message_id: str, attachment_id: str, filename: str,
                             file_type: str, file_size: int, content_type: str, file_path: str,
                             metadata: dict[str, Any] | None = None) -> AttachmentData | None:
        """Add an attachment to a message."""
        db = await get_database()
        return await db.create_attachment(AttachmentData(
            attachment_id=attachment_id,
            conversation_id=conversation_id,
            message_id=message_id,
            filename=filename,
            file_type=file_type,
            file_size=file_size,
            content_type=content_type,
            file_path=file_path,
            metadata=metadata or {},
            uploaded_at=utc_now_naive(),
        ))

    @staticmethod
    async def get_message_attachments(message_id: str) -> list[AttachmentData]:
        """Get attachments for a message."""
        db = await get_database()
        return await db.get_message_attachments(message_id)

    @staticmethod
    async def get_conversation_stats(conversation_id: str) -> dict[str, Any]:
        """Get statistics for a conversation."""
        db = await get_database()
        conversation = await db.get_conversation(conversation_id)
        if not conversation:
            return {}

        messages = await db.get_conversation_messages(conversation_id, limit=1000)
        role_counts = {}
        for msg in messages:
            role_counts[msg.role.value] = role_counts.get(msg.role.value, 0) + 1

        return {
            "conversation_id": conversation_id,
            "title": conversation.title,
            "created_at": conversation.created_at.isoformat(),
            "updated_at": conversation.updated_at.isoformat(),
            "message_count": len(messages),
            "role_counts": role_counts,
            "latest_message_time": max([msg.timestamp for msg in messages]).isoformat() if messages else None,
            "metrics": await db.get_metrics_summary(conversation_id),
            "is_active": conversation.is_active,
        }
