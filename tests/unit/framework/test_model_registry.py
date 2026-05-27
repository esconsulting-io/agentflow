from __future__ import annotations

from pydantic import BaseModel, ValidationError
import pytest

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_TOOL_LLM_MODEL
from framework.llm.model_registry import (
    SupportedModelId,
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    is_supported_model,
    map_reasoning_effort_for_model,
    map_text_verbosity_for_model,
    normalize_llm_config,
    normalize_supported_model_id,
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
    assert spec.supported_text_verbosity == ("low", "medium", "high")


def test_gpt_54_mini_is_registered_for_tool_and_sub_agent_defaults() -> None:
    spec = get_model_spec(DEFAULT_TOOL_LLM_MODEL)

    assert spec is not None
    assert DEFAULT_TOOL_LLM_MODEL == "openai/gpt-5.4-mini"
    assert spec.context_window == 400_000
    assert spec.max_tokens == 128_000
    assert spec.supported_reasoning_efforts == ["none", "low", "medium", "high", "xhigh"]


def test_default_agent_model_is_supported() -> None:
    assert is_supported_model(DEFAULT_AGENT_LLM_MODEL)


def test_text_verbosity_maps_only_for_supported_models() -> None:
    assert map_text_verbosity_for_model("low", "openai/gpt-5.4-mini") == "low"
    assert map_text_verbosity_for_model("high", "anthropic/claude-sonnet-4-20250514") is None

    with pytest.raises(ValueError, match="verbosity='LOW' is invalid"):
        map_text_verbosity_for_model("LOW", "openai/gpt-5.4-mini")

    with pytest.raises(ValueError, match="verbosity='max' is invalid"):
        map_text_verbosity_for_model("max", "openai/gpt-5.4-mini")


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


def test_current_grok_models_are_registered_with_pricing_and_reasoning() -> None:
    supported = get_supported_model_ids()

    assert "xai/grok-4.3" in supported
    assert "xai/grok-4.20" in supported
    assert "xai/grok-4.20-non-reasoning" in supported
    assert "xai/grok-4.20-multi-agent" in supported
    assert "xai/grok-4.20-0309-reasoning" in supported
    assert "xai/grok-4.20-0309-non-reasoning" in supported
    assert "xai/grok-4.20-multi-agent-0309" in supported

    grok_43 = get_model_spec("xai/grok-4.3")
    assert grok_43 is not None
    assert grok_43.provider == "xai"
    assert grok_43.context_window == 1_000_000
    assert grok_43.cost_per_1k_tokens == {
        "input": 0.00125,
        "output": 0.0025,
        "cached": 0.0002,
        "cache_write": 0.00125,
    }
    assert map_reasoning_effort_for_model("none", "xai/grok-4.3") == "none"
    assert map_reasoning_effort_for_model("high", "xai/grok-4.3") == "high"

    grok_multi_agent = get_model_spec("xai/grok-4.20-multi-agent")
    assert grok_multi_agent is not None
    assert grok_multi_agent.context_window == 2_000_000
    assert map_reasoning_effort_for_model("xhigh", "xai/grok-4.20-multi-agent") == "xhigh"
    assert map_reasoning_effort_for_model("xhigh", "xai/grok-4.20-multi-agent-0309") == "xhigh"

    assert map_reasoning_effort_for_model("high", "xai/grok-4.20-non-reasoning") is None
    assert map_reasoning_effort_for_model("high", "xai/grok-4.20-0309-non-reasoning") is None


def test_old_google_gemini_model_ids_are_not_supported() -> None:
    assert is_supported_model("google/gemini-2.5-flash") is False
    assert get_model_spec("google/gemini-2.5-flash") is None
    assert get_model_spec("gemini/gemini-3-pro-preview") is None
    assert get_model_spec("gemini/gemini-3.1-flash-lite") is None


def test_normalize_supported_model_id_rejects_stringified_null() -> None:
    assert normalize_supported_model_id(None) is None
    assert normalize_supported_model_id(" openai/gpt-5.4 ") == "openai/gpt-5.4"

    with pytest.raises(ValueError, match="Unsupported model override 'null'"):
        normalize_supported_model_id("null", field_name="model override")


def test_normalize_llm_config_validates_model_ids() -> None:
    assert normalize_llm_config({"model": " openai/gpt-5.4-mini ", "temperature": 0.7, "max_tokens": None}) == {
        "model": "openai/gpt-5.4-mini",
        "temperature": 0.7,
    }

    with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
        normalize_llm_config({"model": "null"})

    with pytest.raises(ValueError, match="llm_config.model is required"):
        normalize_llm_config({"model": None})


def test_supported_model_id_type_alias_validates_and_advertises_enum() -> None:
    class Request(BaseModel):
        model: SupportedModelId | None = None

    assert Request(model="openai/gpt-5.4").model == "openai/gpt-5.4"

    model_schema = Request.model_json_schema()["properties"]["model"]
    enum_values = next(option["enum"] for option in model_schema["anyOf"] if "enum" in option)
    assert enum_values == get_supported_model_ids()

    with pytest.raises(ValidationError, match="Unsupported model 'gpt-4.1'"):
        Request(model="gpt-4.1")
