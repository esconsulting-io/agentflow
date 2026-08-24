"""Audit tests for the LiteLLM request cache configuration.

Verifies PR #212's scoping decision: the ``type=\"redis\"`` cache only wraps
embedding and rerank calls (where exact-match hashing produces real hits)
and NOT ``completion``/``acompletion`` calls (where conversation history
ensures every hash is unique and the Redis round-trip is wasted).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


def _fresh_service(monkeypatch, *, redis_url: str | None = None):
    """Build a LiteLLMService with real init but mocked litellm module so we
    can capture the arguments it passes to ``enable_cache``.
    """
    monkeypatch.setenv("LITELLM_SEMANTIC_CACHE", "true")
    if redis_url is None:
        monkeypatch.delenv("REDIS_URL", raising=False)
    else:
        monkeypatch.setenv("REDIS_URL", redis_url)

    # The config module reads REDIS_URL at import time. Force the constant to
    # reflect whatever we just set so LiteLLMService sees the current value.
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url, raising=False)
    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "REDIS_URL", redis_url, raising=False)

    enable_cache_mock = MagicMock()
    mock_litellm = MagicMock()
    mock_litellm.enable_cache = enable_cache_mock
    mock_litellm.cache = None
    with patch.object(litellm_service, "_litellm_any", mock_litellm):
        litellm_service.LiteLLMService(default_model="openai/gpt-5.4")
    return enable_cache_mock


def test_cache_call_types_exclude_completion(monkeypatch):
    """The biggest audit finding: chat-completion exact-match caching is
    useless because conversation history changes every turn. Removing it
    saves a Redis round-trip per request.
    """
    enable_cache_mock = _fresh_service(monkeypatch, redis_url="redis://localhost:6379")
    assert enable_cache_mock.call_count == 1
    call_kwargs = enable_cache_mock.call_args.kwargs
    call_types = set(call_kwargs.get("supported_call_types") or [])
    assert "completion" not in call_types
    assert "acompletion" not in call_types


def test_cache_call_types_include_embedding_and_rerank(monkeypatch):
    """Embeddings and rerank are deterministic on their inputs, so
    exact-match caching is genuinely useful there.
    """
    enable_cache_mock = _fresh_service(monkeypatch, redis_url="redis://localhost:6379")
    call_types = set(enable_cache_mock.call_args.kwargs.get("supported_call_types") or [])
    assert "embedding" in call_types
    assert "aembedding" in call_types
    assert "rerank" in call_types
    assert "arerank" in call_types


def test_cache_uses_redis_backend_when_redis_url_set(monkeypatch):
    enable_cache_mock = _fresh_service(monkeypatch, redis_url="redis://localhost:6379")
    call_kwargs = enable_cache_mock.call_args.kwargs
    assert call_kwargs.get("type") == "redis"
    assert call_kwargs.get("host") == "localhost"
    assert call_kwargs.get("port") == 6379


def test_cache_falls_back_to_local_when_redis_url_absent(monkeypatch):
    enable_cache_mock = _fresh_service(monkeypatch, redis_url=None)
    call_kwargs = enable_cache_mock.call_args.kwargs
    assert call_kwargs.get("type") == "local"


def test_cache_disabled_when_env_flag_false(monkeypatch):
    monkeypatch.setenv("LITELLM_SEMANTIC_CACHE", "false")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379")

    from config import settings as config_settings
    from framework.llm import litellm_service

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)
    monkeypatch.setattr(litellm_service, "REDIS_URL", "redis://localhost:6379", raising=False)

    enable_cache_mock = MagicMock()
    mock_litellm = MagicMock()
    mock_litellm.enable_cache = enable_cache_mock
    mock_litellm.cache = None
    with patch.object(litellm_service, "_litellm_any", mock_litellm):
        litellm_service.LiteLLMService(default_model="openai/gpt-5.4")

    enable_cache_mock.assert_not_called()


def test_cache_is_initialized_once_per_process(monkeypatch):
    monkeypatch.setenv("LITELLM_SEMANTIC_CACHE", "true")
    from framework.llm import litellm_service

    enable_cache = MagicMock()
    mock_litellm = MagicMock(cache=None, enable_cache=enable_cache)

    def install_cache(**_kwargs):
        mock_litellm.cache = MagicMock()

    enable_cache.side_effect = install_cache
    with patch.object(litellm_service, "_litellm_any", mock_litellm):
        litellm_service.LiteLLMService(default_model="openai/gpt-5.4")
        litellm_service.LiteLLMService(default_model="openai/gpt-5.4-mini")

    enable_cache.assert_called_once()


async def test_request_cache_shutdown_disconnects_and_disables(monkeypatch):
    from framework.llm import litellm_service

    cache = MagicMock()
    cache.disconnect = AsyncMock()
    mock_litellm = MagicMock(cache=cache)
    with patch.object(litellm_service, "_litellm_any", mock_litellm):
        await litellm_service.close_litellm_request_cache()

    cache.disconnect.assert_awaited_once_with()
    mock_litellm.disable_cache.assert_called_once_with()
