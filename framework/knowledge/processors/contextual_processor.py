"""
Contextual Processor - Implementation of Anthropic's Contextual Retrieval

This processor generates contextual information for document chunks to improve
retrieval accuracy by preserving document-level context within individual chunks.

Based on Anthropic's research: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from framework.knowledge.base import Document
from framework.llm.llm_service import LLMService

# LLMService imported lazily to avoid circular imports
from framework.logging.enhanced_logger import get_logger
from framework.services.service_registry import ServiceRegistry

logger = get_logger()


@dataclass
class ContextualConfig:
    """Configuration for contextual processing."""

    model: str = "anthropic/claude-3-haiku-20240307"  # Cost-effective model
    enable_prompt_caching: bool = True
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
    3. Use prompt caching for cost efficiency

    Example:
        Original chunk: "The company's revenue grew by 3% over the previous quarter."

        Contextualized chunk: "This chunk is from an SEC filing on ACME corp's
        performance in Q2 2023; the previous quarter's revenue was $314 million.
        The company's revenue grew by 3% over the previous quarter."
    """

    # Standard prompt template from Anthropic's research
    DOCUMENT_CONTEXT_PROMPT = """<document>
{doc_content}
</document>"""

    CHUNK_CONTEXT_PROMPT = """Here is the chunk we want to situate within the whole document:

<chunk>
{chunk_content}
</chunk>

Please give a short succinct context to situate this chunk within the overall document for the purposes of improving search retrieval of the chunk. Answer only with the succinct context and nothing else."""

    def __init__(self, config: ContextualConfig | None = None):
        """Initialize the contextual processor."""
        self.config = config or ContextualConfig()
        self._llm_service: LLMService | None = None
        self._document_cache: dict[str, str] = {}  # Simple in-memory cache
        self._context_cache: dict[str, str] = {}  # Cache generated contexts
        self._request_batch_queue: list[dict] = []  # Queue for batching requests
        self._batch_lock = asyncio.Lock()

        logger.info(f"ContxtProcessor initialized with model: {self.config.model}")

    @property
    def llm_service(self) -> "LLMService":
        """Get LLM service, creating if needed."""
        if self._llm_service is None:
            try:
                # Use same ServiceRegistry access pattern as working features
                self._llm_service = ServiceRegistry.get("llm_service")
            except ValueError as e:
                logger.error(
                    f"LLM service not available for contextual processing: {e}"
                )
                raise RuntimeError(
                    "LLM service not available for contextual processing"
                ) from e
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

        logger.info(f"Processing {len(chunks)} chunks for contextual retrieval")
        start_time = time.time()

        try:
            # Process all chunks in parallel with controlled concurrency for better performance
            contextualized_chunks = await self._process_all_chunks_concurrent(
                document_content, chunks, document_id
            )

            processing_time = time.time() - start_time
            logger.info(
                f"Contextual processing completed in {processing_time:.2f}s for {len(chunks)} chunks"
            )

            return contextualized_chunks

        except Exception as e:
            logger.error(f"Error in contextual processing: {str(e)}")
            # Return original chunks if processing fails
            return chunks

    async def _process_batch(
        self,
        document_content: str,
        chunks: list[Document],
        document_id: str | None = None,
    ) -> list[Document]:
        """Process a batch of chunks."""
        tasks = []
        for chunk in chunks:
            task = self._generate_context_for_chunk(
                document_content, chunk, document_id
            )
            tasks.append(task)

        results = await asyncio.gather(*tasks, return_exceptions=True)

        contextualized_chunks = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.warning(f"Failed to process chunk {i}: {str(result)}")
                # Return original chunk if processing fails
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
                    return await self._generate_context_for_chunk(
                        document_content, chunk, document_id
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to process chunk {getattr(chunk, 'id', 'unknown')}: {str(e)}"
                    )
                    return chunk  # Return original chunk on failure

        # Create tasks for all chunks
        tasks = [process_with_semaphore(chunk) for chunk in chunks]

        # Log progress for large documents
        if len(chunks) > 20:
            logger.debug(
                f"Processing {len(chunks)} chunks with max {max_concurrent} concurrent LLM calls"
            )

        # Execute all tasks concurrently with controlled parallelism
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results and handle any exceptions
        contextualized_chunks = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.warning(
                    f"Chunk {i} processing failed with exception: {str(result)}"
                )
                contextualized_chunks.append(chunks[i])  # Return original chunk
            else:
                contextualized_chunks.append(result)

        return contextualized_chunks

    def _optimize_context_prompt(
        self, document_content: str, chunk_content: str
    ) -> str:
        """
        Optimize the context generation prompt for efficiency.

        Uses prompt caching when enabled and creates more focused prompts.
        """
        # Use cached document summary if available and content is long
        cache_key = f"doc_{hash(document_content) if len(document_content) > 1000 else document_content[:100]}"

        if self.config.enable_prompt_caching and cache_key in self._document_cache:
            doc_text = self._document_cache[cache_key]
        elif len(document_content) > self.config.max_context_tokens * 3:
            # Create a summary for very long documents
            doc_text = f"[Document Summary: {document_content[:500]}...{document_content[-500:]}]"
            if self.config.enable_prompt_caching:
                self._document_cache[cache_key] = doc_text
        else:
            doc_text = document_content

        # Create optimized prompt with clear instructions
        return f"""<document>
{doc_text}
</document>

<chunk>
{chunk_content}
</chunk>

Provide a brief context (1-2 sentences) that situates this chunk within the document for search retrieval. Be specific and concise."""

    async def _generate_context_for_chunk(
        self, document_content: str, chunk: Document, document_id: str | None = None
    ) -> Document:
        """Generate contextual information for a single chunk."""
        try:
            # Create the prompt for context generation
            # If content is too long for the target model, summarize first
            max_tokens = self.config.max_context_tokens
            doc_text = document_content
            if isinstance(doc_text, str) and len(doc_text) > max_tokens * 4:
                try:
                    summary_prompt = (
                        "Summarize the following document succinctly (<="
                        + str(max_tokens)
                        + " tokens):\n\n"
                        + document_content
                    )
                    summary_resp = await self.llm_service.create_chat_completion(
                        messages=[{"role": "user", "content": summary_prompt}],
                        model=self.config.model,
                        temperature=0.2,
                        stream=False,
                    )
                    if hasattr(summary_resp, "choices") and summary_resp.choices:
                        doc_text = summary_resp.choices[0].message.content.strip()
                except Exception as _sum_err:
                    logger.warning(f"Context summarization fallback failed: {_sum_err}")
            # Use optimized prompt for better efficiency
            optimized_prompt = self._optimize_context_prompt(doc_text, chunk.content)
            messages = [{"role": "user", "content": optimized_prompt}]

            # Generate context using LLM
            for attempt in range(self.config.max_retries):
                try:
                    response = await self.llm_service.create_chat_completion(
                        messages=messages,
                        model=self.config.model,
                        temperature=self.config.temperature,
                        stream=False,  # We need the complete response
                    )

                    # Extract context from response
                    if hasattr(response, "choices") and response.choices:
                        context = response.choices[0].message.content.strip()
                    else:
                        # Handle different response formats
                        context = str(response).strip()

                    # Create contextualized chunk
                    contextualized_content = f"{context}\n\n{chunk.content}"

                    # Create new document with contextual information
                    # Handle pydantic v2 DocumentMetadata immutability by copying safely
                    try:
                        base_md = (
                            chunk.metadata.model_dump()
                            if hasattr(chunk.metadata, "model_dump")
                            else dict(chunk.metadata)
                        )
                    except Exception:
                        base_md = dict(getattr(chunk, "metadata", {}) or {})
                    base_md.update(
                        {
                            "original_content": chunk.content,
                            "context": context,
                            "is_contextualized": True,
                            "processing_model": self.config.model,
                        }
                    )
                    contextualized_chunk = Document(
                        id=chunk.id, content=contextualized_content, metadata=base_md
                    )

                    return contextualized_chunk

                except Exception as e:
                    if attempt == self.config.max_retries - 1:
                        raise e
                    logger.warning(
                        f"Attempt {attempt + 1} failed for chunk context generation: {str(e)}"
                    )
                    await asyncio.sleep(2**attempt)  # Exponential backoff

        except Exception as e:
            logger.error(f"Failed to generate context for chunk: {str(e)}")
            # Return original chunk with metadata indicating failure (without mutating in-place)
            try:
                md = (
                    chunk.metadata.model_dump()
                    if hasattr(chunk.metadata, "model_dump")
                    else dict(chunk.metadata)
                )
            except Exception:
                md = dict(getattr(chunk, "metadata", {}) or {})
            md["contextualization_failed"] = True
            return Document(id=chunk.id, content=chunk.content, metadata=md)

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
        chunk = Document(
            id="temp_chunk", content=chunk_content, metadata=chunk_metadata or {}
        )

        processed_chunk = await self._generate_context_for_chunk(
            document_content, chunk
        )

        context = processed_chunk.metadata.get("context", "")
        return processed_chunk.content, context

    def get_cost_estimate(
        self, num_chunks: int, avg_document_tokens: int = 8000
    ) -> dict[str, Any]:
        """
        Estimate the cost of contextual processing.

        Based on Anthropic's research: ~$1.02 per million document tokens
        with prompt caching enabled.
        """
        # Rough estimates based on Anthropic's figures
        total_document_tokens = num_chunks * avg_document_tokens

        if self.config.enable_prompt_caching:
            # With caching: $1.02 per million document tokens
            cost_per_million = 1.02
        else:
            # Without caching: roughly 10x more expensive
            cost_per_million = 10.20

        estimated_cost = (total_document_tokens / 1_000_000) * cost_per_million

        return {
            "num_chunks": num_chunks,
            "total_document_tokens": total_document_tokens,
            "estimated_cost_usd": round(estimated_cost, 4),
            "cost_per_million_tokens": cost_per_million,
            "prompt_caching_enabled": self.config.enable_prompt_caching,
        }
