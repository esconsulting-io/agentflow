"""Embedding helpers for hybrid archival-memory recall.

Memory pins itself to the default embedder so the stored vector always matches
the ``memories.content_embedding`` column dimension (see migration
``0108_memory_archival_embedding``). There is no per-tenant memory embedder
override — a divergent dimension would silently break the fixed-width vector
column, so the dimension is asserted at construction.
"""

from collections.abc import Callable
from datetime import datetime, timezone

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.knowledge.constants import DEFAULT_EMBEDDING_DIMENSION
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.llm.litellm_service import capture_provider_charge_plan
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials

# Pinned to the migration's ``vector(1536)`` column width.
MEMORY_EMBEDDING_DIM = DEFAULT_EMBEDDING_DIMENSION
MEMORY_EMBEDDING_MODEL = DEFAULT_EMBEDDING_MODEL
# Memory embeds one short text per request inside a user's turn, so a slow provider must fail fast rather than hold
# the turn until the 300 s tool timeout. Setting this timeout makes the embedder send each request exactly once (no
# LiteLLM or OpenAI SDK retry), so a failing provider costs one request and at most this many seconds.
MEMORY_EMBEDDING_TIMEOUT_SECONDS = 10.0

_embedder: LiteLLMEmbedder | None = None


async def validate_memory_embedding_pricing(tenant_id: str) -> None:
    """Validate the pinned memory model's effective price without provider I/O.

    Use the same scope-bound credentials/card preflight as embedding dispatch;
    a registry entry or LiteLLM list price alone does not authorize billing.
    No attempt is armed and no budget is reserved by this check.
    """
    credentials = await resolve_tenant_litellm_credentials(tenant_id, DEFAULT_EMBEDDING_MODEL)
    await capture_provider_charge_plan(
        model=DEFAULT_EMBEDDING_MODEL,
        operation="embedding",
        credentials=credentials,
        effective_at=datetime.now(timezone.utc),
    )


def get_memory_embedder() -> LiteLLMEmbedder:
    """Return the process-wide default embedder used for memory vectors."""
    global _embedder
    if _embedder is None:
        embedder = LiteLLMEmbedder(
            model=MEMORY_EMBEDDING_MODEL,
            dimensions=MEMORY_EMBEDDING_DIM,
            resolve_tenant_model_policy=False,
            request_timeout_seconds=MEMORY_EMBEDDING_TIMEOUT_SECONDS,
        )
        resolved_dim = embedder.get_embedding_dimension()
        if resolved_dim != MEMORY_EMBEDDING_DIM:
            raise RuntimeError(
                f"memory embedder dimension {resolved_dim} does not match the pinned "
                f"content_embedding column width {MEMORY_EMBEDDING_DIM}"
            )
        _embedder = embedder
    return _embedder


def _validate_vector(vector: list[float]) -> list[float]:
    if len(vector) != MEMORY_EMBEDDING_DIM:
        raise RuntimeError(f"memory embedding has dimension {len(vector)}, expected {MEMORY_EMBEDDING_DIM}")
    return vector


async def embed_memory_query(query: str, *, on_provider_dispatch: Callable[[], None] | None = None) -> list[float]:
    """Embed a recall query. Raises on failure — callers decide how to degrade."""
    return _validate_vector(await get_memory_embedder().embed_query(query, on_provider_dispatch=on_provider_dispatch))


async def embed_memory_contents(contents: list[str]) -> list[list[float]]:
    """Embed archival memory contents in one batched call (order preserved)."""
    if not contents:
        return []
    vectors = await get_memory_embedder().embed_documents(contents)
    if len(vectors) != len(contents):
        raise RuntimeError(f"memory embedder returned {len(vectors)} vectors for {len(contents)} inputs")
    return [_validate_vector(vector) for vector in vectors]
