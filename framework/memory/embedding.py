"""Tenant-selected embeddings in the existing archival-memory vector space.

Shorter native vectors are explicitly zero-extended to the storage width. This
preserves cosine distance without truncating provider output. Every vector must
also carry its exact model ID: equal storage widths do not imply equal spaces.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from functools import lru_cache

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.database.connection import get_current_tenant
from framework.knowledge.constants import DEFAULT_EMBEDDING_DIMENSION
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.llm.litellm_service import capture_provider_charge_plan
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials, resolve_tenant_model

# Storage width remains compatible with existing OpenAI vectors. The model
# constant identifies historical rows/fixtures; new operations resolve policy.
MEMORY_EMBEDDING_DIM = DEFAULT_EMBEDDING_DIMENSION
MEMORY_EMBEDDING_MODEL = DEFAULT_EMBEDDING_MODEL
# Memory embeds one short text per request inside a user's turn, so a slow provider must fail fast rather than hold
# the turn until the 300 s tool timeout. Setting this timeout makes the embedder send each request exactly once (no
# LiteLLM or OpenAI SDK retry), so a failing provider costs one request and at most this many seconds.
MEMORY_EMBEDDING_TIMEOUT_SECONDS = 10.0


async def resolve_memory_embedding_model(tenant_id: str | None = None) -> str:
    """Capture one permitted model for both dispatch and vector provenance."""
    resolved = await resolve_tenant_model(
        tenant_id if tenant_id is not None else get_current_tenant(), DEFAULT_EMBEDDING_MODEL
    )
    get_memory_embedder(resolved.model)  # Reject unsupported widths before paid I/O.
    return resolved.model


async def validate_memory_embedding_pricing(tenant_id: str) -> None:
    """Validate the tenant memory model's effective price without provider I/O.

    Use the same scope-bound credentials/card preflight as embedding dispatch;
    a registry entry or LiteLLM list price alone does not authorize billing.
    No attempt is armed and no budget is reserved by this check.
    """
    model = await resolve_memory_embedding_model(tenant_id)
    credentials = await resolve_tenant_litellm_credentials(tenant_id, model)
    await capture_provider_charge_plan(
        model=model,
        operation="embedding",
        credentials=credentials,
        effective_at=datetime.now(timezone.utc),
    )


@lru_cache(maxsize=8)
def get_memory_embedder(model: str) -> LiteLLMEmbedder:
    """Reuse bounded, model-specific embedders without remapping after capture."""
    embedder = LiteLLMEmbedder(
        model=model,
        dimensions=MEMORY_EMBEDDING_DIM,
        resolve_tenant_model_policy=False,
        request_timeout_seconds=MEMORY_EMBEDDING_TIMEOUT_SECONDS,
    )
    _native_dimension(embedder)
    return embedder


def _native_dimension(embedder: LiteLLMEmbedder) -> int:
    resolved_dim = embedder.get_embedding_dimension()
    if resolved_dim is None or not 0 < resolved_dim <= MEMORY_EMBEDDING_DIM:
        raise RuntimeError(f"memory embedder dimension {resolved_dim} must be between 1 and {MEMORY_EMBEDDING_DIM}")
    return resolved_dim


def _storage_vector(vector: list[float], native_dimension: int) -> list[float]:
    if len(vector) != native_dimension:
        raise RuntimeError(f"memory embedding has dimension {len(vector)}, expected {native_dimension}")
    return vector + [0.0] * (MEMORY_EMBEDDING_DIM - native_dimension)


async def embed_memory_query(
    query: str, *, model: str, on_provider_dispatch: Callable[[], None] | None = None
) -> list[float]:
    """Embed a recall query. Raises on failure — callers decide how to degrade."""
    embedder = get_memory_embedder(model)
    return _storage_vector(
        await embedder.embed_query(query, on_provider_dispatch=on_provider_dispatch), _native_dimension(embedder)
    )


async def embed_memory_contents(contents: list[str], *, model: str) -> list[list[float]]:
    """Embed archival memory contents in one batched call (order preserved)."""
    if not contents:
        return []
    embedder = get_memory_embedder(model)
    vectors = await embedder.embed_documents(contents)
    if len(vectors) != len(contents):
        raise RuntimeError(f"memory embedder returned {len(vectors)} vectors for {len(contents)} inputs")
    native_dimension = _native_dimension(embedder)
    return [_storage_vector(vector, native_dimension) for vector in vectors]
