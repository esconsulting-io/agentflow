"""Explicit first-party Anthropic thinking retention, without editing local history."""

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import ReasoningNotSupportedError
from agentflow_core.llm.utils import extract_provider

ThinkingHistory = Annotated[int, Field(strict=True, gt=0, le=2147483647)] | Literal["all"]
_POLICY = TypeAdapter(ThinkingHistory)
CONTEXT_MANAGEMENT_BETA = "context-management-2025-06-27"


def validate_thinking_history(value: object, model: str | None = None) -> ThinkingHistory:
    policy = _POLICY.validate_python(value)
    if model is not None:
        spec = get_model_spec(model)
        if extract_provider(model, default=None) != "anthropic" or spec is None or spec.thinking_mechanism is None:
            raise ReasoningNotSupportedError(
                f"thinking_history is unsupported for '{model}'; "
                "select a first-party Anthropic thinking model or clear it"
            )
    return policy


def thinking_history_context(value: object, model: str) -> dict:
    policy = validate_thinking_history(value, model)
    keep = "all" if policy == "all" else {"type": "thinking_turns", "value": policy}
    return {"edits": [{"type": "clear_thinking_20251015", "keep": keep}]}
