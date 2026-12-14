"""Optional LiteLLM generation parameters, with unset values left out."""

from __future__ import annotations

from typing import Any


def _optional_generation_params(
    *,
    max_tokens: int | None,
    top_p: float | None,
    frequency_penalty: float | None,
    presence_penalty: float | None,
    stop: str | list[str] | None,
    seed: int | None,
    max_tokens_key: str = "max_tokens",
) -> dict[str, Any]:
    params = {
        max_tokens_key: max_tokens,
        "top_p": top_p,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "stop": stop,
        "seed": seed,
    }
    return {key: value for key, value in params.items() if value is not None}
