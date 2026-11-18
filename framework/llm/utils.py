"""Shared helpers for the LLM layer."""

from __future__ import annotations

# Providers whose Responses API manages conversation state server-side:
# requests may send ``previous_response_id`` instead of replaying the full
# message history, and response IDs are persisted for cross-turn chaining.
RESPONSE_CHAINING_PROVIDERS: frozenset[str] = frozenset({"openai", "xai"})


class RequiredProvider:
    """Marker for an ``extract_provider`` call that names no fallback for a bare model id."""


PROVIDER_REQUIRED = RequiredProvider()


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
