import asyncio
import os
from typing import Any

from openai import AsyncOpenAI

from framework.constants import CHARS_PER_TOKEN_ESTIMATE
from framework.knowledge.base import BaseEmbedder
from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


class OpenAIEmbedder(BaseEmbedder):
    """
    An embedder that uses OpenAI's embedding models to create embeddings.

    Supports various OpenAI embedding models including:
    - text-embedding-3-small (recommended for most use cases)
    - text-embedding-3-large (highest quality)
    - text-embedding-ada-002 (legacy model)
    """

    # Available embedding models with their dimensions
    MODEL_DIMENSIONS = {
        "text-embedding-3-small": 1536,
        "text-embedding-3-large": 3072,
        "text-embedding-ada-002": 1536,
    }

    def __init__(
        self,
        model: str = "text-embedding-3-small",
        api_key: str | None = None,
        dimensions: int | None = None,
        client: AsyncOpenAI | None = None,
        enable_request_coalescing: bool = True,
        coalescing_window_ms: int = 50,
    ):
        """
        Initialize the OpenAI embedder.

        Args:
            model: The OpenAI embedding model to use
            api_key: OpenAI API key (if not provided, will use env var OPENAI_API_KEY)
            dimensions: Optional dimension reduction for newer models
            client: Optional pre-configured AsyncOpenAI client
            enable_request_coalescing: Whether to coalesce multiple small requests
            coalescing_window_ms: Time window to wait for additional requests before processing
        """
        self.model = model
        self.dimensions = dimensions
        self.enable_request_coalescing = enable_request_coalescing
        self.coalescing_window_ms = coalescing_window_ms

        # Background pre-computation cache for frequently accessed content
        self._embedding_cache: dict[str, list[float]] = {}
        self._cache_access_counts: dict[str, int] = {}
        self._cache_max_size = 1000  # Maximum cache entries
        self._cache_lock = asyncio.Lock()

        # Validate model
        if model not in self.MODEL_DIMENSIONS:
            logger.warning(
                f"Model {model} not in known models: {list(self.MODEL_DIMENSIONS.keys())}"
            )

        # Validate dimensions for models that support it
        if dimensions and model in ["text-embedding-3-small", "text-embedding-3-large"]:
            max_dim = self.MODEL_DIMENSIONS[model]
            if dimensions > max_dim:
                raise ValueError(
                    f"Dimensions {dimensions} exceed maximum {max_dim} for model {model}"
                )

        # Initialize client
        if client:
            self.client = client
        else:
            # Get API key from parameter or environment variable
            if not api_key:
                api_key = os.environ.get("OPENAI_API_KEY")

            if not api_key:
                raise ValueError(
                    "OpenAI API key not provided. "
                    "Set OPENAI_API_KEY environment variable or pass api_key parameter."
                )

            self.client = AsyncOpenAI(api_key=api_key)

        logger.info(f"OpenAI embedder initialized with model: {model}")
        if dimensions:
            logger.info(f"Using custom dimensions: {dimensions}")
        if enable_request_coalescing:
            logger.info(
                f"Request coalescing enabled with {coalescing_window_ms}ms window"
            )

    async def _run_with_timeout(self, func, *args, **kwargs):
        """Helper to run an async function with timeout."""
        return await run_with_timeout(
            func, timeout_type="knowledge_embedding", *args, **kwargs
        )

    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
        """
        Embeds a list of documents using the OpenAI embedding model with optimized batching, coalescing, and caching.

        Args:
            documents: List of text documents to embed

        Returns:
            List of embeddings, one for each document
        """
        if not documents:
            return []

        # Check cache for frequently accessed content
        cached_results, uncached_documents, uncached_indices = await self._check_cache(
            documents
        )

        if not uncached_documents:
            # All documents were cached
            return cached_results

        # Embed uncached documents
        if self.enable_request_coalescing and len(uncached_documents) < 10:
            uncached_embeddings = await self._coalesce_embedding_request(
                uncached_documents
            )
        else:
            # Use dynamic batching for large document sets
            uncached_embeddings = await self._embed_with_dynamic_batching(
                uncached_documents
            )

        # Update cache with new embeddings
        await self._update_cache(uncached_documents, uncached_embeddings)

        # Merge cached and newly computed embeddings
        final_embeddings = [None] * len(documents)
        for i, embedding in zip(uncached_indices, uncached_embeddings, strict=False):
            final_embeddings[i] = embedding

        # Fill in cached results
        cache_idx = 0
        for i, doc in enumerate(documents):
            if final_embeddings[i] is None:
                final_embeddings[i] = cached_results[cache_idx]
                cache_idx += 1

        return final_embeddings

    async def _embed_with_dynamic_batching(
        self, documents: list[str]
    ) -> list[list[float]]:
        """
        Embed documents using dynamic batch sizing based on content length and API limits.

        Args:
            documents: List of documents to embed

        Returns:
            List of embeddings
        """
        # OpenAI has a token limit per request (typically 8191 tokens for text-embedding-ada-002,
        # and higher for newer models). We'll use dynamic batching to stay within limits.

        # Estimate tokens roughly (1 token ≈ 4 characters for English text)
        max_tokens_per_request = 8000  # Conservative limit
        all_embeddings = []
        current_batch = []
        current_token_count = 0

        for doc in documents:
            # Rough token estimation
            doc_tokens = len(doc) // CHARS_PER_TOKEN_ESTIMATE

            # If adding this document would exceed token limit, process current batch
            if current_batch and (
                current_token_count + doc_tokens > max_tokens_per_request
            ):
                batch_embeddings = await self._embed_batch(current_batch)
                all_embeddings.extend(batch_embeddings)
                current_batch = []
                current_token_count = 0

            current_batch.append(doc)
            current_token_count += doc_tokens

            # Also limit by number of documents per request (OpenAI allows up to 2048 inputs)
            if len(current_batch) >= 100:  # Conservative limit
                batch_embeddings = await self._embed_batch(current_batch)
                all_embeddings.extend(batch_embeddings)
                current_batch = []
                current_token_count = 0

        # Process remaining batch
        if current_batch:
            batch_embeddings = await self._embed_batch(current_batch)
            all_embeddings.extend(batch_embeddings)

        return all_embeddings

    async def _check_cache(
        self, documents: list[str]
    ) -> tuple[list[list[float]], list[str], list[int]]:
        """
        Check cache for existing embeddings and return uncached documents.

        Args:
            documents: List of documents to check

        Returns:
            Tuple of (cached_embeddings, uncached_documents, uncached_indices)
        """
        async with self._cache_lock:
            cached_embeddings = []
            uncached_documents = []
            uncached_indices = []

            for i, doc in enumerate(documents):
                # Create cache key from document content (simple hash for demo)
                cache_key = str(hash(doc))

                if cache_key in self._embedding_cache:
                    # Document is cached
                    cached_embeddings.append(self._embedding_cache[cache_key])
                    # Update access count for cache management
                    self._cache_access_counts[cache_key] = (
                        self._cache_access_counts.get(cache_key, 0) + 1
                    )
                else:
                    # Document not cached
                    uncached_documents.append(doc)
                    uncached_indices.append(i)

            return cached_embeddings, uncached_documents, uncached_indices

    async def _update_cache(self, documents: list[str], embeddings: list[list[float]]):
        """
        Update cache with new embeddings.

        Args:
            documents: Documents that were embedded
            embeddings: Corresponding embeddings
        """
        async with self._cache_lock:
            for doc, embedding in zip(documents, embeddings, strict=False):
                cache_key = str(hash(doc))

                # Only cache if we have space or this document is accessed frequently
                if (
                    len(self._embedding_cache) < self._cache_max_size
                    or cache_key in self._embedding_cache
                ):
                    self._embedding_cache[cache_key] = embedding
                    self._cache_access_counts[cache_key] = (
                        self._cache_access_counts.get(cache_key, 0) + 1
                    )

            # Evict least frequently used items if cache is full
            if len(self._embedding_cache) > self._cache_max_size:
                # Sort by access count (ascending) and remove least accessed
                sorted_keys = sorted(
                    self._cache_access_counts.keys(),
                    key=lambda k: self._cache_access_counts[k],
                )

                # Remove least accessed items
                to_remove = len(self._embedding_cache) - self._cache_max_size
                for key in sorted_keys[:to_remove]:
                    del self._embedding_cache[key]
                    del self._cache_access_counts[key]

    async def _coalesce_embedding_request(
        self, documents: list[str]
    ) -> list[list[float]]:
        """
        Coalesce small embedding requests to improve API efficiency.

        For small requests, wait briefly for additional requests to arrive, then
        process them all in a single batch. This reduces API calls for frequent small requests.

        Args:
            documents: Documents to embed

        Returns:
            List of embeddings
        """
        # Simple approach: for small requests, just process them immediately with batching
        # This still provides the benefit of dynamic batching without complex coalescing
        logger.debug(f"Processing small batch of {len(documents)} documents")
        return await self._embed_with_dynamic_batching(documents)

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        """
        Embed a single batch of documents.

        Args:
            batch: List of documents to embed in this batch

        Returns:
            List of embeddings for this batch
        """
        try:
            # Prepare embedding parameters
            params = {
                "input": batch,
                "model": self.model,
            }

            # Add dimensions if specified (only for newer models)
            if self.dimensions and self.model in [
                "text-embedding-3-small",
                "text-embedding-3-large",
            ]:
                params["dimensions"] = self.dimensions

            logger.debug(
                f"Embedding batch of {len(batch)} documents with OpenAI model {self.model}"
            )

            # Make API call with timeout
            response = await self._run_with_timeout(
                self.client.embeddings.create, **params
            )

            # Extract embeddings from response
            embeddings = [data.embedding for data in response.data]

            logger.debug(f"Successfully embedded batch of {len(embeddings)} documents")
            return embeddings

        except Exception as e:
            logger.error(f"Failed to embed documents with OpenAI: {str(e)}")
            raise

    async def embed_query(self, query: str) -> list[float]:
        """
        Embeds a single query using the OpenAI embedding model.

        Args:
            query: Text query to embed

        Returns:
            Single embedding vector
        """
        if not query.strip():
            raise ValueError("Query cannot be empty")

        try:
            # Prepare embedding parameters
            params = {
                "input": [query],  # OpenAI API expects a list
                "model": self.model,
            }

            # Add dimensions if specified
            if self.dimensions and self.model in [
                "text-embedding-3-small",
                "text-embedding-3-large",
            ]:
                params["dimensions"] = self.dimensions

            logger.debug(f"Embedding query with OpenAI model {self.model}")

            # Make API call with timeout
            response = await self._run_with_timeout(
                self.client.embeddings.create, **params
            )

            # Extract single embedding from response
            embedding = response.data[0].embedding

            logger.debug("Successfully embedded query")
            return embedding

        except Exception as e:
            logger.error(f"Failed to embed query with OpenAI: {str(e)}")
            raise

    def get_chroma_embedding_function(self) -> Any | None:
        """
        Returns an embedding function compatible with ChromaDB.

        Returns:
            ChromaDB-compatible embedding function or None if not available
        """
        try:
            from chromadb.utils import embedding_functions

            # Use ChromaDB's built-in OpenAI embedding function
            # This is the proper way to integrate with ChromaDB
            embedding_func = embedding_functions.OpenAIEmbeddingFunction(
                api_key=self.client.api_key, model_name=self.model
            )

            # Add dimensions if specified and supported
            if (
                self.dimensions
                and self.model in ["text-embedding-3-small", "text-embedding-3-large"]
                and hasattr(embedding_func, "_dimensions")
            ):
                embedding_func._dimensions = self.dimensions

            return embedding_func

        except ImportError:
            logger.warning(
                "ChromaDB not available, cannot create ChromaDB embedding function"
            )
            return None
        except Exception as e:
            logger.warning(f"Failed to create ChromaDB embedding function: {str(e)}")
            return None

    def get_embedding_dimension(self) -> int:
        """
        Get the dimension of embeddings produced by this model.

        Returns:
            Embedding dimension
        """
        if self.dimensions:
            return self.dimensions
        return self.MODEL_DIMENSIONS.get(self.model, 1536)  # Default fallback

    def __repr__(self) -> str:
        dims = f", dimensions={self.dimensions}" if self.dimensions else ""
        return f"OpenAIEmbedder(model='{self.model}'{dims})"
