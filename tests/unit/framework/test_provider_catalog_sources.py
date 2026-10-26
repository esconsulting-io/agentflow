from typing import Any

import pytest

from framework.llm.provider_catalog_sources import (
    AnthropicProviderCatalogSource,
    GeminiProviderCatalogSource,
    OpenAIProviderCatalogSource,
    ProviderCatalogSourceFailure,
    ProviderCatalogSourceSuccess,
    refresh_http_provider_catalogs,
)


class _PageTransport:
    def __init__(self, pages: dict[str | None, dict[str, Any] | Exception]) -> None:
        self.pages = pages
        self.cursors: list[str | None] = []

    def __call__(self, cursor: str | None) -> dict[str, Any]:
        self.cursors.append(cursor)
        page = self.pages[cursor]
        if isinstance(page, Exception):
            raise page
        return page


class _HttpResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self.payload


class _HttpClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, str | int]]] = []

    def get(self, url: str, *, headers=None, params=None) -> _HttpResponse:
        self.requests.append((url, dict(headers or {}), dict(params or {})))
        if "openai.com" in url:
            return _HttpResponse({"data": [{"id": "gpt-5.4"}]})
        if "anthropic.com" in url:
            return _HttpResponse({"data": [{"id": "claude-sonnet-4-6"}], "has_more": False})
        return _HttpResponse({"models": [{"name": "models/gemini-3-pro"}]})


def test_configured_http_sources_use_first_party_endpoints_and_provider_auth() -> None:
    client = _HttpClient()

    results = refresh_http_provider_catalogs(
        client,
        openai_api_key="openai-secret",
        anthropic_api_key="anthropic-secret",
        gemini_api_key="gemini-secret",
    )

    assert set(results) == {"openai", "anthropic", "google"}
    assert all(isinstance(result, ProviderCatalogSourceSuccess) for result in results.values())
    assert client.requests == [
        (
            "https://api.openai.com/v1/models",
            {"Authorization": "Bearer openai-secret"},
            {},
        ),
        (
            "https://api.anthropic.com/v1/models",
            {"x-api-key": "anthropic-secret", "anthropic-version": "2023-06-01"},
            {"limit": 1000},
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/models",
            {"x-goog-api-key": "gemini-secret"},
            {"pageSize": 1000},
        ),
    ]


def test_gemini_transport_failure_never_persists_or_returns_the_api_key() -> None:
    secret = "gemini-secret-that-must-not-escape"

    class _FailingClient:
        def get(self, url: str, *, headers=None, params=None) -> _HttpResponse:
            assert url == "https://generativelanguage.googleapis.com/v1beta/models"
            assert headers == {"x-goog-api-key": secret}
            assert params == {"pageSize": 1000}
            assert secret not in url
            raise RuntimeError(f"transport failed with x-goog-api-key={secret}")

    result = refresh_http_provider_catalogs(_FailingClient(), gemini_api_key=secret)["google"]

    assert isinstance(result, ProviderCatalogSourceFailure)
    assert result.error_type == "RuntimeError"
    assert result.error == "Provider catalog request failed"
    assert secret not in repr(result)


def test_openai_refresh_collects_every_page_and_preserves_exact_ids_and_metadata() -> None:
    transport = _PageTransport(
        {
            None: {
                "object": "list",
                "data": [{"id": "gpt-5.4", "object": "model", "created": 1, "owned_by": "system"}],
                "has_more": True,
                "last_id": "gpt-5.4",
            },
            "gpt-5.4": {
                "object": "list",
                "data": [{"id": "ft:gpt-5.4:acme:billing:007", "object": "model", "created": 2, "owned_by": "acme"}],
                "has_more": False,
                "last_id": "ft:gpt-5.4:acme:billing:007",
            },
        }
    )

    result = OpenAIProviderCatalogSource(transport).refresh()

    assert isinstance(result, ProviderCatalogSourceSuccess)
    assert result.pages_fetched == 2
    assert transport.cursors == [None, "gpt-5.4"]
    assert [model.provider_model_id for model in result.models] == [
        "gpt-5.4",
        "ft:gpt-5.4:acme:billing:007",
    ]
    assert [model.canonical_id for model in result.models] == [
        "openai/gpt-5.4",
        "openai/ft:gpt-5.4:acme:billing:007",
    ]
    assert result.models[1].metadata["owned_by"] == "acme"


def test_openai_refresh_discards_partial_pages_when_a_later_page_fails() -> None:
    transport = _PageTransport(
        {
            None: {
                "data": [{"id": "gpt-5.4"}],
                "has_more": True,
                "last_id": "gpt-5.4",
            },
            "gpt-5.4": TimeoutError("provider timed out"),
        }
    )

    result = OpenAIProviderCatalogSource(transport).refresh()

    assert isinstance(result, ProviderCatalogSourceFailure)
    assert result.models == ()
    assert result.pages_fetched == 1
    assert result.error_type == "TimeoutError"
    assert result.error == "Provider catalog request timed out"


