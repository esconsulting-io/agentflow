"""Embedding vector widths: a model's native output size and the fixed storage width of every vector column."""

from __future__ import annotations

from collections.abc import Sequence
import contextlib

import litellm

from framework.billing.bedrock_billing_dimensions import BedrockBillingDimensionError, bedrock_pricing_model_id
from framework.llm.usage_helpers import model_cost_candidates

# Width of ``kb_documents.embedding`` and ``memories.content_embedding``. A model that accepts a ``dimensions``
# request parameter is asked for exactly this width; a narrower native vector is zero-extended to it, which leaves
# cosine distance unchanged.
EMBEDDING_STORAGE_DIMENSION = 1536

# Cohere v3 widths are fixed by the model; LiteLLM 1.111 omits this metadata.
# https://docs.cohere.com/docs/cohere-embed
_COHERE_V3_DIMENSIONS = {
    "cohere/embed-english-v3.0": 1024,
    "cohere/embed-multilingual-v3.0": 1024,
    "cohere/embed-english-light-v3.0": 384,
    "cohere/embed-multilingual-light-v3.0": 384,
}


class EmbeddingDimensionError(RuntimeError):
    """An embedding model or vector does not fit the fixed storage width."""


def embedding_model_dimension(model: str) -> int | None:
    """Return a model's fixed or published native output width, or ``None`` when it is unknown."""
    if model.lower() in _COHERE_V3_DIMENSIONS:
        return _COHERE_V3_DIMENSIONS[model.lower()]
    metadata_models = [model]
    if model.startswith(("bedrock/", "bedrock/converse/")):
        with contextlib.suppress(BedrockBillingDimensionError):
            metadata_models.append(bedrock_pricing_model_id(model))
    candidates = dict.fromkeys(
        candidate for metadata_model in metadata_models for candidate in model_cost_candidates(metadata_model)
    )
    for candidate in candidates:
        output_vector_size = litellm.model_cost.get(candidate, {}).get("output_vector_size")
        if isinstance(output_vector_size, int) and output_vector_size > 0:
            return output_vector_size
    return None


def embedding_model_accepts_dimensions(model: str) -> bool:
    """Whether the provider honours a ``dimensions`` request parameter for this model."""
    normalized = model.lower()
    return "text-embedding-3" in normalized or "cohere.embed-v4" in normalized or "cohere/embed-v4" in normalized


def require_storable_dimension(dimension: int | None, *, model: str) -> int:
    """Return ``dimension`` when a vector of that width fits the storage column; raise otherwise."""
    if dimension is None:
        raise EmbeddingDimensionError(
            f"Embedding model '{model}' has no known vector dimension, so its vectors cannot be stored."
        )
    if not 0 < dimension <= EMBEDDING_STORAGE_DIMENSION:
        raise EmbeddingDimensionError(
            f"Embedding model '{model}' produces {dimension}-dimension vectors; stored vectors are "
            f"{EMBEDDING_STORAGE_DIMENSION}-dimension, so the model must produce at most that many."
        )
    return dimension


def storage_dimension_for_model(model: str) -> int:
    """Return the width ``model`` delivers when asked for the storage width; raise when it cannot be stored."""
    if embedding_model_accepts_dimensions(model):
        return EMBEDDING_STORAGE_DIMENSION
    return require_storable_dimension(embedding_model_dimension(model), model=model)


def pad_to_storage_dimension(vector: Sequence[float], *, native_dimension: int) -> list[float]:
    """Zero-extend one ``native_dimension``-wide vector to the storage width."""
    if not 0 < native_dimension <= EMBEDDING_STORAGE_DIMENSION:
        raise EmbeddingDimensionError(
            f"A {native_dimension}-dimension embedding does not fit the {EMBEDDING_STORAGE_DIMENSION}-dimension "
            "storage column."
        )
    if len(vector) != native_dimension:
        raise EmbeddingDimensionError(f"Embedding has dimension {len(vector)}, expected {native_dimension}.")
    return [float(value) for value in vector] + [0.0] * (EMBEDDING_STORAGE_DIMENSION - native_dimension)
