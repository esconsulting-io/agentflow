import pytest

from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import ExecutionContext


@pytest.mark.asyncio
async def test_prepare_run_propagates_request_context_failures(monkeypatch):
    agent = Agent(name="ContextStrictAgent")
    context = ExecutionContext(call_id="root_call", root_call_id="root_call")

    async def _raise_context_error(_request_context, _context):
        raise RuntimeError("context snapshot contract drift")

    monkeypatch.setattr(agent, "_prepare_request_context", _raise_context_error)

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
            verbosity=None,
            reasoning_effort=None,
            reasoning_summary=None,
            enable_planning=None,
            enable_reflection=None,
            selected_tools=None,
            mcp_use_user_credential=None,
            request_context=RuntimeContext(runtime_prompt_blocks={"x": "y"}),
            capability_query=None,
            conversation_history_seq_map=None,
            history_preloaded=True,
            preloaded_last_response=None,
            last_response_prechecked=True,
            allow_background_cold_start_summary=False,
        )
