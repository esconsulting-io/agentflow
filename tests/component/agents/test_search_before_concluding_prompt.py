"""The search-before-concluding guidance reaches the model on both sides of a delegation.

Defect caught: a root agent that answers "not found" after checking one source, reports
correspondence-only facts as confirmed, or stops short of the obvious next step, and child
agents that return prose facts without saying where each came from or that act on the
root-only next-step rule, which contradicts the delegated overlay's "do not add unrequested
summaries or recommendations". The root's seeded (system-default) prompt composition must
carry the three rules, and a child run under the delegated context the root hands it must
carry the provenance line of the delegated overlay and not the next-step rule. Both sides
must carry the parallel-search rule: tool calls chained one source at a time across a
delegation are what pushed hard cross-source questions into 600 s timeouts.
"""

from __future__ import annotations

import pytest

from framework.agents import agent as agent_module
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.models.enums import ExecutionType
from framework.prompts.catalog import build_prompt_block_catalog, default_prompt_block_ids
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.component, pytest.mark.regression]

_ROOT_DB_ID = "search-before-concluding-root-db-id"
_NEXT_STEP_RULE = "take the obvious next read-only step"
_PARALLEL_SEARCH_RULE = "search those sources in the same batch"
_ROOT_RULES = (
    "until you have checked every source that could reasonably contain it",
    "Distinguish system-of-record facts from information reported",
    _NEXT_STEP_RULE,
    _PARALLEL_SEARCH_RULE,
)


def _system_content(llm: MockLLMService) -> str:
    (call,) = llm.calls_made
    return str(call["messages"][0]["content"])


async def _run(agent: Agent, request_context: RuntimeContext) -> None:
    async for _ in agent.run(input="Give me an update on my meeting with Acme.", request_context=request_context):
        pass


@pytest.mark.asyncio
async def test_root_request_carries_search_rules_and_delegated_request_carries_provenance_without_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_guardrails(_agent_id: str | None) -> GuardrailExecutionPlan:
        return GuardrailExecutionPlan()

    # The root is DB-registered so its seeded prompt config applies; guardrail rows are out of scope here.
    monkeypatch.setattr(agent_module, "resolve_guardrail_execution_plan", _no_guardrails)
    root_llm = MockLLMService(responses=["Here is the meeting."], tool_calls_responses=[[]])
    child_llm = MockLLMService(responses=["Found in an email dated 2026-09-01."], tool_calls_responses=[[]])
    root = Agent(name="SearchBeforeConcludingRoot", llm_service=root_llm, enable_reflection=False, max_turns=1)
    root._db_agent_id = _ROOT_DB_ID
    child = SubAgent(name="SearchBeforeConcludingChild", llm_service=child_llm, enable_reflection=False, max_turns=1)
    seeded_block_ids = default_prompt_block_ids(
        build_prompt_block_catalog(agent_name=root.name, role=ExecutionType.AGENT)
    )
    root_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        context_snapshots={root.name: None, child.name: None},
        prompt_configs={_ROOT_DB_ID: {"block_ids": seeded_block_ids}},
    )

    await _run(root, root_context)
    await _run(child, root_context.for_child_agent())

    root_system = _system_content(root_llm)
    for rule in _ROOT_RULES:
        assert rule in root_system
    child_system = _system_content(child_llm)
    assert '<agent_invocation mode="delegated">' in child_system
    assert "Attribute each fact you return to its source" in child_system
    assert _PARALLEL_SEARCH_RULE in child_system
    assert _NEXT_STEP_RULE not in child_system
