"""M4: ``Executable._aggregate_deltas`` must not JSON-reparse agent text.

Agents and sub-agents stream a markdown answer (``content_type`` defaults
to markdown for those roles), so running ``safe_json_loads`` over the full
joined answer on every root run is wasted work. Tools and sub-tools
legitimately stream JSON results, so the reparse must stay for them,
behaving exactly as before.
"""

from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest

from agentflow_core.execution.executable import Executable
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.models.executable import Event, EventType, ExecutionContext


class _MultiDeltaExecutable(Executable):
    """Streams two string deltas so ``_aggregate_deltas`` takes the
    all-strings join branch (the only branch that ever called the JSON
    reparser)."""

    _role = ExecutionType.AGENT

    def __init__(self, *, name: str, parts: tuple[str, str]) -> None:
        super().__init__(name=name)
        self._parts = parts

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        for part in self._parts:
            yield Event.delta(
                call_id=context.call_id,
                content=part,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
            )


class _AgentExecutable(_MultiDeltaExecutable):
    _role = ExecutionType.AGENT


class _SubAgentExecutable(_MultiDeltaExecutable):
    _role = ExecutionType.SUB_AGENT


class _ToolExecutable(_MultiDeltaExecutable):
    _role = ExecutionType.TOOL


class _SubToolExecutable(_MultiDeltaExecutable):
    _role = ExecutionType.SUB_TOOL


async def _final_result(executable: Executable) -> object:
    end_event = None
    async for event in executable.run(input="hi", stream=True, verbose=True, call_id="c"):
        if event.type == EventType.END:
            end_event = event
    assert end_event is not None
    assert isinstance(end_event.content, dict)
    return end_event.content["result"]


@pytest.mark.asyncio
async def test_agent_markdown_answer_is_not_json_reparsed():
    """An agent that streams a JSON-looking string still returns the raw
    joined string AND never invokes the JSON parser."""
    agent = _AgentExecutable(name="a", parts=('{"answer":', ' "42"}'))

    with patch("agentflow_core.execution.executable.safe_json_loads") as parser:
        result = await _final_result(agent)

    parser.assert_not_called()
    assert result == '{"answer": "42"}'


@pytest.mark.asyncio
async def test_sub_agent_markdown_answer_is_not_json_reparsed():
    sub_agent = _SubAgentExecutable(name="sa", parts=("# Title\n", "body text"))

    with patch("agentflow_core.execution.executable.safe_json_loads") as parser:
        result = await _final_result(sub_agent)

    parser.assert_not_called()
    assert result == "# Title\nbody text"


@pytest.mark.asyncio
async def test_agent_empty_string_deltas_are_joined_with_markdown_answer():
    agent = _AgentExecutable(name="a-empty", parts=("", "visible answer"))

    with patch("agentflow_core.execution.executable.safe_json_loads") as parser:
        result = await _final_result(agent)

    parser.assert_not_called()
    assert result == "visible answer"


@pytest.mark.asyncio
async def test_agent_all_empty_string_deltas_return_empty_string():
    agent = _AgentExecutable(name="a-all-empty", parts=("", ""))

    with patch("agentflow_core.execution.executable.safe_json_loads") as parser:
        result = await _final_result(agent)

    parser.assert_not_called()
    assert result == ""


@pytest.mark.asyncio
async def test_tool_json_result_is_still_parsed():
    """Tool results legitimately stream JSON — the reparse must still run
    and the dict must be returned unchanged."""
    tool = _ToolExecutable(name="t", parts=('{"rows": [1, ', "2, 3]}"))

    with patch(
        "agentflow_core.execution.executable.safe_json_loads",
        wraps=__import__("agentflow_core.utils.serialization", fromlist=["safe_json_loads"]).safe_json_loads,
    ) as parser:
        result = await _final_result(tool)

    parser.assert_called_once()
    assert result == {"rows": [1, 2, 3]}


@pytest.mark.asyncio
async def test_sub_tool_json_result_is_still_parsed():
    sub_tool = _SubToolExecutable(name="st", parts=('{"ok":', " true}"))

    with patch(
        "agentflow_core.execution.executable.safe_json_loads",
        wraps=__import__("agentflow_core.utils.serialization", fromlist=["safe_json_loads"]).safe_json_loads,
    ) as parser:
        result = await _final_result(sub_tool)

    parser.assert_called_once()
    assert result == {"ok": True}


@pytest.mark.asyncio
async def test_tool_non_json_text_falls_back_to_joined_string():
    """A tool that streams plain text (not valid JSON) still falls back to
    the joined string, exactly as before the role gate."""
    tool = _ToolExecutable(name="t2", parts=("plain ", "text result"))

    result = await _final_result(tool)

    assert result == "plain text result"
