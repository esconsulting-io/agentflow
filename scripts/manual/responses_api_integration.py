#!/usr/bin/env python3
"""Exercise configured providers through the LiteLLM Responses API bridge.

Prerequisites:
- At least one of OPENAI_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY.
- Network access to each configured provider.

This is a live diagnostic. It checks transport-owned structure, not provider prose.
"""

from __future__ import annotations

import asyncio
import os

from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tenant_models.tenant_llm_service import install_model_resolution


async def _collect_text(service: LiteLLMService, *, model: str, call_id: str) -> tuple[str, dict]:
    metadata: dict = {}
    stream = await service.create_response(
        messages=[{"role": "user", "content": "Reply briefly."}],
        model=model,
        temperature=0.0,
        stream=True,
        max_tokens=50,
        context=ExecutionContext(call_id=call_id),
        response_metadata=metadata,
    )
    content = ""
    async for chunk in stream:
        if getattr(chunk, "choices", None):
            content += getattr(chunk.choices[0].delta, "content", None) or ""
    return content, metadata


async def _probe_text_provider(service: LiteLLMService, *, model: str, call_id: str) -> None:
    content, metadata = await _collect_text(service, model=model, call_id=call_id)
    assert content.strip(), f"{model} returned no streamed text"
    assert metadata.get("response_id"), f"{model} did not populate response_id"
    print(f"PASS {model}: streamed text and response_id")


async def _probe_openai_tool_call(service: LiteLLMService) -> None:
    metadata: dict = {}
    stream = await service.create_response(
        messages=[{"role": "user", "content": "Use get_weather for London."}],
        model="openai/gpt-5.4",
        temperature=0.0,
        stream=True,
        tools=[
            {
                "type": "function",
                "name": "get_weather",
                "description": "Get weather for a city",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                    "additionalProperties": False,
                },
                "strict": True,
            }
        ],
        context=ExecutionContext(call_id="manual_responses_tool"),
        response_metadata=metadata,
    )
    tool_names: list[str] = []
    async for chunk in stream:
        if not getattr(chunk, "choices", None):
            continue
        for tool_call in getattr(chunk.choices[0].delta, "tool_calls", None) or []:
            name = getattr(getattr(tool_call, "function", None), "name", None)
            if name:
                tool_names.append(name)
    assert "get_weather" in tool_names, f"OpenAI returned tool calls {tool_names!r}"
    print("PASS openai/gpt-5.4: streamed get_weather tool call")


async def main() -> None:
    configured = {
        "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY"),
        "ANTHROPIC_API_KEY": os.getenv("ANTHROPIC_API_KEY"),
        "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY"),
    }
    if not any(configured.values()):
        raise RuntimeError("Configure at least one provider API key before running this probe")

    service = LiteLLMService()
    if configured["OPENAI_API_KEY"]:
        await _probe_text_provider(service, model="openai/gpt-5.4", call_id="manual_responses_openai")
        await _probe_openai_tool_call(service)
    if configured["ANTHROPIC_API_KEY"]:
        await _probe_text_provider(
            service,
            model="anthropic/claude-sonnet-4-6",
            call_id="manual_responses_anthropic",
        )
    if configured["GEMINI_API_KEY"]:
        await _probe_text_provider(
            service,
            model="gemini/gemini-3.5-flash-lite",
            call_id="manual_responses_gemini",
        )


if __name__ == "__main__":
    install_model_resolution()
    asyncio.run(main())
