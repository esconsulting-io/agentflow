"""App-layer runtime adapter for standalone Slack Agent turns."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
import json
from typing import Any

from starlette.responses import StreamingResponse

from app.endpoints.execution import BaseAgentRequest, chat_with_agent
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.budget.context import BudgetGuardrailIdentity
from framework.budget.contributed_context import attach_budget_actor, resolve_budget_context
from framework.budget.principals import is_slack_bot_principal
from framework.budget.providers import tenant_budget_context
from framework.database.connection import set_current_tenant
from framework.identity.principal import parse_canonical_principal_id
from framework.plugins.principal_adapter import to_plugin_auth_principal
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
        principal_user_id: str,
        email: str | None = None,
        name: str | None = None,
        charged_principal_id: str | None = None,
        agent_chat_func: AgentChatFunc = chat_with_agent,
    ) -> None:
        identity = parse_canonical_principal_id(principal_user_id)
        if identity.kind != "human":
            raise ValueError("Slack runtime principal must be human")
        self._principal = AuthenticatedPrincipal(
            identity=identity,
            credential_identity=identity,
            email=email,
            tenant_name=tenant_id,
            name=name,
        )
        self._agent_chat_func = agent_chat_func
        if charged_principal_id is not None:
            charged = parse_canonical_principal_id(charged_principal_id)
            if (
                not is_slack_bot_principal(charged_principal_id)
                or charged.issuer != f"agentflow://slack-bots/{tenant_id}"
            ):
                raise ValueError("Charged Slack bot must belong to the runtime tenant")
        self._charged_principal_id = charged_principal_id
        self.last_conversation_id: str | None = None

    async def stream_turn(self, request: SlackRuntimeRequest) -> AsyncIterator[dict[str, Any]]:
        """Execute the Slack request and yield public AgentFlow event dictionaries."""
        set_current_tenant(self._principal.tenant_name)
        agent_id = await resolve_agent_db_id_by_name_or_id(request.agent_ref)
        if agent_id is None:
            raise RuntimeError(f"Slack runtime agent ref '{request.agent_ref}' could not be resolved for tenant")

        actor = to_plugin_auth_principal(self._principal)
        if self._charged_principal_id is None:
            budget_context = await resolve_budget_context(
                principal=actor,
                tenant_name=self._principal.tenant_name,
                scope_path=None,
            )
        else:
            budget_context = tenant_budget_context(self._principal.tenant_name)
            budget_context = budget_context.model_copy(
                update={
                    "charged_principal_id": self._charged_principal_id,
                    "guardrail_identity": BudgetGuardrailIdentity.resolved(
                        budget_context.funder_subject,
                        user_id=self._charged_principal_id,
                        source_version="slack-workspace-access/v1",
                    ),
                }
            )
            budget_context = attach_budget_actor(principal=actor, context=budget_context)
        principal = self._principal.model_copy(update={"runtime_budget_context": budget_context})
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
            stream=request.stream,
            verbose=True,
            regenerate_after_user_part_id=request.regenerate_after_user_part_id,
        )
        response = await self._agent_chat_func(
            request=payload,
            id=agent_id,
            current_user=principal,
            credentials=None,
        )
        if isinstance(response, StreamingResponse):
            async for event in _iter_sse_response_events(response):
                self._capture_conversation_id(event)
                yield event
            return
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

    def _capture_conversation_id(self, event: dict[str, Any]) -> None:
        content = event.get("content")
        if not isinstance(content, dict):
            return
        conversation_id = content.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            self.last_conversation_id = conversation_id


async def _iter_sse_response_events(response: StreamingResponse) -> AsyncIterator[dict[str, Any]]:
    """Decode the in-process chat SSE response back into public event dictionaries."""
    buffer = ""
    async for chunk in response.body_iterator:
        if isinstance(chunk, bytes):
            buffer += chunk.decode("utf-8")
        elif isinstance(chunk, str):
            buffer += chunk
        else:
            buffer += str(chunk)
        buffer = buffer.replace("\r\n", "\n").replace("\r", "\n")
        while "\n\n" in buffer:
            frame, buffer = buffer.split("\n\n", 1)
            event = _decode_sse_frame(frame)
            if event is not None:
                yield event
    if buffer.strip():
        event = _decode_sse_frame(buffer)
        if event is not None:
            yield event


def _decode_sse_frame(frame: str) -> dict[str, Any] | None:
    data_lines: list[str] = []
    for raw_line in frame.splitlines():
        if not raw_line or raw_line.startswith(":"):
            continue
        if raw_line == "data":
            data_lines.append("")
            continue
        if raw_line.startswith("data:"):
            value = raw_line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)
    if not data_lines:
        return None
    payload = json.loads("\n".join(data_lines))
    return payload if isinstance(payload, dict) else {"content": payload}
