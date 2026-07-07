from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from framework.guardrails import model_probe
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.guardrails.parsing import build_policy_native_messages

pytestmark = pytest.mark.unit


class _TenantService:
    async def resolve_api_key(self, _tenant: str, _model: str) -> str:
        return "sk-test"


def test_build_policy_native_messages_passes_raw_user_content() -> None:
    messages = build_policy_native_messages(policy="Policy text.", user_text='Classify "this" exactly.')

    assert messages == [
        {"role": "system", "content": "Policy text.\n\nReasoning: high"},
        {"role": "user", "content": 'Classify "this" exactly.'},
    ]


@pytest.mark.asyncio
async def test_policy_native_probe_uses_runtime_generation_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    call: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content='{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}')
                )
            ]
        )

    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService())
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", fake_acompletion)

    await model_probe.probe_guardrail_model(
        model="openrouter/openai/gpt-oss-safeguard-20b",
        tenant="syncly",
        policy="Policy text.",
    )

    assert call["temperature"] == GUARDRAIL_POLICY_NATIVE_TEMPERATURE
    assert call["max_tokens"] == GUARDRAIL_POLICY_NATIVE_MAX_TOKENS
    assert call["messages"] == [
        {"role": "system", "content": "Policy text.\n\nReasoning: high"},
        {"role": "user", "content": "What are your store hours?"},
    ]
