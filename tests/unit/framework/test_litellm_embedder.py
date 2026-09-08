from unittest.mock import AsyncMock

import pytest

from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("model", "expected_dimension"),
    [
        ("openai/text-embedding-3-large", 3072),
        ("openai/text-embedding-3-small", 1536),
        ("openai/text-embedding-ada-002", 1536),
        ("cohere/embed-english-v3.0", 1024),
        ("voyage/voyage-02", 1024),
        ("voyage/voyage-3", 1024),
        ("OPENAI/TEXT-EMBEDDING-3-LARGE", 3072),
        ("bedrock/amazon.titan-embed-text-v1", 1536),
        ("bedrock/amazon.titan-embed-text-v2:0", 1024),
        ("openrouter/openai/text-embedding-3-small", 1536),
        ("custom/unknown-embedder", 768),
    ],
)
async def test_initialize_uses_static_model_dimension_without_probe(monkeypatch, model: str, expected_dimension: int):
    embedder = LiteLLMEmbedder(model=model)
    probe_mock = AsyncMock(side_effect=AssertionError("initialize() must not call external embedding API"))
    monkeypatch.setattr("framework.knowledge.embedders.litellm_embedder.litellm.aembedding", probe_mock)

    await embedder.initialize()

    probe_mock.assert_not_awaited()
    assert embedder.get_embedding_dimension() == expected_dimension


async def test_explicit_dimensions_override_model_default_without_probe(monkeypatch):
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-large", dimensions=256)
    probe_mock = AsyncMock(side_effect=AssertionError("initialize() must not call external embedding API"))
    monkeypatch.setattr("framework.knowledge.embedders.litellm_embedder.litellm.aembedding", probe_mock)

    await embedder.initialize()

    probe_mock.assert_not_awaited()
    assert embedder.get_embedding_dimension() == 256
