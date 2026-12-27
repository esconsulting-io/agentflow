"""Verified channel actors enter the shared native turn service through one runtime."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from agentflow_core.app.agent_chat_execution import start_agent_chat
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.budget.contributed_context import attach_budget_actor, resolve_budget_context
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.channels.runtime import ChannelRuntimeRequest
from agentflow_core.chat_runs.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from agentflow_core.database.base import SLACK_THREAD_ORIGIN_TYPE
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.budget_context import BudgetGuardrailIdentity
from agentflow_core.streaming.agent_events import AgentEventStream
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.principal_ref import SLACK_BOT_PROVIDER, is_chat_bot_principal, parse_canonical_principal_id

AgentChatFunc = Callable[..., Awaitable[JsonObject | AgentEventStream]]


class AgentFlowChannelRuntimeService:
    """Share canonical actor, charged-principal and native start ownership across channels.

    Verification/linking and platform output remain the integration's responsibility.
    The integration supplies its existing bot provider and guardrail source version;
    this service grants no new bot spending eligibility or request bearer.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        bot_provider: str,
        budget_source_version: str,
        principal_user_id: str,
        email: str | None = None,
        name: str | None = None,
        charged_principal_id: str | None = None,
        peer_conversation_id: str | None = None,
        agent_chat_func: AgentChatFunc = start_agent_chat,
    ) -> None:
        identity = parse_canonical_principal_id(principal_user_id)
        self._peer_conversation_id = peer_conversation_id
        if identity.kind != "human" and not (
            bot_provider == SLACK_BOT_PROVIDER
            and peer_conversation_id
            and charged_principal_id is not None
            and principal_user_id != charged_principal_id
            and is_chat_bot_principal(principal_user_id, tenant_id=tenant_id, provider=bot_provider)
        ):
            raise ValueError("Channel runtime principal must be human or a distinct peer bot in this tenant")
        self._principal = AuthenticatedPrincipal(
            identity=identity,
            credential_identity=identity,
            email=email,
            tenant_name=tenant_id,
            name=name,
        )
        self._agent_chat_func = agent_chat_func
        if charged_principal_id is not None and not is_chat_bot_principal(
            charged_principal_id, tenant_id=tenant_id, provider=bot_provider
        ):
            raise ValueError("Charged channel bot must match its provider and runtime tenant")
        self._charged_principal_id = charged_principal_id
        self._budget_source_version = budget_source_version
        self.last_conversation_id: str | None = None

    async def run_turn(self, request: ChannelRuntimeRequest) -> JsonObject | AgentEventStream:
        """Start the verified channel input with its exact actor and funding context."""
        set_current_tenant(self._principal.tenant_name)
        agent_id = await resolve_agent_db_id_by_name_or_id(request.agent_ref)
        if agent_id is None:
            raise RuntimeError(f"Channel runtime agent ref '{request.agent_ref}' could not be resolved for tenant")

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
                        source_version=self._budget_source_version,
                    ),
                }
            )
            budget_context = attach_budget_actor(principal=actor, context=budget_context)
        principal = self._principal.model_copy(update={"runtime_budget_context": budget_context})
        if principal.is_machine:
            # A verified peer may only enter the existing thread of its receiving installation.
            if (
                request.origin_type != SLACK_THREAD_ORIGIN_TYPE
                or not self._peer_conversation_id
                or request.conversation_id != self._peer_conversation_id
                or not self._charged_principal_id
                or not request.origin_metadata
                or request.origin_metadata.get("slack_bot_id")
                != parse_canonical_principal_id(self._charged_principal_id).subject
                or request.regenerate_after_user_part_id is not None
            ):
                raise ValueError("Slack peer turn must match its verified thread and receiving bot")
            principal = principal.model_copy(update={"token_scopes": (MACHINE_AGENT_CHAT_SCOPE,)})
        payload = BaseAgentRequest(
            **request.model_dump(exclude={"agent_ref", "stream"}, exclude_unset=True),
            stream=request.stream,
            verbose=True,
        )
        response = await self._agent_chat_func(
            request=payload,
            id=agent_id,
            current_user=principal,
            credentials=None,
        )
        if not isinstance(response, (dict, AgentEventStream)):
            raise RuntimeError("Channel chat returned an unsupported response")
        if isinstance(response, dict):
            conversation_id = response.get("conversation_id")
            self.last_conversation_id = (
                conversation_id if isinstance(conversation_id, str) and conversation_id else None
            )
        return response

    async def stream_turn(self, request: ChannelRuntimeRequest) -> AsyncIterator[JsonObject]:
        """Deliver native public events while owning the subscriber's source and capacity."""
        response = await self.run_turn(request)
        if isinstance(response, AgentEventStream):
            async with aclosing(response) as events:
                async for event in events:
                    self._capture_conversation_id(event)
                    yield event
            return
        events = response.get("events")
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    yield event
        elif isinstance(response.get("assistant_message"), str):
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
