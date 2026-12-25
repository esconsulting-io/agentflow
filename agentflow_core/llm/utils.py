"""Shared helpers for the LLM layer."""

from __future__ import annotations

import json
from typing import Any, overload

from agentflow_core.utils.serialization import cleanup_json_response


class RequiredProvider:
    """Marker for an ``extract_provider`` call that names no fallback for a bare model id."""


PROVIDER_REQUIRED = RequiredProvider()


@overload
def extract_provider(model: str, *, default: str | RequiredProvider = ...) -> str: ...
@overload
def extract_provider(model: str, *, default: str | None | RequiredProvider) -> str | None: ...
def extract_provider(model: str, *, default: str | None | RequiredProvider = PROVIDER_REQUIRED) -> str | None:
    """Extract the provider prefix from a litellm model identifier.

    LiteLLM uses ``provider/model-name`` format (e.g., ``anthropic/claude-sonnet-4-6``).
    A model without a prefix returns *default* when the caller names one, and
    raises ``ValueError`` otherwise.

    Args:
        model: A litellm model string, e.g. ``"openai/gpt-4o"``.
        default: Value returned when *model* contains no ``/`` separator.
    """
    if "/" in model:
        return model.split("/", 1)[0]
    if isinstance(default, RequiredProvider):
        raise ValueError(f"Cannot determine the provider of model {model!r}: it has no provider prefix")
    return default


def parse_batch_json_response(content: str) -> Any:
    """Parse the existing batch JSON/fence contract for both fan-out and provider jobs."""
    stripped = cleanup_json_response(content)
    if stripped.startswith("```json"):
        start = stripped.find("{")
        end = stripped.rfind("}") + 1
        if end > start:
            stripped = stripped[start:end]
    elif stripped.startswith("```"):
        stripped = "\n".join(line for line in stripped.splitlines() if not line.strip().startswith("```"))
    return json.loads(stripped)
