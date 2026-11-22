"""ContextualChunkProcessor response contract and concurrency wiring.

Per-file failure behaviour (one failed chunk context fails the file) is proven
end to end in ``tests/integration/test_kb_enrichment_chunking.py``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from framework.knowledge.base import Document
from framework.knowledge.processors.contextual_processor import ContextualChunkProcessor, ContextualConfig


def _completion(text: str = "ctx") -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def _chunks(n: int) -> list[Document]:
    return [Document(id=f"c{i}", content=f"chunk {i}", metadata={}, chunk_index=i) for i in range(n)]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (SimpleNamespace(choices=[]), "no choices"),
        (SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))]), "empty content"),
    ],
)
@pytest.mark.asyncio
async def test_empty_context_response_fails_with_contract_error(response: object, message: str) -> None:
    class MalformedLLM:
        async def create_chat_completion(self, messages, **_kwargs):  # noqa: ARG002
            return response

    processor = ContextualChunkProcessor(ContextualConfig(model="m"))
    processor._llm_service = MalformedLLM()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match=message):
        await processor.process_single_chunk("full document", "chunk 0")


@pytest.mark.parametrize(
    ("field", "value"),
    [("batch_size", 0), ("max_context_tokens", 0)],
)
def test_contextual_config_rejects_non_positive_limits(field: str, value: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        ContextualConfig(model="m", **{field: value})


@pytest.mark.asyncio
async def test_batch_size_bounds_context_call_concurrency() -> None:
    """``batch_size`` (the persisted ``contextual_batch_size`` knob) caps concurrency.

    Baseline: the knob dead-ended in config while concurrency was hardcoded to 10,
    so ``batch_size=1`` still ran all chunks concurrently (peak > 1 here).
    """

    class TrackingLLM:
        def __init__(self) -> None:
            self.active = 0
            self.peak = 0

        async def create_chat_completion(self, messages, **_kwargs):  # noqa: ARG002
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            return _completion()

    llm = TrackingLLM()
    processor = ContextualChunkProcessor(ContextualConfig(model="m", batch_size=1))
    processor._llm_service = llm  # type: ignore[assignment]

    await processor.process_document("full document", _chunks(5), document_id="doc-1")

    assert llm.peak == 1
