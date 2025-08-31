"""
Contextual Processor - Implementation of Anthropic's Contextual Retrieval

This processor generates contextual information for document chunks to improve
retrieval accuracy by preserving document-level context within individual chunks.

Based on Anthropic's research: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
import time
from typing import List, Dict, Any, Optional, Tuple
from dataclasses import dataclass
from framework.llm.llm_service import LLMService
from framework.services.service_registry import ServiceRegistry
from framework.logging.enhanced_logger import get_logger
from framework.knowledge.base import Document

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

    def __init__(self, config: Optional[ContextualConfig] = None):
        """Initialize the contextual processor."""
        self.config = config or ContextualConfig()
        self._llm_service: Optional[LLMService] = None
        self._document_cache: Dict[str, str] = {}  # Simple in-memory cache
        
        logger.info(f"ContxtProcessor initialized with model: {self.config.model}")

    @property
    def llm_service(self) -> LLMService:
        """Get LLM service, creating if needed."""
        if self._llm_service is None:
            try:
                self._llm_service = ServiceRegistry.get('llm_service', LLMService)
            except ValueError:
                logger.error("LLM service not available for contextual processing")
                raise RuntimeError("LLM service not available for contextual processing")
        return self._llm_service

    async def process_document(
        self, 
        document_content: str,
        chunks: List[Document],
        document_id: Optional[str] = None
    ) -> List[Document]:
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
            # Process chunks in batches for efficiency
            contextualized_chunks = []
            batch_size = self.config.batch_size
            
            for i in range(0, len(chunks), batch_size):
                batch = chunks[i:i + batch_size]
                batch_results = await self._process_batch(document_content, batch, document_id)
                contextualized_chunks.extend(batch_results)
                
                # Log progress for large documents
                if len(chunks) > 20:
                    progress = min(i + batch_size, len(chunks))
                    logger.debug(f"Processed {progress}/{len(chunks)} chunks")

            processing_time = time.time() - start_time
            logger.info(f"Contextual processing completed in {processing_time:.2f}s for {len(chunks)} chunks")
            
            return contextualized_chunks

        except Exception as e:
            logger.error(f"Error in contextual processing: {str(e)}")
            # Return original chunks if processing fails
            return chunks

    async def _process_batch(
        self,
        document_content: str,
        chunks: List[Document],
        document_id: Optional[str] = None
    ) -> List[Document]:
        """Process a batch of chunks."""
        tasks = []
        for chunk in chunks:
            task = self._generate_context_for_chunk(document_content, chunk, document_id)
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

    async def _generate_context_for_chunk(
        self,
        document_content: str,
        chunk: Document,
        document_id: Optional[str] = None
    ) -> Document:
        """Generate contextual information for a single chunk."""
        try:
            # Create the prompt for context generation
            # If content is too long for the target model, summarize first
            max_tokens = self.config.max_context_tokens
            doc_text = document_content
            if isinstance(doc_text, str) and len(doc_text) > max_tokens * 4:
                try:
                    summary_prompt = "Summarize the following document succinctly (<=" + str(max_tokens) + " tokens):\n\n" + document_content
                    summary_resp = await self.llm_service.create_chat_completion(
                        messages=[{"role":"user","content":summary_prompt}],
                        model=self.config.model,
                        temperature=0.2,
                        stream=False
                    )
                    if hasattr(summary_resp, 'choices') and summary_resp.choices:
                        doc_text = summary_resp.choices[0].message.content.strip()
                except Exception as _sum_err:
                    logger.warning(f"Context summarization fallback failed: {_sum_err}")
            messages = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": self.DOCUMENT_CONTEXT_PROMPT.format(doc_content=doc_text)
                        },
                        {
                            "type": "text", 
                            "text": self.CHUNK_CONTEXT_PROMPT.format(chunk_content=chunk.content)
                        }
                    ]
                }
            ]

            # Generate context using LLM
            for attempt in range(self.config.max_retries):
                try:
                    response = await self.llm_service.create_chat_completion(
                        messages=messages,
                        model=self.config.model,
                        temperature=self.config.temperature,
                        stream=False  # We need the complete response
                    )
                    
                    # Extract context from response
                    if hasattr(response, 'choices') and response.choices:
                        context = response.choices[0].message.content.strip()
                    else:
                        # Handle different response formats
                        context = str(response).strip()
                    
                    # Create contextualized chunk
                    contextualized_content = f"{context}\n\n{chunk.content}"
                    
                    # Create new document with contextual information
                    # Handle pydantic v2 DocumentMetadata immutability by copying safely
                    try:
                        base_md = chunk.metadata.model_dump() if hasattr(chunk.metadata, 'model_dump') else dict(chunk.metadata)
                    except Exception:
                        base_md = dict(getattr(chunk, 'metadata', {}) or {})
                    base_md.update({
                        "original_content": chunk.content,
                        "context": context,
                        "is_contextualized": True,
                        "processing_model": self.config.model
                    })
                    contextualized_chunk = Document(
                        id=chunk.id,
                        content=contextualized_content,
                        metadata=base_md
                    )
                    
                    return contextualized_chunk
                    
                except Exception as e:
                    if attempt == self.config.max_retries - 1:
                        raise e
                    logger.warning(f"Attempt {attempt + 1} failed for chunk context generation: {str(e)}")
                    await asyncio.sleep(2 ** attempt)  # Exponential backoff

        except Exception as e:
            logger.error(f"Failed to generate context for chunk: {str(e)}")
            # Return original chunk with metadata indicating failure (without mutating in-place)
            try:
                md = chunk.metadata.model_dump() if hasattr(chunk.metadata, 'model_dump') else dict(chunk.metadata)
            except Exception:
                md = dict(getattr(chunk, 'metadata', {}) or {})
            md["contextualization_failed"] = True
            return Document(id=chunk.id, content=chunk.content, metadata=md)

    async def process_single_chunk(
        self,
        document_content: str,
        chunk_content: str,
        chunk_metadata: Optional[Dict[str, Any]] = None
    ) -> Tuple[str, str]:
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
            id="temp_chunk",
            content=chunk_content,
            metadata=chunk_metadata or {}
        )
        
        processed_chunk = await self._generate_context_for_chunk(document_content, chunk)
        
        context = processed_chunk.metadata.get("context", "")
        return processed_chunk.content, context

    def get_cost_estimate(self, num_chunks: int, avg_document_tokens: int = 8000) -> Dict[str, Any]:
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
            "prompt_caching_enabled": self.config.enable_prompt_caching
        }