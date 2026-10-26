"""
Contextual Processor - Implementation of Anthropic's Contextual Retrieval

This processor generates contextual information for document chunks to improve
retrieval accuracy by preserving document-level context within individual chunks.

Based on Anthropic's research: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
from dataclasses import dataclass
from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import Document
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import system_usage_attribution
from framework.services.service_registry import ServiceRegistry

logger = get_logger()


@dataclass
class ContextualConfig:
    """Configuration for contextual processing."""

    model: str
    max_context_tokens: int = 8000
    batch_size: int = 10  # Max concurrent per-chunk context calls
    temperature: float = 0.0

    def __post_init__(self) -> None:
        if self.max_context_tokens < 1:
            raise ValueError("max_context_tokens must be positive")
        if self.batch_size < 1:
            raise ValueError("batch_size must be positive")


class ContxtProcessor:
    """
    Processor that adds contextual information to document chunks using LLM.

    This implements Anthropic's contextual retrieval approach:
    1. For each chunk, generate explanatory context using the full document
    2. Prepend this context to the chunk before embedding

    For very long documents, the processor will summarize the document once
    and reuse that summary for all chunks (not per-chunk).

    Example:
        Original chunk: "The company's revenue grew by 3% over the previous quarter."

        Contextualized chunk: "This chunk is from an SEC filing on ACME corp's
        performance in Q2 2023; the previous quarter's revenue was $314 million.
        The company's revenue grew by 3% over the previous quarter."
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
    ) -> list[Document]:
        """
        Process a document and its chunks to add contextual information.

        For long documents, summarizes once and reuses for all chunks.

        Args:
            document_content: Full content of the original document
            chunks: List of document chunks to contextualize
            document_id: Optional document ID for logging

        Returns:
            List of documents with contextual information added
        """
        if not chunks:
            return chunks

        # The CM (not an inline LLMUsageContext) is required here: the inner
        # per-chunk LLM calls fan out concurrently and pass no ``context=``, so
        # the contextvar binding is the only way to attribute them to System.
        with system_usage_attribution():
            # Summarize long documents ONCE, then share with all chunks
            prepared_doc_text = await self._prepare_document_text(document_content)

            return await self._process_all_chunks_concurrent(prepared_doc_text, chunks, document_id)

    async def _prepare_document_text(self, document_content: str) -> str:
        """Prepare document text for context generation.

        Summarizes long documents once to fit within token limits.
        Returns the original text if short enough.
        """
        max_chars = self.config.max_context_tokens * 4
        if len(document_content) <= max_chars:
            return document_content

        try:
            summary_prompt = (
                f"Summarize the following document succinctly (<={self.config.max_context_tokens} tokens):\n\n"
                + document_content[:max_chars]
            )
            summary_resp = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": summary_prompt}],
                model=self.config.model,
                temperature=self.config.temperature,
                stream=False,
                # Pin background reasoning explicitly: this helper must never inherit a
                # chat-path reasoning default, whose change would silently move its
                # cost and latency budget.
                reasoning=background_reasoning_for_model(self.config.model),
                tenant_id=get_tenant_id(),
            )
            summary = summary_resp.choices[0].message.content.strip()
            logger.debug(
                f"Summarized document ({len(document_content)} chars → {len(summary)} chars) for contextual retrieval"
            )
            return summary
        except Exception as e:  # noqa: BLE001 — LLM service call; degrade gracefully
            logger.warning(f"Document summarization failed, using truncated content: {e}")

        # Fallback: truncate rather than sending the full oversized document per-chunk
        return document_content[:max_chars]

    async def _process_all_chunks_concurrent(
        self,
        document_text: str,
        chunks: list[Document],
        document_id: str | None = None,
    ) -> list[Document]:
        """Process all chunks concurrently, ``config.batch_size`` calls at a time.

        Per-chunk failures degrade gracefully to the original chunk. If every
        chunk fails, the document got zero context while contextual retrieval
        was explicitly configured, so the build must fail instead.
        """
        if not chunks:
            return chunks

        semaphore = asyncio.Semaphore(self.config.batch_size)
        failures: list[str] = []

        async def process_with_semaphore(chunk: Document) -> Document:
            async with semaphore:
                try:
                    return await self._generate_context_for_chunk(document_text, chunk)
                except Exception as e:  # noqa: BLE001 — LLM service call; degrade gracefully on partial failure
                    failures.append(str(e))
                    logger.warning(
                        "Context generation failed for chunk",
                        data={
                            "chunk_index": chunk.chunk_index,
                            "document_id": document_id,
                            "error": str(e),
                        },
                    )
                    return chunk

        results = await asyncio.gather(*[process_with_semaphore(c) for c in chunks])

        if len(failures) == len(chunks):
            raise RuntimeError(
                f"Context generation failed for all {len(chunks)} chunk(s) of document '{document_id}': {failures[0]}"
            )
        return results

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

    async def _generate_context_for_chunk(self, document_text: str, chunk: Document) -> Document:
        """Generate contextual information for a single chunk.

        Args:
            document_text: Pre-prepared document text (already summarized if needed)
            chunk: The chunk to contextualize
        """
        prompt = self._build_context_prompt(document_text, chunk.content)

        response = await self.llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=self.config.model,
            temperature=self.config.temperature,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(self.config.model),
            tenant_id=get_tenant_id(),
        )

        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("Context LLM response contained no choices")
        content = getattr(getattr(choices[0], "message", None), "content", None)
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("Context LLM response contained empty content")
        context = content.strip()

        return chunk.model_copy(
            update={
                "content": f"{context}\n\n{chunk.content}",
                "metadata": {
                    **chunk.metadata,
                    "original_content": chunk.content,
                    "context": context,
                    "is_contextualized": True,
                    "processing_model": self.config.model,
                },
            }
        )

    async def process_single_chunk(
        self,
        document_content: str,
        chunk_content: str,
        chunk_metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """
        Process a single chunk and return the contextualized content and context.

        Args:
            document_content: Full document content
            chunk_content: Content of the chunk to contextualize
            chunk_metadata: Optional metadata for the chunk

        Returns:
            Tuple of (contextualized_content, context)
        """
        # The CM (not an inline LLMUsageContext) is required here: the inner
        # prepare/context-generation LLM calls pass no ``context=``, so the
        # contextvar binding is the only way to attribute them to System.
        with system_usage_attribution():
            prepared_text = await self._prepare_document_text(document_content)
            chunk = Document(id="temp_chunk", content=chunk_content, metadata=chunk_metadata or {})

            processed_chunk = await self._generate_context_for_chunk(prepared_text, chunk)

        context = processed_chunk.metadata.get("context", "")
        return processed_chunk.content, context
