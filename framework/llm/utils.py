"""Shared helpers for the LLM layer."""

from __future__ import annotations

import os

# Providers whose Responses API manages conversation state server-side:
# requests may send ``previous_response_id`` instead of replaying the full
# message history, and response IDs are persisted for cross-turn chaining.
# Chaining additionally requires stored responses; see ``responses_store_setting``.
RESPONSE_CHAINING_PROVIDERS: frozenset[str] = frozenset({"openai", "xai"})


def responses_store_setting() -> bool | None:
    """The ``store`` value every native Responses API request carries.

    ``LLM_RESPONSES_STORE`` forces retention on or off. Unset or blank returns
    ``None``: the field is omitted and the provider default applies (OpenAI and
    xAI both store responses by default). ``False`` means no response can be
    continued with ``previous_response_id``, so the request builder and the
    response-chain bookkeeping both read this one value.
    """
    raw = os.getenv("LLM_RESPONSES_STORE")
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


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
