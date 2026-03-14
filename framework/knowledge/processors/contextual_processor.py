"""
Contextual Processor - Implementation of Anthropic's Contextual Retrieval

This processor generates contextual information for document chunks to improve
retrieval accuracy by preserving document-level context within individual chunks.

Based on Anthropic's research: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
from dataclasses import dataclass
from typing import Any

from framework.knowledge.base import Document
from framework.llm.llm_protocol import LLMService

# LLMService imported lazily to avoid circular imports
from framework.logging.enhanced_logger import get_logger
from framework.services.service_registry import ServiceRegistry

logger = get_logger()


@dataclass
class ContextualConfig:
    """Configuration for contextual processing."""

    model: str | None = None  # Must be provided
    max_context_tokens: int = 8000
    max_retries: int = 3
    batch_size: int = 10
    temperature: float = 0.0


class ContxtProcessor:
    """
    Processor that adds contextual information to document chunks using LLM.

    This implements Anthropic's contextual retrieval approach:
    1. For each chunk, generate explanatory context using the full document
    2. Prepend this context to the chunk before embedding

    For very long documents, the processor will summarize the document first
    to fit within token limits before generating chunk context.

    Example:
        Original chunk: "The company's revenue grew by 3% over the previous quarter."

        Contextualized chunk: "This chunk is from an SEC filing on ACME corp's
        performance in Q2 2023; the previous quarter's revenue was $314 million.
        The company's revenue grew by 3% over the previous quarter."
    """

    def __init__(self, config: ContextualConfig | None = None):
        """Initialize the contextual processor."""
        self.config = config or ContextualConfig()
        self._llm_service: LLMService | None = None

    @property
    def llm_service(self) -> "LLMService":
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

        Args:
            document_content: Full content of the original document
            chunks: List of document chunks to contextualize
            document_id: Optional document ID for caching

        Returns:
            List of documents with contextual information added
        """
        if not chunks:
            return chunks

        contextualized_chunks = await self._process_all_chunks_concurrent(document_content, chunks, document_id)

        return contextualized_chunks

    async def _process_batch(
        self,
        document_content: str,
        chunks: list[Document],
        document_id: str | None = None,
    ) -> list[Document]:
        """Process a batch of chunks."""
        tasks = []
        for chunk in chunks:
            task = self._generate_context_for_chunk(document_content, chunk, document_id)
            tasks.append(task)

        results = await asyncio.gather(*tasks, return_exceptions=True)

        contextualized_chunks = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                contextualized_chunks.append(chunks[i])
            else:
                contextualized_chunks.append(result)

        return contextualized_chunks

    async def _process_all_chunks_concurrent(
        self,
        document_content: str,
        chunks: list[Document],
        document_id: str | None = None,
        max_concurrent: int = 10,
    ) -> list[Document]:
        """
        Process all chunks concurrently with controlled parallelism.

        Args:
            document_content: Full document content for context
            chunks: List of chunks to process
            document_id: Optional document identifier
            max_concurrent: Maximum concurrent LLM calls to prevent API rate limits

        Returns:
            List of contextualized chunks
        """
        if not chunks:
            return chunks

        # Create semaphore to limit concurrent LLM calls
        semaphore = asyncio.Semaphore(max_concurrent)

        async def process_with_semaphore(chunk: Document) -> Document:
            async with semaphore:
                try:
                    return await self._generate_context_for_chunk(document_content, chunk, document_id)
                except Exception as e:
                    logger.warning(
                        "Context generation failed for chunk %s of document %s: %s",
                        getattr(chunk, "chunk_index", "?"),
                        document_id,
                        e,
                    )
                    return chunk

        tasks = [process_with_semaphore(chunk) for chunk in chunks]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        contextualized_chunks = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                contextualized_chunks.append(chunks[i])
            else:
                contextualized_chunks.append(result)

        return contextualized_chunks

    def _build_context_prompt(self, document_content: str, chunk_content: str) -> str:
        """Build the context generation prompt for a chunk."""
        return f"""<document>
{document_content}
</document>

<chunk>
{chunk_content}
</chunk>

Provide a brief context (1-2 sentences) that situates this chunk within the document for search retrieval. Be specific and concise."""

    async def _generate_context_for_chunk(
        self, document_content: str, chunk: Document, _document_id: str | None = None
    ) -> Document:
        """Generate contextual information for a single chunk.

        For very long documents (> max_context_tokens * 4 characters), the document
        is first summarized to fit within token limits.
        """
        max_tokens = self.config.max_context_tokens
        doc_text = document_content

        # Summarize very long documents to fit within token limits
        if isinstance(doc_text, str) and len(doc_text) > max_tokens * 4:
            try:
                summary_prompt = (
                    f"Summarize the following document succinctly (<={max_tokens} tokens):\n\n" + document_content
                )
                summary_resp = await self.llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": summary_prompt}],
                    model=self.config.model,
                    temperature=self.config.temperature,
                    stream=False,
                )
                if hasattr(summary_resp, "choices") and summary_resp.choices:
                    doc_text = summary_resp.choices[0].message.content.strip()
            except Exception:
                pass  # Use full content if summarization fails

        prompt = self._build_context_prompt(doc_text, chunk.content)
        messages = [{"role": "user", "content": prompt}]

        # API verified: litellm completion v1.0+
        response = await self.llm_service.create_chat_completion(
            messages=messages,
            model=self.config.model,
            temperature=self.config.temperature,
            stream=False,
        )

        if hasattr(response, "choices") and response.choices:
            context = response.choices[0].message.content.strip()
        else:
            context = str(response).strip()

        contextualized_content = f"{context}\n\n{chunk.content}"

        base_md = chunk.metadata.model_dump() if hasattr(chunk.metadata, "model_dump") else dict(chunk.metadata)
        base_md.update(
            {
                "original_content": chunk.content,
                "context": context,
                "is_contextualized": True,
                "processing_model": self.config.model,
            }
        )
        return Document(id=chunk.id, content=contextualized_content, metadata=base_md)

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
        chunk = Document(id="temp_chunk", content=chunk_content, metadata=chunk_metadata or {})

        processed_chunk = await self._generate_context_for_chunk(document_content, chunk)

        context = processed_chunk.metadata.get("context", "")
        return processed_chunk.content, context
