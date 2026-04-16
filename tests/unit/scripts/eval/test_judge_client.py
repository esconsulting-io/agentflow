from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts.eval.judge_client import EvalJudgeLLMClient, _resolve_judge_api_key

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_create_chat_completion_prepends_json_guardrail(monkeypatch):
    captured: dict = {}

    async def _fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[])

    monkeypatch.setattr("scripts.eval.judge_client.litellm.acompletion", _fake_acompletion)

    client = EvalJudgeLLMClient(request_timeout=42.0)
    await client.create_chat_completion(
        messages=[{"role": "user", "content": "score this"}],
        model="openai/gpt-5.4",
        temperature=0.0,
        stream=False,
        response_format={"type": "json_object"},
    )

    assert captured["model"] == "openai/gpt-5.4"
    assert captured["temperature"] == 0.0
    assert captured["stream"] is False
    assert captured["timeout"] == 42.0
    assert captured["drop_params"] is True
    assert captured["reasoning_effort"] == "low"
    assert captured["response_format"] == {"type": "json_object"}
    assert captured["messages"] == [
        {"role": "system", "content": "Return ONLY valid JSON."},
        {"role": "user", "content": "score this"},
    ]


@pytest.mark.asyncio
async def test_create_chat_completion_leaves_messages_unchanged_without_json_mode(monkeypatch):
    captured: dict = {}

    async def _fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[])

    monkeypatch.setattr("scripts.eval.judge_client.litellm.acompletion", _fake_acompletion)

    messages = [{"role": "system", "content": "judge"}, {"role": "user", "content": "hello"}]
    client = EvalJudgeLLMClient()
    await client.create_chat_completion(
        messages=messages,
        model="openai/gpt-5.4",
        temperature=0.0,
    )

    assert captured["messages"] == messages
    assert captured["reasoning_effort"] == "low"
    assert "response_format" not in captured


def test_resolve_judge_api_key_prefers_provider_specific_key(monkeypatch):
    monkeypatch.setenv("EVAL_JUDGE_API_KEY", "generic-key")
    monkeypatch.setenv("EVAL_JUDGE_OPENAI_API_KEY", "openai-key")

    assert _resolve_judge_api_key("openai/gpt-5.4") == "openai-key"


def test_resolve_judge_api_key_falls_back_to_generic_key(monkeypatch):
    monkeypatch.delenv("EVAL_JUDGE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("EVAL_JUDGE_API_KEY", "generic-key")

    assert _resolve_judge_api_key("openai/gpt-5.4") == "generic-key"


@pytest.mark.asyncio
async def test_create_chat_completion_uses_dedicated_judge_api_key(monkeypatch):
    captured: dict = {}

    async def _fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[])

    monkeypatch.setattr("scripts.eval.judge_client.litellm.acompletion", _fake_acompletion)
    monkeypatch.setenv("EVAL_JUDGE_OPENAI_API_KEY", "judge-openai-key")

    client = EvalJudgeLLMClient()
    await client.create_chat_completion(
        messages=[{"role": "user", "content": "score this"}],
        model="openai/gpt-5.4",
        temperature=0.0,
    )

    assert captured["api_key"] == "judge-openai-key"
