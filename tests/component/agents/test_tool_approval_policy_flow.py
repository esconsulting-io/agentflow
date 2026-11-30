"""Regression coverage for structured approval through the agent tool path."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from framework.agents.agent import Agent
from framework.context.tool_context import clear_context
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.approval_artifacts import install_approval_artifact_store
from tests.utils.mock_services import MockLLMService


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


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

    monkeypatch.setattr("framework.agents.agent.resolve_tenant_model", resolve_model)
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
