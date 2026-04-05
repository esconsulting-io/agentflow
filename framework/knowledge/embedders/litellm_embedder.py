"""
LiteLLM Embedder - Multi-provider embeddings via LiteLLM

Supports 100+ embedding providers through LiteLLM:
- OpenAI (text-embedding-3-small, text-embedding-ada-002)
- Cohere (embed-english-v3.0, embed-multilingual-v3.0)
- AWS Bedrock (amazon.titan-embed-text-v1)
- Azure OpenAI (custom deployments)
- Vertex AI (textembedding-gecko)
- Voyage AI (voyage-01, voyage-02)
- And many more...

Advantages over SentenceTransformers:
- Consistent API across all providers
- Better embedding quality (state-of-the-art models)
- No local model downloads
- Automatic retry and error handling
- Cost tracking built-in
"""

import litellm

from framework.database.connection import get_current_tenant
from framework.knowledge.base import BaseEmbedder
from framework.llm.litellm_service import build_tenant_cache_key
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class LiteLLMEmbedder(BaseEmbedder):
    """
    Embedder using LiteLLM for multi-provider support.

    Usage:
        # OpenAI (default)
        embedder = LiteLLMEmbedder()

        # Cohere
        embedder = LiteLLMEmbedder(model="cohere/embed-english-v3.0")

        # Bedrock
        embedder = LiteLLMEmbedder(model="bedrock/amazon.titan-embed-text-v1")
    """

    def __init__(
        self,
        model: str = "openai/text-embedding-3-small",
        dimensions: int | None = None,
        encoding_format: str = "float",
    ):
        """
        Initialize LiteLLM embedder.

        Args:
            model: LiteLLM model identifier (e.g., "openai/text-embedding-3-small")
            dimensions: Optional output dimensions (for models that support it)
            encoding_format: Encoding format ("float" or "base64")
        """
        self.model = model
        self.dimensions = dimensions
        self.encoding_format = encoding_format
        self._embedding_dim = None

        # Detect if model supports asymmetric embeddings
        self.supports_input_type = self._check_input_type_support(model)

        logger.debug(f"LiteLLMEmbedder initialized with model: {model}")

    def _check_input_type_support(self, model: str) -> bool:
        """
        Check if model supports input_type parameter for asymmetric embeddings.

        Providers that support it:
        - Cohere: input_type="search_document" | "search_query"
        - Voyage AI: input_type="document" | "query"
        - Some others

        Providers that don't:
        - OpenAI: Symmetric only
        - Bedrock Titan: Symmetric only
        """
        model_lower = model.lower()

        return bool("cohere" in model_lower or "voyage" in model_lower)

    async def initialize(self) -> None:
        """
        Initialize embedder (no-op for LiteLLM, models are cloud-based).

        Safe to call multiple times.
        """
        # Test connection and get dimension
        if self._embedding_dim is None:
            try:
                test_response = await litellm.aembedding(
                    model=self.model,
                    input=["test"],
                    dimensions=self.dimensions,
                )

                if test_response.data and len(test_response.data) > 0:
                    self._embedding_dim = len(test_response.data[0]["embedding"])
                    logger.debug(f"LiteLLM embedder ready: {self.model} (dim={self._embedding_dim})")

            except Exception as e:  # noqa: BLE001 — probe call to detect embedding dimension; external API
                logger.warning(f"Failed to initialize LiteLLM embedder: {e}")
                # Set default dimension based on model
                if "text-embedding-3-small" in self.model or "text-embedding-ada-002" in self.model:
                    self._embedding_dim = 1536
                elif "cohere" in self.model:
                    self._embedding_dim = 1024
                else:
                    self._embedding_dim = 768  # Reasonable default

    async def embed_documents(self, documents: list[str], batch_size: int = 256) -> list[list[float]]:
        """
        Embed a list of documents using LiteLLM with automatic batching.

        Uses input_type="search_document" for asymmetric embedding models (Cohere, Voyage).
        Large document lists are split into batches to avoid API payload limits
        (OpenAI max: 2048 items per call).

        Args:
            documents: List of text documents to embed
            batch_size: Max documents per API call (default: 256)

        Returns:
            List of embedding vectors
        """
        if not documents:
            return []

        try:
            # Split into batches to avoid API payload limits
            batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]

            if len(batches) == 1:
                return await self._embed_batch(batches[0])

            # Multiple batches — run concurrently with bounded parallelism
            from framework.knowledge.internals.concurrency import semaphore_gather

            batch_results = await semaphore_gather(
                *[self._embed_batch(b) for b in batches],
                max_concurrent=5,
            )

            # Flatten results preserving order
            embeddings: list[list[float]] = []
            for batch_embs in batch_results:
                embeddings.extend(batch_embs)

            logger.debug(f"Embedded {len(documents)} documents in {len(batches)} batches via LiteLLM ({self.model})")

            return embeddings

        except Exception as e:
            logger.error(f"LiteLLM embedding failed: {e}", exc_info=True)
            raise RuntimeError(f"Failed to generate embeddings with {self.model}: {e}") from e

    async def _embed_batch(self, documents: list[str]) -> list[list[float]]:
        """Embed a single batch of documents."""
        kwargs = {
            "model": self.model,
            "input": documents,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions:
            kwargs["dimensions"] = self.dimensions

        # Add input_type for asymmetric models (improves recall 10-15%)
        if self.supports_input_type:
            if "cohere" in self.model.lower():
                kwargs["input_type"] = "search_document"
            elif "voyage" in self.model.lower():
                kwargs["input_type"] = "document"

        cache_key = build_tenant_cache_key(get_current_tenant(), self.model, documents)
        if cache_key:
            kwargs["preset_cache_key"] = cache_key

        response = await litellm.aembedding(**kwargs)
        return [item["embedding"] for item in response.data]

    async def embed_query(self, query: str) -> list[float]:
        """
        Embed a single query using LiteLLM.

        Uses input_type="search_query" for asymmetric embedding models (Cohere, Voyage).
        This optimizes for query embedding vs passage embedding.

        Args:
            query: Query text to embed

        Returns:
            Embedding vector
        """
        if not query or not query.strip():
            return []

        try:
            # Prepare kwargs
            kwargs = {
                "model": self.model,
                "input": [query],
                "encoding_format": self.encoding_format,
            }

            # Add dimensions if specified
            if self.dimensions:
                kwargs["dimensions"] = self.dimensions

            # Add input_type for asymmetric models (critical for recall!)
            if self.supports_input_type:
                # Use appropriate input_type for queries
                if "cohere" in self.model.lower():
                    kwargs["input_type"] = "search_query"
                elif "voyage" in self.model.lower():
                    kwargs["input_type"] = "query"

            cache_key = build_tenant_cache_key(get_current_tenant(), self.model, [query])
            if cache_key:
                kwargs["preset_cache_key"] = cache_key

            response = await litellm.aembedding(**kwargs)

            # Extract embedding from response
            embedding = response.data[0]["embedding"]

            logger.debug(
                f"Embedded query via LiteLLM ({self.model})"
                + (f" with input_type={kwargs.get('input_type')}" if self.supports_input_type else "")
            )

            return embedding

        except Exception as e:
            logger.error(f"LiteLLM query embedding failed: {e}", exc_info=True)
            raise RuntimeError(f"Failed to embed query with {self.model}: {e}") from e

    def get_embedding_dimension(self) -> int | None:
        """
        Get embedding dimension for this model.

        Returns:
            Embedding dimension or None if not yet determined
        """
        return self._embedding_dim

    def get_chroma_embedding_function(self):
        """
        ChromaDB support removed - returns None.
        Kept for backwards compatibility.
        """
        return None


__all__ = ["LiteLLMEmbedder"]
