"""Embedding vector widths: a model's native output size and the fixed storage width of every vector column."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from pathlib import Path
from types import MappingProxyType

# Width of ``kb_documents.embedding`` and ``memories.content_embedding``. A model that accepts a ``dimensions``
# request parameter is asked for exactly this width; a narrower native vector is zero-extended to it, which leaves
# cosine distance unchanged.
EMBEDDING_STORAGE_DIMENSION = 1536


@dataclass(frozen=True)
class EmbeddingCapabilities:
    native_dimension: int
    accepts_dimensions: bool = False
    document_input_type: str | None = None
    query_input_type: str | None = None

    def __post_init__(self) -> None:
        if type(self.native_dimension) is not int or self.native_dimension <= 0:
            raise ValueError("Embedding native_dimension must be a positive integer")
        if type(self.accepts_dimensions) is not bool:
            raise ValueError("Embedding accepts_dimensions must be a boolean")
        if (self.document_input_type is None) != (self.query_input_type is None):
            raise ValueError("Embedding input types must declare both document and query values")
        for value in (self.document_input_type, self.query_input_type):
            if value is not None and (type(value) is not str or not value or value != value.strip()):
                raise ValueError("Embedding input types must be nonempty unpadded strings")


def _legacy_embedding_capabilities() -> dict[str, EmbeddingCapabilities]:
    payload = json.loads((Path(__file__).with_name("catalog") / "embedding_compatibility.json").read_text())
    if payload["schema"] != "agentflow.embedding-compatibility.v1":
        raise ValueError("Invalid embedding compatibility catalog schema")
    capabilities = {}
    for model, entry in payload["models"].items():
        if not isinstance(model, str) or "/" not in model or model != model.strip():
            raise ValueError("Embedding compatibility routes must be provider-qualified IDs")
        key = model.lower()
        if key in capabilities:
            raise ValueError(f"Duplicate embedding compatibility route {model!r}")
        capabilities[key] = EmbeddingCapabilities(**entry["capabilities"])
    return capabilities


# Exact qualified routes, including supported legacy widths. A route's spelling cannot confer another provider's
# capabilities. These widths are independent of LiteLLM's mutable pricing/model metadata.
CORE_EMBEDDING_CAPABILITIES = MappingProxyType(
    {
        **_legacy_embedding_capabilities(),
        "openrouter/openai/text-embedding-3-small": EmbeddingCapabilities(1536, accepts_dimensions=True),
        "cohere/embed-english-v3.0": EmbeddingCapabilities(
            1024, document_input_type="search_document", query_input_type="search_query"
        ),
        "cohere/embed-multilingual-v3.0": EmbeddingCapabilities(
            1024, document_input_type="search_document", query_input_type="search_query"
        ),
        "cohere/embed-english-light-v3.0": EmbeddingCapabilities(
            384, document_input_type="search_document", query_input_type="search_query"
        ),
        "cohere/embed-multilingual-light-v3.0": EmbeddingCapabilities(
            384, document_input_type="search_document", query_input_type="search_query"
        ),
        "bedrock/eu.cohere.embed-v4:0": EmbeddingCapabilities(
            1536, accepts_dimensions=True, document_input_type="search_document", query_input_type="search_query"
        ),
        "voyage/voyage-3-large": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-3.5": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-3.5-lite": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-3": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-3-lite": EmbeddingCapabilities(512, document_input_type="document", query_input_type="query"),
        "voyage/voyage-code-3": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-finance-2": EmbeddingCapabilities(
            1024, document_input_type="document", query_input_type="query"
        ),
        "voyage/voyage-law-2": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
        "voyage/voyage-large-2": EmbeddingCapabilities(1536, document_input_type="document", query_input_type="query"),
        "voyage/voyage-2": EmbeddingCapabilities(1024, document_input_type="document", query_input_type="query"),
    }
)


class EmbeddingDimensionError(RuntimeError):
    """An embedding model or vector does not fit the fixed storage width."""


def embedding_model_capabilities(model: str) -> EmbeddingCapabilities | None:
    from framework.extensions.contributions import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.contributions
        extension_contribution_registry,
    )

    # Registration validates route/provider ownership. Extensions declare only their exact contributed identity.
    specification = extension_contribution_registry.platform_model_spec(model)
    if specification is not None and specification.embedding is not None:
        return specification.embedding
    # Preserve the historical case-insensitive lookup for known Core routes, without suffix/name inference.
    return CORE_EMBEDDING_CAPABILITIES.get(model.lower())


def embedding_model_dimension(model: str) -> int | None:
    """Return the exact declared native width, or None when this qualified route is unknown."""
    capabilities = embedding_model_capabilities(model)
    return capabilities.native_dimension if capabilities is not None else None


def embedding_model_accepts_dimensions(model: str) -> bool:
    """Whether this exact route declares a provider output-dimensions parameter."""
    capabilities = embedding_model_capabilities(model)
    return capabilities.accepts_dimensions if capabilities is not None else False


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
