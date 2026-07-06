from types import SimpleNamespace
from typing import Any

import pytest

from config.settings import DEFAULT_QUERY_PROCESSOR_LLM_MODEL
from framework.knowledge.query_rewriters.llm_rewriter import LLMQueryRewriter

pytestmark = [pytest.mark.unit]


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
async def test_rewrite_uses_query_processor_model() -> None:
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
    assert call["model"] == DEFAULT_QUERY_PROCESSOR_LLM_MODEL
    assert call["temperature"] == 0.0
    assert call["max_tokens"] == 120
    assert call["stream"] is False
    assert call["model_use_case"] == "query_rewrite"
