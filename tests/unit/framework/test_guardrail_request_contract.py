"""Guardrail provider requests must reuse schemas without weakening verdict validation."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from framework.guardrails import prompt_guardrails
from framework.guardrails.types import GuardrailRuntimeSettings
from framework.llm import model_registry
from framework.llm.model_registry import (
    ModelSpec,
    ReasoningCapabilities,
)
from framework.llm.reasoning import (
    ReasoningConfig,
    resolve_reasoning,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def provider(monkeypatch):
    completion = AsyncMock()
    completion.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=json.dumps({"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": []})
                ),
                finish_reason="stop",
            )
        ]
    )
    monkeypatch.setattr(
        prompt_guardrails.ServiceRegistry,
        "get",
        lambda _name: SimpleNamespace(create_chat_completion=completion),
    )
    return completion


async def _evaluate(ids: tuple[str, ...], *, model: str = "anthropic/claude-sonnet-4-6"):
    return await prompt_guardrails._evaluate_structured_guardrails(
        user_text="What are your store hours?",
        guardrail_settings={slug: GuardrailRuntimeSettings(policy=f"Evaluate {slug}.", model=model) for slug in ids},
        model=model,
        tenant="contoso",
        conversation_id="conv_guardrail_contract",
        root_call_id="call_guardrail_contract",
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )


@pytest.mark.asyncio
async def test_first_turn_followup_and_reordered_policies_share_one_provider_schema(provider):
    policy_sets = [
        ("adherence_detection", "pii_detection", "roost_open_safety"),
        ("pii_detection",),
        ("roost_open_safety", "pii_detection", "adherence_detection"),
    ]
    for ids in policy_sets:
        assert (await _evaluate(ids)).state == 0

    requests = [invocation.kwargs for invocation in provider.await_args_list]
    assert len(requests) == len(policy_sets)  # One classification per model group, no extra warmup/retry.
    assert all(request["response_format"] == requests[0]["response_format"] for request in requests)
    schema = requests[0]["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert schema["schema"]["required"] == ["state", "label", "evidence", "triggered_guardrail_ids"]
    for ids, request in zip(policy_sets, requests, strict=True):
        prompt = request["messages"][0]["content"]
        for slug in ids:
            assert f'<guardrail id="{slug}">' in prompt
        assert request["allow_model_policy_fallback"] is False
        assert request["stream"] is False
        assert request["max_tokens"] == 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "spec", "expected"),
    [
        (
            "bedrock/us.anthropic.claude-sonnet-4-6",
            ModelSpec(
                "Bedrock Claude Sonnet 4.6",
                1_000_000,
                "bedrock",
                reasoning=ReasoningCapabilities.from_supported_efforts(["none", "low", "medium", "high", "max"]),
                thinking_mechanism="adaptive",
                released_at="2026-02-17",
            ),
            ReasoningConfig(mode="disabled"),
        ),
        (
            "anthropic/claude-sonnet-4-6",
            model_registry.get_code_model_spec("anthropic/claude-sonnet-4-6"),
            ReasoningConfig(mode="disabled"),
        ),
        (
            "anthropic/claude-haiku-4-5-20251001",
            model_registry.get_code_model_spec("anthropic/claude-haiku-4-5-20251001"),
            ReasoningConfig(mode="disabled"),
        ),
        (
            "openai/gpt-5.5-pro",
            model_registry.get_code_model_spec("openai/gpt-5.5-pro"),
            ReasoningConfig(mode="effort", effort="medium"),
        ),
        (
            "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
            model_registry.get_code_model_spec("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"),
            ReasoningConfig(mode="disabled"),
        ),
    ],
)
async def test_guardrail_request_uses_least_reasoning_the_selected_model_accepts(
    provider, monkeypatch, model, spec, expected
):
    monkeypatch.setattr(model_registry, "get_model_spec", lambda _model: spec)
    monkeypatch.setattr(prompt_guardrails, "get_model_spec", lambda _model: spec, raising=False)

    await _evaluate(("pii_detection",), model=model)

    request = provider.await_args.kwargs
    assert request["model"] == model
    assert request["reasoning"] == expected
    resolve_reasoning(request["reasoning"], spec)  # Mandatory/no-control models must remain dispatchable.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"state": 1, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["adherence_detection"]},
        {"state": 1, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["unknown_policy"]},
        {"state": 1, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["pii_detection"] * 2},
        {"state": 1, "label": "PII", "evidence": "category", "triggered_guardrail_ids": [123]},
        {"state": True, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["pii_detection"]},
        {"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": [], "extra": "field"},
    ],
)
async def test_stable_schema_still_rejects_invalid_provider_verdicts(provider, payload):
    provider.return_value.choices[0].message.content = json.dumps(payload)
    with pytest.raises(ValueError):
        await _evaluate(("pii_detection",))


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [-1, 1])
async def test_stable_schema_preserves_active_caution_and_block_verdicts(provider, state):
    provider.return_value.choices[0].message.content = json.dumps(
        {"state": state, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["pii_detection"]}
    )
    verdict = await _evaluate(("pii_detection",))
    assert verdict.state == state
    assert verdict.triggered_guardrail_ids == ("pii_detection",)


@pytest.mark.asyncio
async def test_policy_native_custom_policy_names_its_active_id_and_preserves_raw_input(provider):
    provider.return_value.choices[0].message.content = json.dumps(
        {"state": 1, "label": "PII", "evidence": "category", "triggered_guardrail_ids": ["pii_detection"]}
    )
    model = "openrouter/openai/gpt-oss-safeguard-20b"
    raw_input = 'Classify "this" exactly.'
    verdict = await prompt_guardrails._evaluate_policy_native_guardrails(
        user_text=raw_input,
        guardrail_settings={
            "pii_detection": GuardrailRuntimeSettings(
                policy="Detect sensitive identifiers.",
                model=model,
            )
        },
        model=model,
        tenant="contoso",
        conversation_id="conv_guardrail_contract",
        root_call_id="call_guardrail_contract",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )
    request = provider.await_args.kwargs
    assert '"pii_detection"' in request["messages"][0]["content"]
    assert request["messages"][0]["content"].endswith("Reasoning: high")
    assert request["messages"][1] == {"role": "user", "content": raw_input}
    assert request["response_format"]["json_schema"]["schema"]["properties"]["triggered_guardrail_ids"]["items"] == {
        "type": "string",
    }
    assert verdict.state == 1
    assert verdict.triggered_guardrail_ids == ("pii_detection",)
