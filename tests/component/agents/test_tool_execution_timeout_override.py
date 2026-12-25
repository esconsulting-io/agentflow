"""A per-agent ``execution_timeout`` assignment bounds a code-defined tool call through the agent tool path."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.context.tool_context import clear_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService

TOOL_NAME = "slow_lookup"


@pytest.fixture(autouse=True)
def _timeout_override_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4"}), tenant_id="tenant-a")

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


async def _run_slow_tool(
    assignment_config: dict[str, object] | None, *, finishes: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run one ``slow_lookup`` call through the agent and return the tool results the model saw next.

    A tool that does not finish waits forever, so only a timeout can end it.
    """
    progress: list[str] = []

    async def slow_lookup() -> dict[str, bool]:
        progress.append("started")
        if not finishes:
            await asyncio.Event().wait()
        progress.append("finished")
        return {"finished": True}

    tool_call = SimpleNamespace(id=str(uuid4()), function=SimpleNamespace(name=TOOL_NAME, arguments=json.dumps({})))
    llm_service = MockLLMService(responses=[None, "Done."], tool_calls_responses=[[tool_call], []])
    agent = Agent(
        name="ExecutionTimeoutAgent",
        llm_service=llm_service,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    agent.register_tool(Tool(name=TOOL_NAME, description="Slow lookup.", func=slow_lookup))
    if assignment_config is not None:
        agent.tool_manager.apply_assignment_policies("agent-id", {TOOL_NAME: assignment_config})

    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="contoso", user_id=canonical_test_user_id("exec-timeout"))
    try:
        async for _event in agent.run(
            input="Run the slow lookup",
            conversation_history=[],
            request_context=RuntimeContext(
                memory_enabled=False,
                agent_invocation_mode=AgentInvocationMode.DIRECT,
                context_snapshots={agent.name: {}},
            ),
        ):
            pass
    finally:
        clear_context()
    tool_results = [
        json.loads(message["content"])
        for message in llm_service.calls_made[-1]["messages"]
        if message["role"] == "tool" and message["tool_call_id"] == tool_call.id
    ]
    return tool_results, progress


async def test_assignment_execution_timeout_bounds_python_tool_call() -> None:
    tool_results, progress = await _run_slow_tool({"execution_timeout": 0.05}, finishes=False)

    assert [
        (result["error_type"], result["error_info"]["details"]["timeout_seconds"], result["retryable"])
        for result in tool_results
    ] == [("TIMEOUT", 0.05, False)]
    assert progress == ["started"]


async def test_python_tool_without_assignment_timeout_runs_under_its_own_timeout() -> None:
    tool_results, progress = await _run_slow_tool(None, finishes=True)

    assert tool_results == [{"finished": True}]
    assert progress == ["started", "finished"]
