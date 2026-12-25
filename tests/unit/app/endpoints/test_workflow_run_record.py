"""Workflow run records retain calls from long runs."""

from types import SimpleNamespace

from agentflow_core.app.endpoints.chat_replay import _workflow_run_tool_calls


def test_run_record_retains_calls_beyond_two_hundred() -> None:
    parts = [
        SimpleNamespace(
            seq=index,
            call_id=f"call_{index}",
            tool_name=f"tool_{index}",
            status="completed",
            part_type="tool_response",
        )
        for index in range(201)
    ]

    calls = _workflow_run_tool_calls(parts)

    assert len(calls) == 201
    assert calls[-1] == {"name": "tool_200", "status": "completed"}
