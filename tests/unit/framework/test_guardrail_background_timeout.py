"""Exercise background versus blocking deadlines at the real LLM dispatch seam."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.guardrails import execution, prompt_guardrails
from framework.guardrails.definitions import load_guardrail_definitions

pytestmark = pytest.mark.unit


def _runtime(stage, mode):
    return execution.GuardrailRuntime(
        slug="pii_detection",
        stage=stage,
        execution_mode=mode,
        evaluator_type="llm",
        cadence="every_turn",
        policy="Detect sensitive identifiers.",
        model="anthropic/claude-sonnet-4-6",
        config={},
        replacement_message="Blocked.",
    )


@pytest.fixture
def provider(monkeypatch):
    completion = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}'
                    ),
                    finish_reason="stop",
                )
            ]
        )
    )
    monkeypatch.setattr(
        prompt_guardrails.ServiceRegistry,
        "get",
        lambda _name: SimpleNamespace(
            create_chat_completion=completion,
        ),
    )
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda settings, **_: settings)
    )
    return completion


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prompt", "response"])
@pytest.mark.parametrize(("mode", "expected_timeout"), [("background", 120), ("blocking", 15)])
async def test_runtime_mode_selects_provider_timeout_without_changing_verdict(provider, stage, mode, expected_timeout):
    evaluation = await execution.evaluate_guardrails(
        "What are your store hours?",
        (_runtime(stage, mode),),
        stage=stage,
        tenant="contoso",
        conversation_id="conv_guardrail_timeout",
        root_call_id="call_guardrail_timeout",
        model_policy=None,
    )
    assert evaluation.passed is True
    assert evaluation.state == 0
    assert provider.await_count == 1
    request = provider.await_args.kwargs
    assert request["request_timeout"] == expected_timeout
    assert request["allow_model_policy_fallback"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError("provider read deadline"), asyncio.CancelledError()])
async def test_background_deadline_does_not_retry_or_swallow_provider_failure(provider, failure):
    provider.side_effect = failure
    with pytest.raises(type(failure)):
        await execution.evaluate_guardrails(
            "What are your store hours?",
            (_runtime("prompt", "background"),),
            stage="prompt",
            tenant="contoso",
            conversation_id="conv_guardrail_timeout",
            root_call_id="call_guardrail_timeout",
            model_policy=None,
        )
    assert provider.await_count == 1


@pytest.mark.asyncio
async def test_background_deadline_override_is_independent_of_blocking_budget(provider, monkeypatch):
    monkeypatch.setattr(execution, "DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT", 135, raising=False)
    monkeypatch.setattr(execution, "DEFAULT_GUARDRAIL_REQUEST_TIMEOUT", 7, raising=False)
    for mode in ("background", "blocking"):
        await execution.evaluate_guardrails(
            "What are your store hours?",
            (_runtime("prompt", mode),),
            stage="prompt",
            tenant="contoso",
            conversation_id="conv_guardrail_timeout",
            root_call_id="call_guardrail_timeout",
            model_policy=None,
        )
    assert [invocation.kwargs["request_timeout"] for invocation in provider.await_args_list] == [135, 7]


@pytest.mark.asyncio
async def test_mixed_modes_never_extend_a_blocking_guardrail_budget(provider):
    guardrails = (
        _runtime("prompt", "background"),
        replace(_runtime("prompt", "blocking"), slug="adherence_detection"),
    )
    await execution.evaluate_guardrails(
        "What are your store hours?",
        guardrails,
        stage="prompt",
        tenant="contoso",
        conversation_id="conv_guardrail_timeout",
        root_call_id="call_guardrail_timeout",
        model_policy=None,
    )
    assert provider.await_count == 1
    assert provider.await_args.kwargs["request_timeout"] == 15


@pytest.mark.asyncio
async def test_deterministic_blocking_policy_also_keeps_mixed_evaluation_short(provider):
    definition = next(item for item in load_guardrail_definitions() if item.slug == "maximum_response_length")
    deterministic = execution.GuardrailRuntime(
        slug="maximum_response_length",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        cadence="every_turn",
        policy=None,
        model=None,
        config={"max_characters": 5000},
        replacement_message="Too long.",
        deterministic_evaluator=definition.deterministic_evaluator,
    )
    await execution.evaluate_guardrails(
        "What are your store hours?",
        (_runtime("response", "background"), deterministic),
        stage="response",
        tenant="contoso",
        conversation_id="conv_guardrail_timeout",
        root_call_id="call_guardrail_timeout",
        model_policy=None,
    )
    assert provider.await_args.kwargs["request_timeout"] == 15


@pytest.mark.asyncio
async def test_background_policy_native_fallback_retains_structured_deadline(provider, monkeypatch):
    monkeypatch.setattr(prompt_guardrails, "_evaluate_policy_native_guardrails", AsyncMock(side_effect=TimeoutError()))
    guardrails = (
        _runtime("prompt", "background"),
        replace(
            _runtime("prompt", "background"),
            slug="roost_open_safety",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
    )
    evaluation = await execution.evaluate_guardrails(
        "What are your store hours?",
        guardrails,
        stage="prompt",
        tenant="contoso",
        conversation_id="conv_guardrail_timeout",
        root_call_id="call_guardrail_timeout",
        model_policy=None,
    )
    assert evaluation.passed is True
    assert provider.await_count == 2  # Existing sibling plus strict-schema fallback, no timeout retry.
    assert [invocation.kwargs["request_timeout"] for invocation in provider.await_args_list] == [120, 120]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "expected_timeout"), [("background", 120), ("blocking", 15)])
async def test_policy_native_primary_uses_the_plan_deadline(provider, mode, expected_timeout):
    guardrail = replace(
        _runtime("prompt", mode),
        slug="roost_open_safety",
        model="openrouter/openai/gpt-oss-safeguard-20b",
    )
    assert (
        await execution.evaluate_guardrails(
            "What are your store hours?",
            (guardrail,),
            stage="prompt",
            tenant="contoso",
            conversation_id="conv_guardrail_timeout",
            root_call_id="call_guardrail_timeout",
            model_policy=None,
        )
    ).passed is True
    assert provider.await_count == 1
    assert provider.await_args.kwargs["request_timeout"] == expected_timeout


@pytest.mark.parametrize("value", [None, "135", "0", "-1", "nan", "1.5"])
def test_background_timeout_environment_requires_a_positive_integer(value):
    environment = os.environ.copy()
    name = "GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS"
    environment.pop(name, None)
    environment["GUARDRAIL_LLM_TIMEOUT_SECONDS"] = "7"
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from config import settings; "
                "print(settings.DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT, "
                "settings.DEFAULT_GUARDRAIL_REQUEST_TIMEOUT)"
            ),
        ],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if value in (None, "135"):
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{120 if value is None else 135} 7"
    else:
        assert result.returncode != 0
        assert name in result.stderr
