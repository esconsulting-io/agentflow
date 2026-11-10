from types import SimpleNamespace
from typing import Any

import pytest

from framework.knowledge.query_rewriters.llm_rewriter import LLMQueryRewriter
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


class _CapturingLLMService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create_chat_completion(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="renewal terms pricing"),
                )
            ]
        )


@pytest.mark.asyncio
async def test_rewrite_uses_the_tenant_waterfall_model_without_temperature() -> None:
    llm_service = _CapturingLLMService()
    rewriter = LLMQueryRewriter(llm_service)

    rewritten = await rewriter.rewrite(
        "what did they say about price?",
        history=[
            {"role": "user", "content": "Can you review Acme's renewal terms?"},
            {"role": "assistant", "content": "Their renewal includes pricing changes and new term language."},
        ],
    )

    assert rewritten == "renewal terms pricing"
    assert len(llm_service.calls) == 1
    call = llm_service.calls[0]
    assert call["model"] == "openai/gpt-5.4-mini"
    assert "temperature" not in call
    assert call["max_tokens"] == 120
    assert call["stream"] is False
    assert "model_" + "use_case" not in call
