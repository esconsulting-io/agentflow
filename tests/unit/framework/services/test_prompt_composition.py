"""Prompt attribution must not mistake injected user-role runtime context for system text."""

import pytest

from agentflow_core.workers.prompt_composition_service import estimate_prompt_composition


def test_runtime_and_history_growth_does_not_inflate_system_or_tool_estimates():
    system = [{"role": "system", "content": "Be helpful."}, {"role": "developer", "content": "Use tools."}]
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}]
    short = estimate_prompt_composition(
        model="openai/gpt-5.4", messages=[*system, {"role": "user", "content": "Hi"}], tools=tools
    )
    longer = estimate_prompt_composition(
        model="openai/gpt-5.4",
        messages=[
            *system,
            {"role": "user", "content": "<turn_context>" + "runtime context " * 100 + "</turn_context>"},
            {"role": "assistant", "content": "Prior response."},
            {"role": "tool", "tool_call_id": "search_1", "content": "Result " * 100},
        ],
        tools=tools,
    )
    assert short["status"] == longer["status"] == "available"
    assert longer["system_tokens"] == short["system_tokens"] > 0
    assert longer["tool_tokens"] == short["tool_tokens"] > 0
    assert longer["conversation_tokens"] > short["conversation_tokens"]
    no_tools = estimate_prompt_composition(model="openai/gpt-5.4", messages=system, tools=None)
    assert no_tools["tool_tokens"] == 0


@pytest.mark.parametrize(
    "model,messages,reason",
    [
        ("unknown/not-a-real-model", [{"role": "user", "content": "Hi"}], "unknown_model"),
        (
            "openai/gpt-5.4",
            [{"role": "user", "content": [{"type": "attachment_image", "file_id": "image"}]}],
            "media_not_retained",
        ),
    ],
)
def test_unobservable_inputs_reduce_coverage_instead_of_becoming_zero_counts(model, messages, reason):
    assert estimate_prompt_composition(model=model, messages=messages, tools=None) == {
        "version": 1,
        "status": "unavailable",
        "reason": reason,
    }
