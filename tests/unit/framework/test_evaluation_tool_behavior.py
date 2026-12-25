"""Protect mixed tool execution and saved response identity across delegation/jobs."""

from typing import Any

from pydantic import ValidationError
import pytest

from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.tool_behavior import EvaluationToolMock, tool_contract_hash, validate_tool_mock
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.tools.mcp_runtime import McpTool
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.unit.framework.test_mcp_runtime import _config


def saved(tool: Tool, response: Any) -> dict[str, Any]:
    return EvaluationToolMock(
        tool_id=str(tool.id), tool_name=tool.name, contract_hash=tool_contract_hash(tool), response=response
    ).model_dump(mode="json")


async def call(tool: Tool, request: RuntimeContext, arguments: dict[str, Any]) -> list[Any]:
    return [
        event
        async for event in tool.run(
            input=arguments,
            runtime=build_tool_runtime_context(call_id="tool-behavior-call", request_context=request),
            stream=True,
        )
    ]


async def test_saved_response_repeats_without_remote_io_and_unmocked_tool_stays_live(monkeypatch):
    response = {
        "content": [{"type": "text", "text": "Fixture response"}],
        "isError": False,
        "structuredContent": {"count": 7},
        "_meta": {"version": "original"},
    }
    tool = McpTool(
        name="mcp_example_read",
        description="Read count",
        mcp_config=_config(
            input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": ["limit"],
                "additionalProperties": False,
            },
            output_schema={"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]},
        ),
    )

    async def forbidden():
        raise AssertionError("A saved response must never resolve credentials or an MCP server")

    monkeypatch.setattr(tool, "_resolve_server", forbidden)
    request = RuntimeContext(memory_enabled=True, eval_tool_mocks=[saved(tool, response)])
    # Cross both delegation and queued-tool serialization, as in the real executor.
    restored = ToolRuntimeSnapshot.from_payload(
        ToolRuntimeSnapshot.from_request_context(
            RuntimeContext.from_payload(request.to_payload()).for_child_agent()
        ).to_payload()
    ).to_request_context()
    first = await call(tool, restored, {"limit": 1})
    second = await call(tool, restored, {"limit": 99})
    assert first[-1].content["result"] == response
    assert second[-1].content["result"] == response
    live_calls = []

    async def live(value: str) -> str:
        live_calls.append(value)
        return "live:" + value

    live_tool = Tool(name="safe_live_tool", description="Safe", func=live)
    events = await call(live_tool, restored, {"value": "real"})
    assert events[-1].content["result"] == "live:real"
    assert live_calls == ["real"]
    # Normal calls after the eval have no mock policy.
    assert RuntimeContext(memory_enabled=True).eval_tool_mocks == []


async def test_stale_or_invalid_mock_never_falls_back_to_real_implementation():
    calls = []

    async def live(value: int) -> dict[str, int]:
        calls.append(value)
        return {"count": value}

    tool = Tool(name="read_count", description="Read", func=live)
    mock = saved(tool, {"count": 2})
    stale = await call(
        tool, RuntimeContext(memory_enabled=True, eval_tool_mocks=[{**mock, "contract_hash": "0" * 64}]), {"value": 1}
    )
    assert any(event.type.value == "error" and event.content["error_type"] == "ValueError" for event in stale)
    events = await call(tool, RuntimeContext(memory_enabled=True, eval_tool_mocks=[mock]), {"value": "not-an-integer"})
    assert any(event.type.value == "error" for event in events)
    assert calls == []
    with pytest.raises(ValidationError):
        EvaluationQuestionInput.model_validate(
            {"turns": [{"question": "Read", "expected_answer": "2"}], "tool_mocks": [mock, mock]}
        )
    malformed = EvaluationToolMock.model_validate({**mock, "response": "wrong output type"})
    from jsonschema.exceptions import ValidationError as SchemaError

    with pytest.raises(SchemaError):
        validate_tool_mock(malformed, tool)


def test_mock_schema_validation_does_not_fetch_external_references():
    tool = McpTool(
        name="mcp_external_schema",
        description="External schema",
        mcp_config=_config(output_schema={"type": "object", "$ref": "https://example.invalid/result.schema.json"}),
    )
    mock = EvaluationToolMock.model_validate(saved(tool, {"content": [], "structuredContent": {}}))
    with pytest.raises(ValueError, match="self-contained tool schema"):
        validate_tool_mock(mock, tool)
