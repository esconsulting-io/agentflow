"""`client.conversations.*` — list metadata, create/retrieve interactive sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agentflow.conversations import AsyncConversation
from agentflow.models import (
    ConversationDetail,
    ConversationInfo,
    ConversationListPage,
)
from agentflow.resources._base import AsyncResource

if TYPE_CHECKING:  # pragma: no cover
    from agentflow._client import AsyncAgentFlow


class AsyncConversationsResource(AsyncResource):
    """`client.conversations.*` — list, create, retrieve, delete, titles."""

    def __init__(self, transport: Any, *, client: AsyncAgentFlow) -> None:
        super().__init__(transport)
        self._client = client

    async def list(
        self,
        *,
        agent: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ConversationListPage:
        """List conversation metadata. For multi-turn execution, use `retrieve` or `create`."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if agent is not None:
            params["agent_id"] = agent
        data = await self._transport.get_json("/api/v1/agent/conversations", params=params)
        return ConversationListPage.model_validate(data)

    async def create(
        self,
        *,
        agent: str,
        conversation_id: str | None = None,
        title: str | None = None,
    ) -> AsyncConversation:
        """Create an interactive `Conversation` bound to `agent`.

        The server-side row is created lazily on the first `send / stream`
        because the chat endpoint auto-creates conversations. `conversation_id`
        is minted client-side if not provided.
        """
        info = ConversationInfo.model_validate(
            {
                "conversation_id": conversation_id or uuid4().hex,
                "agent_id": agent,
                "title": title,
            }
        )
        return AsyncConversation(client=self._client, agent_id=agent, info=info)

    async def retrieve(self, conversation_id: str) -> AsyncConversation:
        """Fetch a conversation's full state and return an interactive `Conversation`."""
        full = await self.detail(conversation_id)
        if full.agent_id is None:
            raise ValueError(f"Conversation {conversation_id!r} has no agent_id; cannot resume.")
        info = ConversationInfo.model_validate(full.model_dump(exclude={"messages"}))
        return AsyncConversation(
            client=self._client,
            agent_id=full.agent_id,
            info=info,
            messages=list(full.messages),
        )

    async def detail(self, conversation_id: str) -> ConversationDetail:
        """Fetch full conversation metadata + messages without an interactive object.

        The server returns `{conversation: {...}, messages: [...]}`; we flatten
        that into a single `ConversationDetail` for the SDK contract.
        """
        data = await self._transport.get_json(f"/api/v1/agent/conversations/{conversation_id}")
        return ConversationDetail.model_validate({**data["conversation"], "messages": data["messages"]})

    async def delete(self, conversation_id: str) -> None:
        await self._transport.request("DELETE", f"/api/v1/conversations/{conversation_id}")

    async def update(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        is_active: bool | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ConversationInfo:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if is_active is not None:
            payload["is_active"] = is_active
        if metadata is not None:
            payload["metadata"] = metadata
        if not payload:
            raise ValueError("update() requires at least one of title, is_active, metadata")
        data = await self._transport.put_json(
            f"/api/v1/conversations/{conversation_id}",
            json_body=payload,
        )
        return ConversationInfo.model_validate(data["conversation"])

    async def set_title(self, conversation_id: str, *, title: str) -> str:
        data = await self._transport.put_json(
            f"/api/v1/agent/conversations/{conversation_id}/title",
            json_body={"title": title},
        )
        return data["title"]

    async def generate_title(
        self,
        conversation_id: str,
        *,
        seed_message: str,
        force: bool = False,
    ) -> str:
        data = await self._transport.post_json(
            f"/api/v1/agent/conversations/{conversation_id}/title/generate",
            json_body={"seed_message": seed_message, "force": force},
        )
        return data["title"]

    async def timeline(self, conversation_id: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/conversations/{conversation_id}/timeline")


__all__ = ["AsyncConversationsResource"]
