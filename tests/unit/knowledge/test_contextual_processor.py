"""ContxtProcessor failure budget + concurrency wiring.

Pins two contracts:
- Partial per-chunk context failures degrade gracefully to the original chunk,
  but a document whose EVERY chunk fails raises — in ``field`` mode (the
  creation-runtime default) a silent total failure leaves search weighting a
  uniformly empty ``context`` vector field.
- ``ContextualConfig.batch_size`` (threaded from the API/persisted
  ``contextual_batch_size`` knob) bounds concurrent context calls.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from framework.knowledge.base import Document
from framework.knowledge.processors.contextual_processor import ContextualConfig, ContxtProcessor


def _completion(text: str = "ctx") -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


class _StubLLM:
    """Fails calls whose prompt contains any marker in ``fail_for`` (all if fail_all)."""

    def __init__(self, *, fail_all: bool = False, fail_for: set[str] | None = None):
        self.fail_all = fail_all
        self.fail_for = fail_for or set()

    async def create_chat_completion(self, messages, **_kwargs):
        prompt = messages[0]["content"]
        if self.fail_all or any(marker in prompt for marker in self.fail_for):
            raise RuntimeError("llm unavailable")
        return _completion()


def _chunks(n: int) -> list[Document]:
    return [Document(id=f"c{i}", content=f"chunk {i}", metadata={}, chunk_index=i) for i in range(n)]


@pytest.mark.asyncio
async def test_all_chunk_context_failures_fail_the_document() -> None:
    """Every context call failing raises instead of returning chunks unchanged.

    Baseline (pre-fix) returned all originals, so the KB build "succeeded"
    with an explicitly configured contextual model that produced nothing.
    """
    processor = ContxtProcessor(ContextualConfig(model="m"))
    processor._llm_service = _StubLLM(fail_all=True)  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="doc-1"):
        await processor.process_document("full document", _chunks(3), document_id="doc-1")


@pytest.mark.asyncio
async def test_partial_chunk_context_failures_keep_original_chunks() -> None:
    """Half the calls failing keeps originals for failures and contexts for the rest."""
    processor = ContxtProcessor(ContextualConfig(model="m"))
    processor._llm_service = _StubLLM(fail_for={"chunk 0"})  # type: ignore[assignment]

    results = await processor.process_document("full document", _chunks(2), document_id="doc-1")

    assert results[0].content == "chunk 0"  # original, no context prepended
    assert "context" not in results[0].metadata
    assert results[1].content == "ctx\n\nchunk 1"
    assert results[1].metadata["context"] == "ctx"
    # Contextualization preserves chunk identity fields (id, chunk_index).
    assert results[1].id == "c1"
    assert results[1].chunk_index == 1


@pytest.mark.asyncio
async def test_malformed_llm_response_counts_as_chunk_failure() -> None:
    """A response without ``choices`` is a failure, not stringified garbage context.

    Baseline fell back to ``str(response)``, embedding the repr of the response
    object as the chunk's "context".
    """

    class MalformedLLM:
        async def create_chat_completion(self, messages, **_kwargs):  # noqa: ARG002
            return SimpleNamespace(error="rate limited")

    processor = ContxtProcessor(ContextualConfig(model="m"))
    processor._llm_service = MalformedLLM()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="doc-1.*no choices"):
        await processor.process_document("full document", _chunks(2), document_id="doc-1")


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

    processor = ContxtProcessor(ContextualConfig(model="m"))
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
    processor = ContxtProcessor(ContextualConfig(model="m", batch_size=1))
    processor._llm_service = llm  # type: ignore[assignment]

    await processor.process_document("full document", _chunks(5), document_id="doc-1")

    assert llm.peak == 1
