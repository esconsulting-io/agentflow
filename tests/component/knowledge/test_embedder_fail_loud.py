import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.medium, pytest.mark.mock_only]


@pytest.fixture
def st_embedder_module(monkeypatch):
    # The root conftest stubs ``sentence_transformers.SentenceTransformer`` to
    # ``object``; ``object("model-name")`` raises TypeError, so model loading
    # fails exactly as it would when the real package/weights are unavailable.
    from framework.knowledge.embedders import sentence_transformer as st_mod

    st_mod._MODEL_CACHE.clear()
    monkeypatch.delenv(st_mod._FAKE_EMBEDDINGS_FLAG, raising=False)
    yield st_mod
    st_mod._MODEL_CACHE.clear()


async def test_embedder_raises_on_load_failure_without_flag(st_embedder_module):
    embedder = st_embedder_module.SentenceTransformerEmbedder(model_name="all-MiniLM-L6-v2")

    with pytest.raises(RuntimeError, match=st_embedder_module._FAKE_EMBEDDINGS_FLAG):
        await embedder.initialize()

    # The unusable fake must never be silently substituted.
    assert embedder.model is None
    assert "all-MiniLM-L6-v2" not in st_embedder_module._MODEL_CACHE


async def test_embedder_uses_fake_only_with_explicit_flag(st_embedder_module, monkeypatch):
    monkeypatch.setenv(st_embedder_module._FAKE_EMBEDDINGS_FLAG, "true")
    embedder = st_embedder_module.SentenceTransformerEmbedder(model_name="all-MiniLM-L6-v2")

    await embedder.initialize()

    assert isinstance(embedder.model, st_embedder_module._FakeEmbeddingModel)
    vector = await embedder.embed_query("hello world")
    assert len(vector) == embedder.get_embedding_dimension()
