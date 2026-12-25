from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.llm.embedding_dimensions import (
    EmbeddingCapabilities,
    EmbeddingDimensionError,
    embedding_model_accepts_dimensions,
    embedding_model_dimension,
    storage_dimension_for_model,
)


@pytest.mark.parametrize(
    "model",
    [
        "custom-provider/model-x",
        "other/text-embedding-3-small",
        "openai/future-text-embedding-3",
        "other/cohere.embed-v4:0",
        "other/voyage-3",
        "other/text-embedding-004",
    ],
)
def test_unknown_routes_cannot_borrow_runtime_metadata_or_name_capabilities(monkeypatch, model):
    import litellm

    monkeypatch.setattr(
        litellm,
        "model_cost",
        {model: {"output_vector_size": 512}, model.rsplit("/", 1)[-1]: {"output_vector_size": 1024}},
    )
    assert LiteLLMEmbedder(model=model, dimensions=512).get_embedding_dimension() is None
    assert embedding_model_accepts_dimensions(model) is False
    embedder = LiteLLMEmbedder(model=model, dimensions=512)
    assert "dimensions" not in embedder._query_embedding_kwargs(model, ["query"])
    assert "input_type" not in embedder._query_embedding_kwargs(model, ["query"])
    assert "input_type" not in embedder._document_embedding_kwargs(model, ["document"])
    with pytest.raises(EmbeddingDimensionError, match="no known vector dimension"):
        storage_dimension_for_model(model)


@pytest.mark.parametrize(
    "capabilities",
    [
        EmbeddingCapabilities(768, document_input_type="passage", query_input_type="question"),
        EmbeddingCapabilities(3072, True),
    ],
)
def test_extension_dimensions_belong_only_to_exact_registered_route(capabilities):
    from agentflow_core.extensions import register_platform_model_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.llm.model_registry import ModelSpec, get_model_category, get_supported_embedding_model_ids

    model = "custom-provider/semantic-vectors"
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_platform_model_policy(
            "declared-embedding-dimensions",
            model_specs={
                model: ModelSpec(
                    name="Extension vectors",
                    context_window=8192,
                    provider="custom-provider",
                    released_at="2026-01-01",
                    embedding=capabilities,
                )
            },
            platform_model_replacements={},
        )
        assert get_model_category(model) == "embedding"
        assert model in get_supported_embedding_model_ids()
        embedder = LiteLLMEmbedder(model=model, dimensions=512)
        assert embedding_model_dimension(model) == capabilities.native_dimension
        assert embedder.get_embedding_dimension() == (512 if capabilities.accepts_dimensions else 768)
        assert ("dimensions" in embedder._query_embedding_kwargs(model, ["query"])) == capabilities.accepts_dimensions
        assert (
            embedder._document_embedding_kwargs(model, ["document"]).get("input_type")
            == capabilities.document_input_type
        )
        assert embedder._query_embedding_kwargs(model, ["query"]).get("input_type") == capabilities.query_input_type
        assert storage_dimension_for_model(model) == (1536 if capabilities.accepts_dimensions else 768)
        for other_route in ("other/semantic-vectors", "semantic-vectors", "custom-provider/semantic-vectors-future"):
            assert embedding_model_dimension(other_route) is None
            assert embedding_model_accepts_dimensions(other_route) is False
    finally:
        extension_contribution_registry.restore(snapshot)
    assert embedding_model_dimension(model) is None


async def test_prepare_model_updates_dimension_after_policy_remap() -> None:
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=1536)
    embedder._resolve_model = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(model="bedrock/amazon.titan-embed-text-v2:0")
    )

    assert embedder.get_embedding_dimension() == 1536
    await embedder.prepare_model("tenant-a")

    assert embedder.get_embedding_dimension() == 1024


@pytest.mark.parametrize(
    "resolved_model,expected_width,dimensions,document_type,query_type",
    [
        ("bedrock/eu.cohere.embed-v4:0", 512, 512, "search_document", "search_query"),
        ("cohere/embed-v4.0", 512, 512, "search_document", "search_query"),
        ("cohere/embed-english-light-v3.0", 384, None, "search_document", "search_query"),
        ("voyage/voyage-large-2", 1536, None, "document", "query"),
        ("voyage/voyage-3-lite", 512, None, "document", "query"),
    ],
)
async def test_embedding_requests_use_only_resolved_route_capabilities(
    monkeypatch, resolved_model, expected_width, dimensions, document_type, query_type
) -> None:
    from agentflow_core.llm.providers.embeddings import aembedding_with_exact_provider_receipt

    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=512)
    provider = AsyncMock(return_value=SimpleNamespace(data=[], usage={"prompt_tokens": 1}))
    monkeypatch.setattr("litellm.aembedding", provider)
    await aembedding_with_exact_provider_receipt(
        single_attempt=False, **embedder._document_embedding_kwargs(resolved_model, ["document"])
    )
    await aembedding_with_exact_provider_receipt(
        single_attempt=False, **embedder._query_embedding_kwargs(resolved_model, ["query"])
    )
    document_kwargs, query_kwargs = [call.kwargs for call in provider.await_args_list]
    assert embedder._dimension_for_model(resolved_model) == expected_width
    assert document_kwargs["model"] == query_kwargs["model"] == resolved_model
    assert document_kwargs.get("dimensions") == query_kwargs.get("dimensions") == dimensions
    assert document_kwargs["input_type"] == document_type
    assert query_kwargs["input_type"] == query_type


def test_embedding_request_shape_drops_configured_input_type_after_symmetric_remap() -> None:
    embedder = LiteLLMEmbedder(model="cohere/embed-english-v3.0", dimensions=1536)

    kwargs = embedder._query_embedding_kwargs("openai/text-embedding-3-small", ["query"])

    assert kwargs["dimensions"] == 1536
    assert "input_type" not in kwargs
