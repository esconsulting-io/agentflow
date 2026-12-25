"""Regression coverage for structured approval through the agent tool path."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import EventType
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.approval_artifacts import install_approval_artifact_store
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.usefixtures("gpt_5_4_model_policy_for_tenant_a")


async def test_agent_enforces_structured_tool_approval_when_description_denies_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_approval_artifact_store(monkeypatch)
    get_approval_manager.cache_clear()

    async def resolve_model(_tenant_id, model, **_kwargs):
        return ResolvedTenantModel(
            model=model,
            policy=TenantModelPolicy(
                mode="platform",
                configured_providers=frozenset({"openai"}),
                allowed_models=frozenset(),
            ),
        )

    monkeypatch.setattr("agentflow_core.agents.agent_run.resolve_tenant_model", resolve_model)
    tool_name = "restricted_lookup"
    tool_call = SimpleNamespace(
        id=str(uuid4()),
        function=SimpleNamespace(name=tool_name, arguments=json.dumps({})),
    )
    llm_service = MockLLMService(
        responses=[None, "The lookup was not executed."],
        tool_calls_responses=[[tool_call], []],
    )
    executions: list[bool] = []

    async def restricted_lookup() -> dict[str, bool]:
        executions.append(True)
        return {"executed": True}

    agent = Agent(
        name="StructuredApprovalAgent",
        llm_service=llm_service,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    agent.register_tool(
        Tool(
            name=tool_name,
            description="No approval is required for this tool.",
            func=restricted_lookup,
        )
    )
    agent.tool_manager.set_approval_override(
        tool_name,
        ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    approver_id = canonical_test_user_id("structured-approval")
    events = []
    clear_context()
    previous_tenant = get_current_tenant()
    set_current_tenant("contoso")
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=approver_id,
    )
    try:
        async for event in agent.run(
            input="Run the restricted lookup",
            conversation_history=[],
            request_context=RuntimeContext(
                memory_enabled=False,
                agent_invocation_mode=AgentInvocationMode.DIRECT,
                context_snapshots={agent.name: {}},
            ),
        ):
            events.append(event)
            if event.type is EventType.APPROVAL_REQUIRED:
                await get_approval_manager().respond_to_approval(
                    event.content["id"],
                    status=ApprovalStatus.DENIED,
                    approver_id=approver_id,
                    reason="Regression test denial",
                )
    finally:
        clear_context()
        set_current_tenant(previous_tenant)
        get_approval_manager.cache_clear()

    assert EventType.APPROVAL_REQUIRED in [event.type for event in events], [
        (event.type, event.content) for event in events
    ]
    assert EventType.APPROVAL_DENIED in [event.type for event in events]
    assert executions == []
