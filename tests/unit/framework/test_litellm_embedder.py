from unittest.mock import AsyncMock

import pytest

from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("model", "expected_dimension"),
    [
        ("openai/text-embedding-3-large", 3072),
        ("openai/text-embedding-3-small", 1536),
        ("openai/text-embedding-ada-002", 1536),
        ("cohere/embed-english-v3.0", 1024),
        ("cohere/embed-multilingual-v3.0", 1024),
        ("cohere/embed-english-light-v3.0", 384),
        ("cohere/embed-multilingual-light-v3.0", 384),
        ("OPENAI/TEXT-EMBEDDING-3-LARGE", 3072),
        ("bedrock/amazon.titan-embed-text-v1", 1536),
        ("bedrock/amazon.titan-embed-text-v2:0", 1024),
        ("openrouter/openai/text-embedding-3-small", 1536),
        ("vertex_ai/text-embedding-004", 768),
        ("gemini/gemini-embedding-001", 3072),
        ("google/gemini-embedding-001", 3072),
        ("azure/text-embedding-3-large", 3072),
        ("databricks/databricks-bge-large-en", 1024),
        ("custom/unknown-embedder", None),
    ],
)
async def test_construction_uses_static_model_dimension_without_probe(
    monkeypatch, model: str, expected_dimension: int | None
):
    probe_mock = AsyncMock(side_effect=AssertionError("dimension resolution must not call the external embedding API"))
    monkeypatch.setattr("litellm.aembedding", probe_mock)
    embedder = LiteLLMEmbedder(model=model)

    probe_mock.assert_not_awaited()
    assert embedder.get_embedding_dimension() == expected_dimension


async def test_explicit_dimensions_override_model_default_without_probe(monkeypatch):
    probe_mock = AsyncMock(side_effect=AssertionError("dimension resolution must not call the external embedding API"))
    monkeypatch.setattr("litellm.aembedding", probe_mock)
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-large", dimensions=256)

    probe_mock.assert_not_awaited()
    assert embedder.get_embedding_dimension() == 256
