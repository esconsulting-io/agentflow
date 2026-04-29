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

from collections import OrderedDict

import litellm

from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseEmbedder
from framework.llm.litellm_service import check_tenant_budget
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

    _QUERY_CACHE_MAX_SIZE = 2048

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
        self._embedding_dim = dimensions or self._default_dimension(model)

        # Detect if model supports asymmetric embeddings
        self.supports_input_type = self._check_input_type_support(model)

        # LRU cache for query embeddings, keyed by (model, query). Including
        # the model in the key keeps stale entries from being returned if the
        # embedder's model attribute is rotated in place — entries cached
        # against the old model simply won't match the new key and sit
        # unused until LRU eviction clears them.
        self._query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

        logger.debug(f"LiteLLMEmbedder initialized with model: {model}")

    def _emit_cache_metric(self, *, hit: bool) -> None:
        """Emit a hit/miss counter for the per-embedder query LRU cache.

        Fire-and-forget: any failure in the metrics pipeline must not break
        an embedding call, so every exception path is swallowed. Tagged with
        the configured model so dashboards can split hit rate by provider.
        """
        try:
            from framework.observability.metrics import MetricsClient

            outcome = "hit" if hit else "miss"
            MetricsClient.get().increment(
                "embedder.query_cache",
                tags=[f"model:{self.model}", f"outcome:{outcome}"],
            )
        except Exception:  # noqa: BLE001 — fire-and-forget: a broken metrics client must never break embeddings
            pass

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

    @staticmethod
    def _default_dimension(model: str) -> int:
        """Return the known embedding dimension for a model, or a safe default.

        Prefer LiteLLM's model metadata when available to avoid stale hardcoded
        mappings as providers add new embedding model variants.
        """
        # Prefer LiteLLM metadata first (works for provider-prefixed model ids too).
        candidates = [model, model.lower()]
        if "/" in model:
            suffix = model.split("/", 1)[1]
            candidates.extend([suffix, suffix.lower()])

        for candidate in candidates:
            data = litellm.model_cost.get(candidate, {})
            output_vector_size = data.get("output_vector_size")
            if isinstance(output_vector_size, int) and output_vector_size > 0:
                return output_vector_size

        m = model.lower()
        if "text-embedding-3-large" in m:
            return 3072
        if "text-embedding-3-small" in m or "text-embedding-ada-002" in m:
            return 1536
        if "cohere" in m:
            return 1024
        if "voyage" in m:
            return 1024
        if "titan-embed-text-v2" in m:
            return 1024
        if "titan-embed-image-v1" in m:
            return 1024
        if "titan-embed" in m:
            return 1536
        return 768

    async def initialize(self) -> None:
        """Initialize embedder (no-op — dimension is resolved from model name)."""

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
        await check_tenant_budget(get_tenant_id())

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

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:
            logger.error(f"LiteLLM embedding failed: {e}", exc_info=True)
            raise RuntimeError(f"Failed to generate embeddings with {self.model}: {e}") from e

    async def _embed_batch(self, documents: list[str]) -> list[list[float]]:
        """Embed a single batch of documents."""
        from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

        tenant_id = get_tenant_id()
        resolved_model = await resolve_tenant_model(tenant_id, self.model, use_case="embedding")

        kwargs = {
            "model": resolved_model.model,
            "input": documents,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions:
            kwargs["dimensions"] = self.dimensions

        # Add input_type for asymmetric models (improves recall 10-15%)
        if self.supports_input_type:
            if "cohere" in resolved_model.model.lower():
                kwargs["input_type"] = "search_document"
            elif "voyage" in resolved_model.model.lower():
                kwargs["input_type"] = "document"

        tenant_api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
        if tenant_api_key:
            kwargs["api_key"] = tenant_api_key

        response = await litellm.aembedding(**kwargs)
        return [item["embedding"] for item in response.data]

    async def embed_query(self, query: str) -> list[float]:
        """
        Embed a single query using LiteLLM.

        Results are cached in an instance-level LRU cache so repeated queries
        (e.g., multi-KB searches, follow-up messages) avoid redundant API calls.

        Uses input_type="search_query" for asymmetric embedding models (Cohere, Voyage).

        Args:
            query: Query text to embed

        Returns:
            Embedding vector
        """
        await check_tenant_budget(get_tenant_id())

        if not query or not query.strip():
            return []

        try:
            from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

            tenant_id = get_tenant_id()
            resolved_model = await resolve_tenant_model(tenant_id, self.model, use_case="embedding")
            cache_key = (resolved_model.model, query)
            cached = self._query_cache.get(cache_key)
            if cached is not None:
                self._query_cache.move_to_end(cache_key)
                self._emit_cache_metric(hit=True)
                return list(cached)
            self._emit_cache_metric(hit=False)

            kwargs = {
                "model": resolved_model.model,
                "input": [query],
                "encoding_format": self.encoding_format,
            }

            if self.dimensions:
                kwargs["dimensions"] = self.dimensions

            # Add input_type for asymmetric models (critical for recall!)
            if self.supports_input_type:
                if "cohere" in resolved_model.model.lower():
                    kwargs["input_type"] = "search_query"
                elif "voyage" in resolved_model.model.lower():
                    kwargs["input_type"] = "query"

            tenant_api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
            if tenant_api_key:
                kwargs["api_key"] = tenant_api_key

            response = await litellm.aembedding(**kwargs)
            embedding = response.data[0]["embedding"]

            # Store in LRU cache keyed by (model, query)
            self._query_cache[cache_key] = list(embedding)
            if len(self._query_cache) > self._QUERY_CACHE_MAX_SIZE:
                self._query_cache.popitem(last=False)

            logger.debug(
                f"Embedded query via LiteLLM ({self.model})"
                + (f" with input_type={kwargs.get('input_type')}" if self.supports_input_type else "")
            )

            return embedding

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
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


__all__ = ["LiteLLMEmbedder"]
