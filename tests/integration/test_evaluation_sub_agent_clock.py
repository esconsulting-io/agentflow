"""Delegated agents of an eval-environment turn see the environment's frozen clock, not the wall clock.

Each turn runs through the real chat endpoint implementation, tool executor, sub-agent dispatch and PostgreSQL; only
the LLM is scripted. The root agent delegates to ResearchAgent, which delegates again to DefaultSubAgent.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from types import SimpleNamespace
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
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.evals.reference import CORE_EVAL_REFERENCE_DATETIME
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_QUESTION = "Which of my accounts renew in the next 60 days?"
_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_GRANDCHILD_QUERY = "Research renewal dates for the accounts."
_SENT_AT = re.compile(r'<sent_at utc="([^"]+)"/>')


def _newest_user_text(messages: list[dict]) -> str:
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


class _DelegatingLLM(MockLLMService):
    """Root delegates to ResearchAgent, which delegates to DefaultSubAgent; records each agent's anchor."""

    def __init__(self) -> None:
        super().__init__()
        self.anchors: dict[str, str] = {}
        self.delegation_ids = {"root": f"call_child_{uuid4().hex}", "child": f"call_grandchild_{uuid4().hex}"}

    def _delegate(self, tool_name: str, call_id: str, query: str, tools) -> tuple[None, list[SimpleNamespace]]:
        assert tool_name in {tool["function"]["name"] for tool in tools}
        arguments = json.dumps({"message": query, "blocking": True})
        return None, [SimpleNamespace(id=call_id, function=SimpleNamespace(name=tool_name, arguments=arguments))]

    def _get_intelligent_response(self, messages, tools):
        newest = _newest_user_text(messages)
        if not tools:
            return "Account renewals", None  # conversation title
        agent = "grandchild" if _GRANDCHILD_QUERY in newest else "child" if _CHILD_QUERY in newest else "root"
        (self.anchors[agent],) = _SENT_AT.findall(newest)
        if messages[-1].get("role") == "tool" or agent == "grandchild":
            return f"{agent} done", None
        if agent == "root":
            return self._delegate("ResearchAgent", self.delegation_ids["root"], _CHILD_QUERY, tools)
        return self._delegate("DefaultSubAgent", self.delegation_ids["child"], _GRANDCHILD_QUERY, tools)


@pytest.mark.parametrize("eval_environment", ["generic", None])
async def test_delegated_agents_share_the_conversation_clock(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
    eval_environment: str | None,
) -> None:
    """Fails when a delegated agent of an eval-environment turn -- at any depth -- is stamped with the wall clock
    while the root turn and the inherited eval guidance say the date is the environment's frozen reference moment,
    or when an ordinary conversation stops reading the wall clock."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    llm = _DelegatingLLM()
    ServiceRegistry.register("llm_service", llm)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-sub-agent-clock-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )

    before = datetime.now(timezone.utc).replace(microsecond=0)
    response = await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(message=_QUESTION, message_id=f"message_{uuid4().hex}", stream=False),
        id=agent.id,
        current_user=principal,
        credentials=None,
        evaluation=EvalChatContext(environment=eval_environment),
    )
    after = datetime.now(timezone.utc)

    parts = await ConversationService.get_conversation_parts(response["conversation_id"], limit=None)
    user_parts = {part.parent_call_id: part.started_at for part in parts if part.part_type == "user"}
    persisted = {
        name: user_parts[parent_call_id].replace(tzinfo=timezone.utc)
        for name, parent_call_id in (
            ("root", None),
            ("child", llm.delegation_ids["root"]),
            ("grandchild", llm.delegation_ids["child"]),
        )
    }
    rendered = {name: datetime.fromisoformat(anchor) for name, anchor in llm.anchors.items()}

    if eval_environment is not None:
        frozen = dict.fromkeys(("root", "child", "grandchild"), CORE_EVAL_REFERENCE_DATETIME)
        assert rendered == frozen
        assert persisted == frozen
    else:
        assert sorted(rendered) == ["child", "grandchild", "root"]
        for name, moment in rendered.items():
            assert before <= moment <= after, name
            assert moment == persisted[name].replace(microsecond=0), name
