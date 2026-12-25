"""LLM prose client for explanatory reports; it does not grade evaluations.

Reports only need plain non-streaming completions. Keep it decoupled from
the production LiteLLMService so report prose does not pull in tenant
budgeting, Datadog tracing, or app runtime configuration side effects.
"""

from __future__ import annotations

import os
from typing import Any

import litellm

from agentflow_core.llm.utils import extract_provider


def _normalize_provider_env_suffix(provider: str | None) -> str | None:
    if not provider:
        return None
    return provider.strip().replace("-", "_").upper()


def _resolve_report_api_key(model: str) -> str | None:
    """Resolve a dedicated API key for judge requests when configured.

    Preference order:
    1. Provider-specific key, e.g. ``EVAL_JUDGE_OPENAI_API_KEY``
    2. Generic judge key, ``EVAL_JUDGE_API_KEY``
    3. No override; let LiteLLM fall back to provider defaults
    """
    provider = extract_provider(model, default="openai")
    provider_suffix = _normalize_provider_env_suffix(provider)
    if provider_suffix:
        provider_key = os.environ.get(f"EVAL_JUDGE_{provider_suffix}_API_KEY")
        if provider_key:
            return provider_key
    return os.environ.get("EVAL_JUDGE_API_KEY")


class ReportLLMClient:
    """Small async client for judge-only completion requests."""

    def __init__(self, *, request_timeout: float = 120.0) -> None:
        self.request_timeout = request_timeout
        self.reasoning_effort = os.environ.get("EVAL_JUDGE_REASONING_EFFORT", "low")

    async def create_chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float | None = None,
        stream: bool = False,
        response_format: dict[str, Any] | None = None,
    ) -> Any:
        if not model:
            raise ValueError("Model is required for eval judge completions.")

        working_messages = list(messages)
        if response_format and response_format.get("type") == "json_object":
            working_messages.insert(0, {"role": "system", "content": "Return ONLY valid JSON."})

        normalized_messages: list[dict[str, Any]] = []
        for i, msg in enumerate(working_messages):
            if not isinstance(msg, dict):
                raise ValueError(f"Message {i} must be a dictionary, got {type(msg)}: {msg}")
            role = msg.get("role")
            if not isinstance(role, str) or not role:
                raise ValueError(f"Message {i} missing valid 'role': {msg}")
            normalized_messages.append(dict(msg))

        params: dict[str, Any] = {
            "model": model,
            "messages": normalized_messages,
            "stream": stream,
            "timeout": self.request_timeout,
            "drop_params": True,
        }
        if temperature is not None:
            params["temperature"] = temperature
        if self.reasoning_effort:
            params["reasoning_effort"] = self.reasoning_effort
        if response_format:
            params["response_format"] = response_format
        api_key = _resolve_report_api_key(model)
        if api_key:
            params["api_key"] = api_key

        return await litellm.acompletion(**params)
