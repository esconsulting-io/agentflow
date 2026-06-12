"""Shared helpers for the LLM layer."""

from __future__ import annotations

# Providers whose Responses API manages conversation state server-side:
# requests may send ``previous_response_id`` instead of replaying the full
# message history, and response IDs are persisted for cross-turn chaining.
RESPONSE_CHAINING_PROVIDERS: frozenset[str] = frozenset({"openai", "xai"})


def extract_provider(model: str, *, default: str | None = "openai") -> str | None:
    """Extract the provider prefix from a litellm model identifier.

    LiteLLM uses ``provider/model-name`` format (e.g., ``anthropic/claude-sonnet-4-20250514``).
    Models without a prefix are assumed to be from the *default* provider.

    Args:
        model: A litellm model string, e.g. ``"openai/gpt-4o"`` or ``"gpt-4o"``.
        default: Value returned when *model* contains no ``/`` separator.
            Defaults to ``"openai"``.
    """
    return model.split("/", 1)[0] if "/" in model else default
