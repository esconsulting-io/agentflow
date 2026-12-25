"""
Contextual Processor - Implementation of Anthropic's Contextual Retrieval

This processor generates contextual information for document chunks to improve
retrieval accuracy by preserving document-level context within individual chunks.

Based on Anthropic's research: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
from dataclasses import dataclass
from typing import Any

from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.knowledge.base import Document
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import system_usage_attribution
from agentflow_core.utils.service_registry import ServiceRegistry

logger = get_logger()

CONTEXTUAL_RETRIEVAL_MAX_TOKENS = 16384


@dataclass
class ContextualConfig:
    """Configuration for contextual processing."""

    model: str
    max_context_tokens: int = 8000
    batch_size: int = 10  # Max concurrent per-chunk context calls

    def __post_init__(self) -> None:
        if self.max_context_tokens < 1:
            raise ValueError("max_context_tokens must be positive")
        if self.batch_size < 1:
            raise ValueError("batch_size must be positive")


def _response_text(response: Any, label: str) -> str:
    choices = getattr(response, "choices", None)
    if not choices:
        raise RuntimeError(f"{label} contained no choices")
    content = getattr(getattr(choices[0], "message", None), "content", None)
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(f"{label} contained empty content")
    return content.strip()


class ContextualChunkProcessor:
    """
    Generates situating context for document chunks using an LLM.

    This implements Anthropic's contextual retrieval approach: for each chunk,
    the model sees the full extracted document and writes a short context that
    situates the chunk within it. The knowledge base stores that text in the
    chunk's ``context`` field, which is embedded as its own vector.

    For very long documents, the processor summarizes the whole document once
    and reuses that summary for all chunks (not per-chunk). Any failed call
    fails the document; no chunk is indexed without its context.

    Example:
        Chunk: "The company's revenue grew by 3% over the previous quarter."

        Context: "This chunk is from an SEC filing on ACME corp's performance
        in Q2 2023; the previous quarter's revenue was $314 million."
    """

    def __init__(self, config: ContextualConfig):
        """Initialize the contextual processor."""
        self.config = config
        self._llm_service: LiteLLMService | None = None

    @property
    def llm_service(self) -> LiteLLMService:
        """Get LLM service, creating if needed."""
        if self._llm_service is None:
            self._llm_service = ServiceRegistry.get("llm_service")
        return self._llm_service

    async def process_document(
        self,
        document_content: str,
        chunks: list[Document],
        document_id: str | None = None,
    ) -> list[str]:
        """
        Generate one context per chunk of a document.

        For long documents, summarizes once and reuses for all chunks.

        Args:
            document_content: Full extracted text of the document the chunks were cut from
            chunks: The document's chunks
            document_id: Optional document ID for logging

        Returns:
            The context for each chunk, in ``chunks`` order
        """
        if not chunks:
            return []

        # The CM (not an inline LLMUsageContext) is required here: the inner
        # per-chunk LLM calls fan out concurrently and pass no ``context=``, so
        # the contextvar binding is the only way to attribute them to System.
        with system_usage_attribution():
            # Summarize long documents ONCE, then share with all chunks
            prepared_doc_text = await self._prepare_document_text(document_content)

            return await self._process_all_chunks_concurrent(prepared_doc_text, chunks, document_id)

    async def _prepare_document_text(self, document_content: str) -> str:
        """Prepare document text for context generation.

        Returns the document itself when it fits ``max_context_tokens``;
        otherwise summarizes the whole document once. A failed summary fails
        the document: chunk context is never generated from a truncated copy.
        """
        max_chars = self.config.max_context_tokens * 4
        if len(document_content) <= max_chars:
            return document_content

        summary_prompt = (
            f"Summarize the following document succinctly (<={self.config.max_context_tokens} tokens):\n\n"
            + document_content
        )
        summary_resp = await self.llm_service.create_chat_completion(
            messages=[{"role": "user", "content": summary_prompt}],
            model=self.config.model,
            stream=False,
            max_tokens=CONTEXTUAL_RETRIEVAL_MAX_TOKENS,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(self.config.model),
            tenant_id=get_tenant_id(),
        )
        summary = _response_text(summary_resp, "Document summary")
        logger.debug(
            f"Summarized document ({len(document_content)} chars → {len(summary)} chars) for contextual retrieval"
        )
        return summary

    async def _process_all_chunks_concurrent(
        self,
        document_text: str,
        chunks: list[Document],
        document_id: str | None = None,
    ) -> list[str]:
        """Generate every chunk's context, ``config.batch_size`` calls at a time.

        Contextual retrieval was configured, so a document is indexed only when
        every chunk got its context: the first failure cancels the remaining
        calls and fails the document.
        """
        semaphore = asyncio.Semaphore(self.config.batch_size)

        async def process_with_semaphore(chunk: Document) -> str:
            async with semaphore:
                return await self._generate_context_for_chunk(document_text, chunk)

        tasks = [asyncio.create_task(process_with_semaphore(chunk)) for chunk in chunks]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            logger.warning(
                "Context generation failed; document not indexed",
                event="kb.contextual.generation_failed",
                data={"document_id": document_id, "chunks": len(chunks)},
            )
            raise

    def _build_context_prompt(self, document_content: str, chunk_content: str) -> str:
        """Build the context generation prompt for a chunk."""
        return f"""<document>
{document_content}
</document>

<chunk>
{chunk_content}
</chunk>

Provide a brief context (1-2 sentences) that situates this chunk within the \
document for search retrieval. Be specific and concise."""

    async def _generate_context_for_chunk(self, document_text: str, chunk: Document) -> str:
        """Generate the context for a single chunk.

        Args:
            document_text: Pre-prepared document text (already summarized if needed)
            chunk: The chunk to contextualize
        """
        prompt = self._build_context_prompt(document_text, chunk.content)

        response = await self.llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=self.config.model,
            stream=False,
            max_tokens=CONTEXTUAL_RETRIEVAL_MAX_TOKENS,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(self.config.model),
            tenant_id=get_tenant_id(),
        )

        return _response_text(response, "Context LLM response")
