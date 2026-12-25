"""A delegated turn closes its sub-agent runner deterministically, in the Context that owns each binding.

The chat turn runs through the real chat endpoint implementation, tool executor, sub-agent dispatch and PostgreSQL
with only the LLM scripted. The tool executor drives each sub-agent step in its own task, so a binding held across a
``yield`` or a runner left for garbage collection surfaces as an asyncio "different Context" failure.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import sys
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app import agent_chat_execution
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("platform_credentials")]

_QUESTION = "Summarize the open renewals for this quarter."
_CHILD_QUERY = "List the renewals that close this quarter."


def _newest_user_text(messages: list[dict]) -> str:
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


class _DelegateOnceLLM(MockLLMService):
    """The root delegates to ResearchAgent once and then answers; the child answers directly."""

    def __init__(self) -> None:
        super().__init__()
        self.delegation_id = f"call_child_{uuid4().hex}"
        self.child_turns = 0
        self.root_turns = 0

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            return "Renewals", None  # conversation title
        if _CHILD_QUERY in _newest_user_text(messages):
            self.child_turns += 1
            return "child done", None
        self.root_turns += 1
        if self.root_turns > 1:
            return "root done", None
        arguments = json.dumps({"message": _CHILD_QUERY, "blocking": True})
        call = SimpleNamespace(
            id=self.delegation_id, function=SimpleNamespace(name="ResearchAgent", arguments=arguments)
        )
        return None, [call]


async def test_a_delegated_turn_closes_the_sub_agent_runner_without_a_cross_context_binding_reset(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delegated sub-agent's ``Agent.run`` is left for garbage collection instead of being closed with
    its runner, or resets its response-root binding from a task other than the one that set it, which asyncio reports
    as a ``ValueError`` about a token "created in a different Context"."""
    loop = asyncio.get_running_loop()
    loop_failures: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, failure: loop_failures.append(failure))
    garbage_finalized: list[str] = []
    previous_hooks = sys.get_asyncgen_hooks()

    def _record_garbage_finalized(agen: Any) -> None:
        garbage_finalized.append(agen.__qualname__)
        previous_hooks.finalizer(agen)

    sys.set_asyncgen_hooks(firstiter=previous_hooks.firstiter, finalizer=_record_garbage_finalized)
    try:
        register_runtime_catalog_modules()
        db = await get_database()
        await bootstrap_tenant(db)
        agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
        assert agent is not None
        monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
        llm = _DelegateOnceLLM()
        ServiceRegistry.register("llm_service", llm)
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id(f"runner-close-{uuid4().hex}"),
            tenant_name=os.environ["TENANT"],
        )

        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(message=_QUESTION, message_id=f"message_{uuid4().hex}", stream=False, debug=True),
            id=agent.id,
            current_user=principal,
            credentials=None,
        )

        # Unclosed async generators are finalized on GC by a loop task; give any such task the chance to run and be
        # reported before asserting none was.
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
        gc.collect()
    finally:
        sys.set_asyncgen_hooks(*previous_hooks)
        loop.set_exception_handler(previous_handler)

    assert llm.child_turns == 1
    parts = await ConversationService.get_conversation_parts(response["conversation_id"], limit=None)
    (child_response,) = [
        part for part in parts if part.part_type == "sub_agent_response" and part.call_id == llm.delegation_id
    ]
    assert child_response.status == "completed"
    close_phases = [
        part
        for part in parts
        if (part.extra_metadata or {}).get("phase_name") == "close_tool_runner"
        and (part.input_data or {}).get("tool_call_id") == llm.delegation_id
    ]
    assert [part.status for part in close_phases] == ["completed"]
    assert [failure.get("exception") or failure.get("message") for failure in loop_failures] == []
    assert [name for name in garbage_finalized if name in {"Agent.run", "SubAgent.execute_as_tool"}] == []
