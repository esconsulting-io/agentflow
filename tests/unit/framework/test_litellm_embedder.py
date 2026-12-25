from unittest.mock import AsyncMock

import pytest

from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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


def _rate_limit() -> Exception:
    from litellm.exceptions import RateLimitError

    return RateLimitError("rate limited", llm_provider="openai", model="text-embedding-3-small")


def _auth_error() -> Exception:
    from litellm.exceptions import AuthenticationError

    return AuthenticationError("bad key", llm_provider="openai", model="text-embedding-3-small")


def _batch_embedder(monkeypatch, *, batch_retries: int, failures: dict[str, list[Exception]]):
    """An embedder whose provider dispatch fails per batch (keyed by the batch's first text) as scripted."""
    from types import SimpleNamespace

    from agentflow_core.llm.retry_manager import RetryManager

    real_configure = RetryManager.configure_retry

    def fast_configure(**kwargs):
        kwargs.update(retry_delay=0.001, max_retry_time=0.002)
        return real_configure(**kwargs)

    monkeypatch.setattr(RetryManager, "configure_retry", staticmethod(fast_configure))
    monkeypatch.setattr(
        "agentflow_core.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request", AsyncMock())
    dispatched: list[list[str]] = []

    async def dispatch(kwargs, **_):
        dispatched.append(list(kwargs["input"]))
        scripted = failures.get(kwargs["input"][0])
        if scripted:
            raise scripted.pop(0)
        return SimpleNamespace(data=[{"embedding": [float(len(text))]} for text in kwargs["input"]])

    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", batch_retries=batch_retries)
    monkeypatch.setattr(embedder, "_dispatch_embedding", dispatch)
    return embedder, dispatched


async def test_transient_error_resends_only_the_failed_batch(monkeypatch):
    """A blip on one provider batch re-sends that batch; batches that succeeded are never re-embedded."""
    embedder, dispatched = _batch_embedder(monkeypatch, batch_retries=3, failures={"ccc": [_rate_limit()]})

    vectors = await embedder.embed_documents(["a", "bb", "ccc", "dddd", "eeeee"], batch_size=2)

    assert vectors == [[1.0], [2.0], [3.0], [4.0], [5.0]]
    assert sorted(map(tuple, dispatched)) == [("a", "bb"), ("ccc", "dddd"), ("ccc", "dddd"), ("eeeee",)]


async def test_non_transient_batch_error_is_not_retried(monkeypatch):
    embedder, dispatched = _batch_embedder(monkeypatch, batch_retries=3, failures={"a": [_auth_error()] * 4})

    with pytest.raises(type(_auth_error())):
        await embedder.embed_documents(["a"])
    assert dispatched == [["a"]]


async def test_batch_retries_are_bounded(monkeypatch):
    embedder, dispatched = _batch_embedder(monkeypatch, batch_retries=2, failures={"a": [_rate_limit()] * 5})

    with pytest.raises(type(_rate_limit())):
        await embedder.embed_documents(["a"])
    assert dispatched == [["a"]] * 3


async def test_default_embedder_leaves_retry_to_the_caller(monkeypatch):
    embedder, dispatched = _batch_embedder(monkeypatch, batch_retries=0, failures={"a": [_rate_limit()]})

    with pytest.raises(type(_rate_limit())):
        await embedder.embed_documents(["a"])
    assert dispatched == [["a"]]
