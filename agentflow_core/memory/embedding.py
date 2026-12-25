"""Tenant-selected embeddings in the existing archival-memory vector space.

Shorter native vectors are zero-extended to the storage width by the helper the
knowledge-base store also uses. This preserves cosine distance without
truncating provider output. Every vector must also carry its exact model ID:
equal storage widths do not imply equal spaces.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from functools import lru_cache

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.llm.billing.provider_charge_plan import capture_provider_charge_plan
from agentflow_core.llm.embedding_dimensions import (
    EMBEDDING_STORAGE_DIMENSION,
    pad_to_storage_dimension,
    require_storable_dimension,
)
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials, resolve_tenant_model

# Storage width of ``memories.content_embedding``; the embedding model itself is resolved per tenant.
MEMORY_EMBEDDING_DIM = EMBEDDING_STORAGE_DIMENSION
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
        enforce_tenant_model_policy=False,
        request_timeout_seconds=MEMORY_EMBEDDING_TIMEOUT_SECONDS,
    )
    _native_dimension(embedder)
    return embedder


def _native_dimension(embedder: LiteLLMEmbedder) -> int:
    return require_storable_dimension(embedder.get_embedding_dimension(), model=embedder.model)


async def embed_memory_query(
    query: str, *, model: str, on_provider_dispatch: Callable[[], None] | None = None
) -> list[float]:
    """Embed a recall query. Raises on failure — callers decide how to degrade."""
    embedder = get_memory_embedder(model)
    return pad_to_storage_dimension(
        await embedder.embed_query(query, on_provider_dispatch=on_provider_dispatch),
        native_dimension=_native_dimension(embedder),
    )


async def embed_memory_contents(contents: list[str], *, model: str) -> list[list[float]]:
    """Embed distinct archival contents once, returning independent vectors in the original order."""
    if not contents:
        return []
    embedder = get_memory_embedder(model)
    unique_contents = list(dict.fromkeys(contents))
    vectors = await embedder.embed_documents(unique_contents)
    if len(vectors) != len(unique_contents):
        raise RuntimeError(f"memory embedder returned {len(vectors)} vectors for {len(unique_contents)} inputs")
    native_dimension = _native_dimension(embedder)
    by_content = {
        content: pad_to_storage_dimension(vector, native_dimension=native_dimension)
        for content, vector in zip(unique_contents, vectors, strict=True)
    }
    return [list(by_content[content]) for content in contents]
