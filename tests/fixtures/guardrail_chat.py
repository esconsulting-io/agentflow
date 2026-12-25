"""Real chat turns for the guardrail integration suites.

Turns run through the chat endpoint implementation, the tool executor, sub-agent dispatch, the follow-up service, the
run records and ``GET /conversations/{id}/messages`` on a disposable tenant. A suite scripts the agent LLM and the
guardrail model call; nothing else is replaced.
"""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import uuid4

import pytest

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.app import agent_chat_execution
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.guardrails import llm_evaluator
from agentflow_core.guardrails.llm_evaluator import GuardrailModelResponse
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.guardrail_conversations import conversation_messages
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)

CLEAR_VERDICT: dict[str, Any] = {"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": []}


def block_verdict(guardrail_id: str, evidence: str = "Matched the policy.") -> dict[str, Any]:
    return {"state": 1, "label": "Policy", "evidence": evidence, "triggered_guardrail_ids": [guardrail_id]}


class GuardrailModel:
    """Records each evaluated target and answers with the scripted verdicts or failures, then ``clear``."""

    def __init__(self, *verdicts: dict[str, Any] | BaseException) -> None:
        self.targets: list[str] = []
        self.requests: list[list[dict[str, str]]] = []
        self._verdicts = list(verdicts)

    async def __call__(self, *, messages: list[dict[str, str]], **_kwargs: Any) -> GuardrailModelResponse:
        self.requests.append(messages)
        self.targets.append(messages[-1]["content"])
        verdict = self._verdicts.pop(0) if self._verdicts else CLEAR_VERDICT
        if isinstance(verdict, BaseException):
            raise verdict
        return GuardrailModelResponse(content=json.dumps(verdict), finish_reason="stop")

    def answer_next(self, verdict: dict[str, Any]) -> None:
        self._verdicts.append(verdict)

    def evaluated(self, text: str) -> int:
        return sum(1 for target in self.targets if json.dumps(text) in target or text in target)


class ChatHarness:
    """One user's chat turns against the disposable tenant with a scripted LLM and guardrail model."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, llm: Any, guardrail_model: Any) -> None:
        monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
        monkeypatch.setattr(llm_evaluator, "call_guardrail_model", guardrail_model)
        ServiceRegistry.register("llm_service", llm)
        self.tenant = os.environ["TENANT"]
        self.user_id = canonical_test_user_id(f"guardrail-chat-{uuid4().hex}")
        self.principal = authenticated_principal_fixture(user_id=self.user_id, tenant_name=self.tenant)

    async def respond(
        self, agent_id: str, question: str, conversation_id: str | None = None, **request: Any
    ) -> dict[str, Any]:
        """A non-streamed chat turn; returns the chat response once its background work has drained."""
        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(
                message=question,
                message_id=f"message_{uuid4().hex}",
                stream=False,
                conversation_id=conversation_id,
                **request,
            ),
            id=agent_id,
            current_user=self.principal,
            credentials=None,
        )
        await drain_background_tasks()
        return response

    async def chat(self, agent_id: str, question: str, conversation_id: str | None = None, **request: Any) -> str:
        """A non-streamed chat turn; returns its conversation id."""
        return (await self.respond(agent_id, question, conversation_id, **request))["conversation_id"]

    async def stream(self, agent_id: str, question: str, **request: Any) -> str:
        """A streamed chat turn; returns everything the client received."""
        response = await agent_chat_execution.execute_agent_chat(
            delivery=agent_turn_http_response,
            request=BaseAgentRequest(message=question, message_id=f"message_{uuid4().hex}", stream=True, **request),
            id=agent_id,
            current_user=self.principal,
            credentials=None,
        )
        chunks = [chunk if isinstance(chunk, str) else chunk.decode() async for chunk in response.body_iterator]
        await drain_background_tasks()
        return "".join(chunks)

    async def follow_up(self, conversation_id: str, prompt: str) -> None:
        set_full_context_fixture(None, self.tenant, self.user_id)
        await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt=prompt,
            seed_part_id=f"seed_{uuid4().hex}",
            trigger_type="goal_started",
            trigger_display="Goal started",
            call_id_prefix="hooks-followup",
            run_user_id=self.user_id,
        )
        await drain_background_tasks()

    async def reviews(self, conversation_id: str) -> list[dict[str, Any] | None]:
        """The guardrail review on each user message of the conversation, oldest first."""
        messages = await conversation_messages(self.tenant, self.user_id, conversation_id)
        return [message["guardrails"] for message in messages if message["role"] == "user"]


async def provision_tenant(db: PostgreSQLSessionPool) -> None:
    """Give a migrated tenant what provisioning a new one does: the current model defaults and the system catalog."""
    tenant = get_current_tenant()
    assert tenant is not None
    await TenantProvisioner().initialize_model_defaults(tenant)
    await bootstrap_tenant(db)


async def system_agents() -> tuple[Any, Any]:
    """The provisioned tenant's MainAgent and ResearchAgent."""
    db = await get_database()
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    research = await AgentDefinitionStore(db).get_agent_by_name("ResearchAgent")
    assert main is not None and research is not None
    return main, research


async def run_evaluations(conversation_id: str, *, source: str | None = None) -> list[dict[str, Any]]:
    """The guardrail evaluation records of the conversation's runs, oldest first, optionally of one run source."""
    runs = await ConversationService.list_runs(conversation_id, limit=None)
    return [
        run.metadata.get("guardrails", {}).get("evaluations", {})
        for run in reversed(runs)
        if source is None or run.metadata.get("source") == source
    ]


async def root_answers(conversation_id: str) -> list[tuple[str, dict[str, Any]]]:
    """The published root answers of the conversation, with their part metadata."""
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    return [
        (part.content, part.extra_metadata)
        for part in parts
        if part.part_type == "agent_text" and part.parent_call_id is None and part.extra_metadata.get("final_response")
    ]
