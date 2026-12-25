import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.prompts.block_registry import PromptContext


async def test_prepare_run_binds_tools_before_propagating_request_context_failures(monkeypatch):
    agent = Agent(name="ContextStrictAgent")
    context = ExecutionContext(call_id="root_call", root_call_id="root_call")

    async def _raise_context_error(_request_context, _context):
        assert PromptContext.current(agent_name=agent.name).available_tool_names == frozenset({"bound_tool"})
        raise RuntimeError("context snapshot contract drift")

    monkeypatch.setattr(
        agent,
        "_resolve_selected_tool_definitions",
        lambda *_args, **_kwargs: [{"type": "function", "function": {"name": "bound_tool"}}],
    )
    monkeypatch.setattr(agent, "prepare_request_context", _raise_context_error)

    with pytest.raises(RuntimeError, match="context snapshot contract drift"):
        await agent._prepare_run(
            input="hello",
            context=context,
            execution_start=0.0,
            max_turns=None,
            model=None,
            temperature=None,
            max_tokens=None,
            top_p=None,
            frequency_penalty=None,
            presence_penalty=None,
            response_format=None,
            verbosity=None,
            reasoning=None,
            reasoning_summary=None,
            selected_tools=None,
            request_context=RuntimeContext(memory_enabled=True, runtime_prompt_blocks={"x": "y"}),
            history_preloaded=True,
        )


@pytest.mark.parametrize("saved,search", [(False, True), (True, False), (False, False), (True, True)])
async def test_run_bounds_reused_memory_policy_before_building_prompt(monkeypatch, saved, search):
    agent = Agent(name="MemoryConsentAgent")
    context = ExecutionContext(call_id="root_call", root_call_id="root_call")
    cached = [
        {
            "id": "memory-1",
            "content": "Private remembered fact",
            "source_conversation_id": None,
            "scope": "user",
            "agent_id": None,
        }
    ]
    request = RuntimeContext(
        memory_enabled=saved,
        chat_search_enabled=search,
        archival_recall_items=cached,
        memory_policy=MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True),
    )

    async def inspect_prompt_context(resolved, _context):
        assert resolved.memory_policy.include_user_core is saved
        assert resolved.memory_policy.archival_auto_recall is saved
        assert resolved.memory_policy.conversation_auto_recall is search
        assert resolved.archival_recall_items == (cached if saved else [])
        raise RuntimeError("verified privacy boundary")

    monkeypatch.setattr(agent, "_resolve_selected_tool_definitions", lambda *_a, **_k: [])
    monkeypatch.setattr(agent, "prepare_request_context", inspect_prompt_context)
    with pytest.raises(RuntimeError, match="verified privacy boundary"):
        await agent._prepare_run(
            input="hello",
            context=context,
            execution_start=0.0,
            max_turns=None,
            model=None,
            temperature=None,
            max_tokens=None,
            top_p=None,
            frequency_penalty=None,
            presence_penalty=None,
            response_format=None,
            verbosity=None,
            reasoning=None,
            reasoning_summary=None,
            selected_tools=None,
            request_context=request,
            history_preloaded=True,
        )
    assert request.archival_recall_items == cached
    assert request.memory_policy.conversation_auto_recall is True