def test_anthropic_refresh_uses_after_id_until_has_more_is_false() -> None:
    transport = _PageTransport(
        {
            None: {
                "data": [
                    {
                        "type": "model",
                        "id": "claude-sonnet-4-6",
                        "display_name": "Claude Sonnet 4.6",
                        "created_at": "2026-02-17T00:00:00Z",
                    }
                ],
                "has_more": True,
                "first_id": "claude-sonnet-4-6",
                "last_id": "claude-sonnet-4-6",
            },
            "claude-sonnet-4-6": {
                "data": [
                    {
                        "type": "model",
                        "id": "claude-opus-4-8",
                        "display_name": "Claude Opus 4.8",
                        "created_at": "2026-08-01T00:00:00Z",
                    }
                ],
                "has_more": False,
                "first_id": "claude-opus-4-8",
                "last_id": "claude-opus-4-8",
            },
        }
    )

    result = AnthropicProviderCatalogSource(transport).refresh()

    assert isinstance(result, ProviderCatalogSourceSuccess)
    assert transport.cursors == [None, "claude-sonnet-4-6"]
    assert [model.canonical_id for model in result.models] == [
        "anthropic/claude-sonnet-4-6",
        "anthropic/claude-opus-4-8",
    ]
    assert result.models[0].display_name == "Claude Sonnet 4.6"
    assert result.models[0].metadata["created_at"] == "2026-02-17T00:00:00Z"


def test_anthropic_refresh_fails_closed_when_has_more_has_no_last_id() -> None:
    result = AnthropicProviderCatalogSource(
        _PageTransport({None: {"data": [{"id": "claude-sonnet-4-6"}], "has_more": True}})
    ).refresh()

    assert isinstance(result, ProviderCatalogSourceFailure)
    assert result.models == ()
    assert "last_id" in result.error


def test_gemini_refresh_uses_page_token_and_retains_capabilities_and_limits() -> None:
    transport = _PageTransport(
        {
            None: {
                "models": [
                    {
                        "name": "models/gemini-3.1-pro-preview",
                        "baseModelId": "gemini-3.1-pro-preview",
                        "version": "3.1",
                        "displayName": "Gemini 3.1 Pro Preview",
                        "description": "Reasoning model",
                        "inputTokenLimit": 1_048_576,
                        "outputTokenLimit": 65_536,
                        "supportedGenerationMethods": ["generateContent", "countTokens"],
                        "thinking": True,
                        "temperature": 1.0,
                        "maxTemperature": 2.0,
                        "topP": 0.95,
                        "topK": 64,
                    }
                ],
                "nextPageToken": "page-2",
            },
            "page-2": {
                "models": [
                    {
                        "name": "models/text-embedding-005",
                        "baseModelId": "text-embedding-005",
                        "version": "005",
                        "displayName": "Text Embedding 005",
                        "inputTokenLimit": 2_048,
                        "outputTokenLimit": 1,
                        "supportedGenerationMethods": ["embedContent"],
                    }
                ]
            },
        }
    )

    result = GeminiProviderCatalogSource(transport).refresh()

    assert isinstance(result, ProviderCatalogSourceSuccess)
    assert result.source == "google"
    assert transport.cursors == [None, "page-2"]
    assert result.models[0].provider == "google"
    assert result.models[0].provider_model_id == "gemini-3.1-pro-preview"
    assert result.models[0].canonical_id == "gemini/gemini-3.1-pro-preview"
    assert result.models[0].capabilities == {
        "supported_generation_methods": ["generateContent", "countTokens"],
        "thinking": True,
    }
    assert result.models[0].limits == {"input_tokens": 1_048_576, "output_tokens": 65_536}
    assert result.models[0].metadata["resource_name"] == "models/gemini-3.1-pro-preview"
    assert result.models[0].metadata["topK"] == 64


def test_gemini_refresh_fails_on_duplicate_canonical_ids_in_different_pages() -> None:
    transport = _PageTransport(
        {
            None: {
                "models": [{"name": "models/gemini-flash", "baseModelId": "gemini-flash"}],
                "nextPageToken": "again",
            },
            "again": {"models": [{"name": "models/gemini-flash", "baseModelId": "gemini-flash"}]},
        }
    )

    result = GeminiProviderCatalogSource(transport).refresh()

    assert isinstance(result, ProviderCatalogSourceFailure)
    assert result.models == ()
    assert result.pages_fetched == 2
    assert result.error == "Duplicate canonical model ID: gemini/gemini-flash"


@pytest.mark.parametrize(
    ("source", "expected_id"),
    [
        (
            OpenAIProviderCatalogSource(
                _PageTransport({None: {"data": [{"id": "same"}, {"id": "same"}], "has_more": False}})
            ),
            "openai/same",
        ),
        (
            AnthropicProviderCatalogSource(
                _PageTransport({None: {"data": [{"id": "same"}, {"id": "same"}], "has_more": False}})
            ),
            "anthropic/same",
        ),
    ],
)
def test_duplicate_canonical_ids_fail_the_entire_source_refresh(source: Any, expected_id: str) -> None:
    result = source.refresh()

    assert isinstance(result, ProviderCatalogSourceFailure)
    assert result.models == ()
    assert result.error == f"Duplicate canonical model ID: {expected_id}"
