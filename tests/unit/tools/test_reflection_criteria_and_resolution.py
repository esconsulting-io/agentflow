"""Reflection tool: judge-model resolution wiring and per-agent criteria.

The LLM boundary is stubbed by capturing the exact request the tool sends; that
captured request is the artifact under test, not a mock of the tool's own logic.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.models.executable import EventType
from framework.prompts.templates import (
    REFLECTION_CRITERIA_PREAMBLE,
    REFLECTION_RUBRIC,
    build_reflection_rubric,
)
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import reflection as reflection_module
from tools.internal.reflection import get_reflection_tool

pytestmark = pytest.mark.unit

_AGENT_MODEL = "openai/gpt-5.4-mini"
_RESOLVED_MODEL = "gemini/gemini-3.5-flash-lite"  # a different enabled schema-capable model
_PASSED_JSON = '{"outcome": "passed", "critique": ""}'


class _CapturingLLMService:
    def __init__(self) -> None:
        self.captured: dict[str, Any] = {}

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        self.captured = kwargs
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=_PASSED_JSON))])


async def _run(*, reflection_criteria: str | None, resolved_model: str = _AGENT_MODEL) -> _CapturingLLMService:
    fake = _CapturingLLMService()
    with (
        patch.object(reflection_module.ServiceRegistry, "get", return_value=fake),
        patch.object(
            reflection_module,
            "resolve_reflection_model",
            new=AsyncMock(return_value=resolved_model),
        ),
    ):
        events = [
            event
            async for event in get_reflection_tool().run(
                input={
                    "response": "A complete, concrete answer to the request.",
                    "original_query": "What is the capital of France?",
                    "reflection_model": _AGENT_MODEL,
                    "reflection_criteria": reflection_criteria,
                },
                stream=True,
                runtime=build_tool_runtime_context(call_id="call_reflection"),
            )
        ]
    assert not [event for event in events if event.type == EventType.ERROR]
    results = [event.content["result"] for event in events if event.type == EventType.END]
    assert results == [{"outcome": "passed", "critique": ""}]
    return fake


def _system_content(messages: list[dict[str, Any]]) -> str:
    for message in messages:
        if message["role"] == "system":
            return message["content"]
    raise AssertionError("No system message in reflection request")


@pytest.mark.asyncio
async def test_judge_uses_resolved_model_without_temperature() -> None:
    fake = await _run(reflection_criteria=None, resolved_model=_RESOLVED_MODEL)
    assert fake.captured["model"] == _RESOLVED_MODEL
    assert fake.captured["temperature"] is None
    assert fake.captured["response_format"]["type"] == "json_schema"


@pytest.mark.asyncio
async def test_criteria_appended_to_rubric_when_set() -> None:
    fake = await _run(reflection_criteria="Always cite the source table.")
    system = _system_content(fake.captured["messages"])
    assert system == build_reflection_rubric("Always cite the source table.")
    assert REFLECTION_CRITERIA_PREAMBLE in system
    assert "Always cite the source table." in system


@pytest.mark.asyncio
async def test_rubric_byte_identical_when_criteria_absent() -> None:
    fake = await _run(reflection_criteria=None)
    assert _system_content(fake.captured["messages"]) == REFLECTION_RUBRIC
