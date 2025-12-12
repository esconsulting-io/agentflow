"""
AgentFlow SDK Conversation

Conversation management for multi-turn interactions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from framework.logging.enhanced_logger import get_logger
from agentflow.client import Client

logger = get_logger()


@dataclass
class Message:
    """A single message in a conversation."""
    
    id: str
    role: str  # "user", "assistant", "system"
    content: str
    created_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "Message":
        created_at = data.get("created_at")
        if isinstance(created_at, str):
            try:
                created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            except ValueError:
                created_at = None
        
        return cls(
            id=data.get("id") or data.get("message_id", ""),
            role=data.get("role", ""),
            content=data.get("content", ""),
            created_at=created_at,
            metadata=data.get("metadata") or {},
        )


@dataclass
class ConversationInfo:
    """Conversation metadata."""
    
    id: str
    agent_id: str
    title: str | None = None
    message_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "ConversationInfo":
        return cls(
            id=data.get("id") or data.get("conversation_id", ""),
            agent_id=data.get("agent_id", ""),
            title=data.get("title"),
            message_count=data.get("message_count", 0),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            metadata=data.get("metadata") or {},
        )


class Conversation:
    """
    SDK interface for conversation management.
    
    Provides methods for listing, retrieving, and managing conversations.
    
    Example:
        from agentflow import Conversation
        
        # List all conversations
        conversations = await Conversation.list()
        
        # Get a specific conversation with messages
        conv = await Conversation.get("conv-123")
        for msg in conv.messages:
            print(f"{msg.role}: {msg.content}")
        
        # Delete a conversation
        await Conversation.delete("conv-123")
    """
    
    def __init__(
        self,
        info: ConversationInfo,
        messages: list[Message] | None = None,
        client: Client | None = None,
    ):
        self.info = info
        self.messages = messages or []
        self._client = client or Client.get_instance()
    
    @property
    def id(self) -> str:
        return self.info.id
    
    @property
    def agent_id(self) -> str:
        return self.info.agent_id
    
    @property
    def title(self) -> str | None:
        return self.info.title
    
    @property
    def message_count(self) -> int:
        return len(self.messages) if self.messages else self.info.message_count
    
    # === Class Methods ===
    
    @classmethod
    async def list(
        cls,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        client: Client | None = None,
    ) -> list["Conversation"]:
        """
        List conversations.
        
        Args:
            agent_id: Filter by agent ID (optional)
            limit: Maximum number of conversations
            offset: Offset for pagination
            client: HTTP client
            
        Returns:
            List of Conversation instances (without messages)
        """
        client = client or Client.get_instance()
        
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if agent_id:
            params["agent_id"] = agent_id
        
        response = await client.get("/conversations", params=params)
        conversations = response.get("conversations", [])
        
        return [
            cls(
                info=ConversationInfo.from_api_response(c),
                client=client,
            )
            for c in conversations
        ]
    
    @classmethod
    async def get(
        cls,
        conversation_id: str,
        client: Client | None = None,
    ) -> "Conversation":
        """
        Get a conversation with full message history.
        
        Args:
            conversation_id: Conversation ID
            client: HTTP client
            
        Returns:
            Conversation with messages
        """
        client = client or Client.get_instance()
        
        response = await client.get(f"/conversations/{conversation_id}/full")
        
        info = ConversationInfo.from_api_response(response)
        messages = [
            Message.from_api_response(m)
            for m in response.get("messages", [])
        ]
        
        return cls(info=info, messages=messages, client=client)
    
    @classmethod
    async def delete(
        cls,
        conversation_id: str,
        client: Client | None = None,
    ) -> bool:
        """
        Delete a conversation.
        
        Args:
            conversation_id: Conversation ID
            client: HTTP client
            
        Returns:
            True if deleted
        """
        client = client or Client.get_instance()
        await client.delete(f"/conversations/{conversation_id}")
        return True
    
    # === Instance Methods ===
    
    async def refresh(self) -> "Conversation":
        """
        Refresh conversation data from the server.
        
        Returns:
            Updated Conversation (self)
        """
        response = await self._client.get(f"/conversations/{self.id}/full")
        
        self.info = ConversationInfo.from_api_response(response)
        self.messages = [
            Message.from_api_response(m)
            for m in response.get("messages", [])
        ]
        
        return self
    
    async def set_title(self, title: str) -> "Conversation":
        """
        Set the conversation title.
        
        Args:
            title: New title
            
        Returns:
            Updated Conversation (self)
        """
        await self._client.put(
            f"/conversations/{self.id}/title",
            {"title": title}
        )
        self.info.title = title
        return self
    
    async def generate_title(self) -> str:
        """
        Auto-generate a title based on conversation content.
        
        Returns:
            Generated title
        """
        response = await self._client.post(
            f"/agent/{self.agent_id}/conversations/{self.id}/title/generate"
        )
        title = response.get("title", "")
        self.info.title = title
        return title
    
    def __repr__(self) -> str:
        return f"Conversation(id='{self.id}', messages={self.message_count})"
    
    def __str__(self) -> str:
        title = self.title or "Untitled"
        return f"Conversation: {title} ({self.message_count} messages)"

