from __future__ import annotations

import pytest

from framework.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    is_supported_model,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_gpt_55_is_registered_with_current_limits_and_pricing() -> None:
    spec = get_model_spec("openai/gpt-5.5")

    assert spec is not None
    assert spec.context_window == 1_050_000
    assert spec.max_tokens == 128_000
    assert spec.cost_per_1k_tokens == {
        "input": 0.005,
        "output": 0.03,
        "cached": 0.0005,
        "cache_write": 0.005,
    }
    assert spec.long_context_token_threshold == 272_000
    assert spec.long_context_cost_per_1k_tokens == {
        "input": 0.01,
        "output": 0.045,
        "cached": 0.001,
        "cache_write": 0.01,
    }


def test_gpt_54_keeps_current_long_context_pricing() -> None:
    spec = get_model_spec("openai/gpt-5.4")

    assert spec is not None
    assert spec.long_context_token_threshold == 272_000
    assert spec.long_context_cost_per_1k_tokens == {
        "input": 0.005,
        "output": 0.0225,
        "cached": 0.0005,
        "cache_write": 0.005,
    }


def test_gemini_models_use_litellm_route_ids_but_google_provider() -> None:
    supported = get_supported_model_ids()

    assert "gemini/gemini-3.1-flash-lite-preview" in supported
    assert "gemini/gemini-2.5-flash" in supported
    assert "gemini/gemini-3.1-flash-lite" not in supported
    assert "google/gemini-2.5-flash" not in supported
    assert get_model_provider("gemini/gemini-2.5-flash") == "google"
    assert get_model_provider("gemini/gemini-3.1-pro-preview") == "google"
    assert get_model_provider("gemini/some-new-model") == "google"


def test_old_google_gemini_model_ids_are_not_supported() -> None:
    assert is_supported_model("google/gemini-2.5-flash") is False
    assert get_model_spec("google/gemini-2.5-flash") is None
    assert get_model_spec("gemini/gemini-3-pro-preview") is None
    assert get_model_spec("gemini/gemini-3.1-flash-lite") is None
