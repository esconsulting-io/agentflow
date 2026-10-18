from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.embedders import litellm_embedder as litellm_embedder_module
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = [
    pytest.mark.unit,
]


def test_default_dimension_uses_litellm_model_metadata(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        litellm_embedder_module.litellm,
        "model_cost",
        {"custom-provider/model-x": {"output_vector_size": 2048}},
        raising=False,
    )

    assert LiteLLMEmbedder._default_dimension("custom-provider/model-x") == 2048


def test_default_dimension_resolves_provider_prefixed_model_via_suffix(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        litellm_embedder_module.litellm,
        "model_cost",
        {"amazon.titan-embed-text-v2:0": {"output_vector_size": 1024}},
        raising=False,
    )

    assert LiteLLMEmbedder._default_dimension("bedrock/amazon.titan-embed-text-v2:0") == 1024


def test_default_dimension_normalizes_bedrock_geo_profile_for_metadata(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        litellm_embedder_module.litellm,
        "model_cost",
        {"cohere.embed-v4:0": {"output_vector_size": 1536}},
        raising=False,
    )

    assert LiteLLMEmbedder._default_dimension("bedrock/eu.cohere.embed-v4:0") == 1536


def test_default_dimension_titan_v2_fallback_without_metadata(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(litellm_embedder_module.litellm, "model_cost", {}, raising=False)

    assert LiteLLMEmbedder._default_dimension("bedrock/amazon.titan-embed-text-v2:0") == 1024


@pytest.mark.asyncio
async def test_prepare_model_updates_dimension_after_policy_remap() -> None:
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=1536)
    embedder._resolve_model = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(model="bedrock/amazon.titan-embed-text-v2:0")
    )

    assert embedder.get_embedding_dimension() == 1536
    await embedder.prepare_model("tenant-a")

    assert embedder.get_embedding_dimension() == 1024


@pytest.mark.parametrize("resolved_model", ["bedrock/eu.cohere.embed-v4:0", "cohere/embed-v4.0"])
def test_embedding_request_shape_uses_resolved_cohere_model_capabilities(resolved_model) -> None:
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=512)

    document_kwargs = embedder._document_embedding_kwargs(resolved_model, ["document"])
    query_kwargs = embedder._query_embedding_kwargs(resolved_model, ["query"])

    assert embedder._dimension_for_model(resolved_model) == 512
    assert document_kwargs["dimensions"] == 512
    assert document_kwargs["input_type"] == "search_document"
    assert query_kwargs["dimensions"] == 512
    assert query_kwargs["input_type"] == "search_query"


def test_embedding_request_shape_drops_configured_input_type_after_symmetric_remap() -> None:
    embedder = LiteLLMEmbedder(model="cohere/embed-english-v3.0", dimensions=1536)

    kwargs = embedder._query_embedding_kwargs("openai/text-embedding-3-small", ["query"])

    assert kwargs["dimensions"] == 1536
    assert "input_type" not in kwargs
