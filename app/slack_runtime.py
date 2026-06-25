"""App-layer runtime adapter for standalone Slack Agent turns."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from starlette.responses import StreamingResponse

from app.endpoints.execution import BaseAgentRequest, chat_with_agent
from app.middleware.auth0_middleware import Auth0User
from framework.database.connection import set_current_tenant
from framework.services.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from framework.slack.agent_bridge import SlackRuntimeRequest

AgentChatFunc = Callable[..., Awaitable[dict[str, Any] | StreamingResponse]]


class AgentFlowSlackRuntimeService:
    """Run Slack turns through the existing AgentFlow chat endpoint path.

    The Socket Mode bridge is not an HTTP caller, but it must preserve the same
    conversation creation, attachment authorization, prompt, memory, KB, and
    run-finalization semantics as API chat. This adapter keeps those semantics
    by building a `BaseAgentRequest` and invoking `chat_with_agent` in-process.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        auth0_user_id: str,
        email: str | None = None,
        name: str | None = None,
        agent_chat_func: AgentChatFunc = chat_with_agent,
    ) -> None:
        self._principal = Auth0User(
            auth0_user_id=auth0_user_id,
            email=email,
            tenant_name=tenant_id,
            name=name,
        )
        self._agent_chat_func = agent_chat_func
        self.last_conversation_id: str | None = None

    async def stream_turn(self, request: SlackRuntimeRequest) -> AsyncIterator[dict[str, Any]]:
        """Execute the Slack request and yield public AgentFlow event dictionaries."""
        set_current_tenant(self._principal.tenant_name)
        agent_id = await resolve_agent_db_id_by_name_or_id(request.agent_ref)
        if agent_id is None:
            raise RuntimeError(f"Slack runtime agent ref '{request.agent_ref}' could not be resolved for tenant")

        payload = BaseAgentRequest(
            message=request.message,
            title=request.title,
            conversation_id=request.conversation_id,
            message_id=request.message_id,
            origin_type=request.origin_type,
            origin_id=request.origin_id,
            origin_metadata=request.origin_metadata,
            attachment_ids=request.attachment_ids,
            context_refs=request.context_refs,
            session_context=request.session_context,
            stream=False,
            regenerate_after_user_part_id=request.regenerate_after_user_part_id,
        )
        response = await self._agent_chat_func(
            request=payload,
            id=agent_id,
            current_user=self._principal,
            credentials=None,
        )
        if isinstance(response, dict):
            conversation_id = response.get("conversation_id")
            self.last_conversation_id = (
                conversation_id if isinstance(conversation_id, str) and conversation_id else None
            )
        events = response.get("events") if isinstance(response, dict) else None
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    yield event
        elif isinstance(response, dict) and isinstance(response.get("assistant_message"), str):
            yield {
                "type": "end",
                "content": {"result": response["assistant_message"]},
            }
