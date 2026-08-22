from unittest.mock import AsyncMock

import pytest

import framework.knowledge.embedders.litellm_embedder as litellm_embedder_module
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


@pytest.mark.parametrize(
    ("model", "expected_dimension"),
    [
        ("openai/text-embedding-3-large", 3072),
        ("openai/text-embedding-3-small", 1536),
        ("openai/text-embedding-ada-002", 1536),
        ("cohere/embed-english-v3.0", 1024),
        ("voyage/voyage-3", 1024),
        ("bedrock/amazon.titan-embed-text-v1", 1536),
        ("bedrock/amazon.titan-embed-text-v2:0", 1024),
        ("openrouter/openai/text-embedding-3-small", 1536),
        ("custom/provider-unknown", 768),
        ("OPENAI/TEXT-EMBEDDING-3-LARGE", 3072),
    ],
)
def test_model_default_embedding_dimensions_are_stable(model: str, expected_dimension: int):
    """Guard the static dimension mapping used at initialization time."""
    embedder = LiteLLMEmbedder(model=model)
    assert embedder.get_embedding_dimension() == expected_dimension


def test_explicit_dimensions_override_model_defaults():
    embedder = LiteLLMEmbedder(
        model="openai/text-embedding-3-large",
        dimensions=256,
    )
    assert embedder.get_embedding_dimension() == 256


@pytest.mark.asyncio
async def test_initialize_does_not_probe_embedding_provider(monkeypatch: pytest.MonkeyPatch):
    """
    Regression guard: initialize() must never make a live embedding call.

    This prevents startup-time API traffic and failures when credentials are missing.
    """
    probe = AsyncMock(side_effect=AssertionError("initialize() must not call litellm.aembedding"))
    monkeypatch.setattr(litellm_embedder_module.litellm, "aembedding", probe)

    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    await embedder.initialize()

    probe.assert_not_awaited()
    assert embedder.get_embedding_dimension() == 1536
