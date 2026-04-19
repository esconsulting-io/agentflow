"""
AgentFlow SDK Conversation — multi-turn conversation management.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agentflow.client import Client


@dataclass
class Message:
    """A single message in a conversation."""

    id: str
    role: str  # "user", "assistant", "system"
    content: str
    created_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> Message:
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
class Conversation:
    """SDK handle for a multi-turn conversation.

    Example:
        from agentflow import Conversation

        conversations = await Conversation.list()
        conv = await Conversation.get("conv-123")
        for msg in conv.messages:
            print(f"{msg.role}: {msg.content}")
        await Conversation.delete("conv-123")
    """

    id: str
    agent_id: str
    title: str | None = None
    messages: list[Message] = field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    _server_message_count: int = 0
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(
        cls,
        conv_data: dict[str, Any],
        client: Client,
        messages: list[Message] | None = None,
    ) -> Conversation:
        return cls(
            id=conv_data.get("id") or conv_data.get("conversation_id", ""),
            agent_id=conv_data.get("agent_id", ""),
            title=conv_data.get("title"),
            messages=messages or [],
            created_at=conv_data.get("created_at"),
            updated_at=conv_data.get("updated_at"),
            metadata=conv_data.get("metadata") or {},
            _server_message_count=conv_data.get("message_count", 0),
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @property
    def message_count(self) -> int:
        """Number of messages — uses the loaded list if present, server count otherwise."""
        return len(self.messages) if self.messages else self._server_message_count

    @classmethod
    async def list(
        cls,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        client: Client | None = None,
    ) -> list[Conversation]:
        """List conversations (without messages). Optionally filter by agent_id."""
        client = client or Client.get_instance()
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if agent_id:
            params["agent_id"] = agent_id
        response = await client.get("/api/conversations", params=params)
        return [cls._from_api(c, client) for c in response.get("conversations", [])]

    @classmethod
    async def get(cls, conversation_id: str, client: Client | None = None) -> Conversation:
        """Get a conversation with full message history."""
        client = client or Client.get_instance()
        response = await client.get(f"/agent/conversations/{conversation_id}")
        conv_data = response.get("conversation", response)
        messages = [Message.from_api_response(m) for m in response.get("messages", [])]
        return cls._from_api(conv_data, client, messages=messages)

    @classmethod
    async def delete(cls, conversation_id: str, client: Client | None = None) -> bool:
        """Delete a conversation."""
        client = client or Client.get_instance()
        await client.delete(f"/api/conversations/{conversation_id}")
        return True

    async def refresh(self) -> Conversation:
        """Refresh conversation data from the server."""
        response = await self.client.get(f"/agent/conversations/{self.id}")
        conv_data = response.get("conversation", response)
        self.title = conv_data.get("title")
        self.created_at = conv_data.get("created_at")
        self.updated_at = conv_data.get("updated_at")
        self.metadata = conv_data.get("metadata") or {}
        self._server_message_count = conv_data.get("message_count", 0)
        self.messages = [Message.from_api_response(m) for m in response.get("messages", [])]
        return self

    async def set_title(self, title: str) -> Conversation:
        """Set the conversation title."""
        await self.client.put(f"/agent/conversations/{self.id}/title", {"title": title})
        self.title = title
        return self

    async def generate_title(self) -> str:
        """Auto-generate a title based on conversation content."""
        response = await self.client.post(f"/agent/conversations/{self.id}/title/generate")
        title = response.get("title", "")
        self.title = title
        return title
