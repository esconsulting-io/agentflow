import asyncio
import json

import httpx
import pytest

from framework.exceptions import ToolError
from tools.research import search_web as search_web_mod

pytestmark = pytest.mark.asyncio


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: dict | None = None,
        text: str = "",
        json_error: Exception | None = None,
    ):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self._json_error = json_error

    def json(self) -> dict:
        if self._json_error:
            raise self._json_error
        return self._payload


class _FakeClient:
    def __init__(self, response: _FakeResponse):
        self.response = response

    async def post(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return self.response


async def _resolve_key(*args, **kwargs) -> str:  # noqa: ANN002, ANN003
    return "perplexity-key"


async def test_search_web_missing_key_is_tenant_configuration_error(monkeypatch):
    async def not_configured(*args, **kwargs):  # noqa: ANN002, ANN003
        raise ToolError(
            "Perplexity integration is not configured.",
            tool_name="search_web",
            error_type="INTEGRATION_NOT_CONFIGURED",
            is_retryable=False,
        )

    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", not_configured)

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "CONFIGURATION_ERROR"
    assert error.is_retryable is False
    assert "tenant" in error.message
    assert "LLM config / external keys" in error.message


async def test_search_web_preserves_non_configuration_tool_errors(monkeypatch):
    original = ToolError(
        "resolver unavailable",
        tool_name="search_web",
        error_type="PROVIDER_ERROR",
        is_retryable=True,
    )

    async def resolver_error(*args, **kwargs):  # noqa: ANN002, ANN003
        raise original

    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", resolver_error)

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    assert exc_info.value is original


async def test_search_web_429_is_retryable_rate_limit(monkeypatch):
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(
        search_web_mod,
        "_get_perplexity_http_client",
        lambda: _FakeClient(_FakeResponse(429, text='{"error":"rate limit"}')),
    )

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "RATE_LIMITED"
    assert error.is_retryable is True


async def test_search_web_400_is_non_retryable_validation_error(monkeypatch):
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(
        search_web_mod,
        "_get_perplexity_http_client",
        lambda: _FakeClient(_FakeResponse(400, text='{"error":"bad request"}')),
    )

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "VALIDATION_ERROR"
    assert error.is_retryable is False


@pytest.mark.parametrize(
    ("status_code", "error_type", "is_retryable"),
    [
        (401, "CONFIGURATION_ERROR", False),
        (403, "CONFIGURATION_ERROR", False),
        (500, "PROVIDER_ERROR", True),
    ],
)
async def test_search_web_provider_status_mappings(monkeypatch, status_code, error_type, is_retryable):
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(
        search_web_mod,
        "_get_perplexity_http_client",
        lambda: _FakeClient(_FakeResponse(status_code, text='{"error":"provider error"}')),
    )

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == error_type
    assert error.is_retryable is is_retryable


async def test_search_web_malformed_provider_json_is_non_retryable(monkeypatch):
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(
        search_web_mod,
        "_get_perplexity_http_client",
        lambda: _FakeClient(_FakeResponse(200, json_error=ValueError("not json"))),
    )

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "PROVIDER_ERROR"
    assert error.is_retryable is False


async def test_search_web_malformed_query_is_validation_error():
    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("   ")

    error = exc_info.value
    assert error.error_type == "VALIDATION_ERROR"
    assert error.is_retryable is False


async def test_search_web_payload_dedupes_source_urls_and_counts_synthesis_slot(monkeypatch):
    source_url_1 = "https://example.com/alpha"
    source_url_2 = "https://example.com/beta"
    source_url_3 = "https://example.com/gamma"
    response = _FakeResponse(
        200,
        payload={
            "choices": [{"message": {"content": "Short synthesis."}}],
            "citations": [source_url_1, source_url_2, source_url_3],
            "search_results": [
                {"title": "Alpha", "snippet": "Alpha summary.", "url": source_url_1, "date": "2026-07-01"},
                {"title": "Beta", "snippet": "Beta summary.", "url": source_url_2, "date": "2026-07-02"},
                {"title": "Gamma", "snippet": "Gamma summary.", "url": source_url_3, "date": "2026-07-03"},
            ],
        },
    )
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _FakeClient(response))

    single_item_result = await search_web_mod.search_web_text("latest agent research", num_results=1)
    assert len(single_item_result["results"]) == 1
    assert single_item_result["results"][0]["metadata"]["source_type"] == "ai_synthesis"
    assert source_url_1 not in json.dumps(single_item_result)

    two_item_result = await search_web_mod.search_web_text("latest agent research", num_results=2)
    assert len(two_item_result["results"]) == 2
    assert two_item_result["results"][0]["metadata"]["source_type"] == "ai_synthesis"
    assert source_url_1 in json.dumps(two_item_result)
    assert source_url_2 not in json.dumps(two_item_result)

    result = await search_web_mod.search_web_text("latest agent research", num_results=3)

    assert len(result["results"]) == 3
    assert result["results"][0]["metadata"]["source_type"] == "ai_synthesis"
    serialized = json.dumps(result)
    assert serialized.count(source_url_1) == 1
    assert serialized.count(source_url_2) == 1
    assert source_url_3 not in serialized

    for item in result["results"]:
        metadata = item["metadata"]
        assert "search_result" not in metadata
        assert "word_count" not in metadata
        assert "is_ai_generated" not in metadata
        assert "result_rank" not in metadata


async def test_search_web_returns_citation_ready_metadata_for_each_source(monkeypatch):
    source_url = "https://www.langchain.com/blog/own-your-intelligence"
    source_title = "Own Your Intelligence: The Key to Lasting AI Advantage"
    source_description = (
        "Learn why companies must own their agent systems, governance, context, "
        "and feedback loops to turn generic AI into lasting business advantage."
    )
    response = _FakeResponse(
        200,
        payload={
            "search_results": [
                {
                    "title": source_title,
                    "snippet": source_description,
                    "url": source_url,
                    "date": "2026-07-25",
                }
            ],
        },
    )
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _FakeClient(response))

    result = await search_web_mod.search_web_text("own your intelligence", num_results=1)

    assert result["results"] == [
        {
            "content": (f"**{source_title}**\n\n{source_description}\nDate: 2026-07-25"),
            "metadata": {
                "source_type": "individual_source",
                "source_date": "2026-07-25",
                "citation": {
                    "type": "web",
                    "url": source_url,
                    "title": source_title,
                    "description": source_description,
                },
            },
        }
    ]


async def test_search_web_keeps_url_only_sources_as_citations(monkeypatch):
    source_url = "https://example.com/url-only"
    response = _FakeResponse(200, payload={"search_results": [{"url": source_url}]})
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _FakeClient(response))

    result = await search_web_mod.search_web_text("url only source", num_results=1)

    assert result["results"] == [
        {
            "content": "",
            "metadata": {
                "source_type": "individual_source",
                "source_date": "",
                "citation": {"type": "web", "url": source_url},
            },
        }
    ]


async def test_search_web_skips_sources_without_a_canonical_url(monkeypatch):
    response = _FakeResponse(
        200,
        payload={"search_results": [{"title": "No URL", "snippet": "This result cannot be cited."}]},
    )
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _FakeClient(response))

    result = await search_web_mod.search_web_text("missing url", num_results=1)

    assert result["results"] == []
    assert result["search_metadata"]["no_results_reason"] == "no_content_found"


async def test_search_web_skips_sources_with_a_malformed_url(monkeypatch):
    response = _FakeResponse(
        200,
        payload={"search_results": [{"url": "javascript:alert(1)", "title": "Unsafe source"}]},
    )
    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _FakeClient(response))

    result = await search_web_mod.search_web_text("malformed url", num_results=1)

    assert result["results"] == []
    assert result["search_metadata"]["no_results_reason"] == "no_content_found"


async def test_search_web_tool_always_returns_citation_metadata():
    parameters = search_web_mod.search_web.get().get_tool_definition()["function"]["parameters"]

    assert "include_metadata" not in parameters["properties"]


async def test_search_web_timeout_aligns_executor_and_http_client():
    assert search_web_mod.PERPLEXITY_REQUEST_TIMEOUT_SECONDS == 80.0
    assert search_web_mod.PERPLEXITY_HTTP_TIMEOUT.read == 75.0
    assert search_web_mod.PERPLEXITY_HTTP_TIMEOUT.connect == 10.0
    assert search_web_mod.PERPLEXITY_REQUEST_TIMEOUT_SECONDS < search_web_mod.SEARCH_WEB_TIMEOUT_SECONDS
    assert search_web_mod.search_web.get().timeout == search_web_mod.SEARCH_WEB_TIMEOUT_SECONDS


async def test_search_web_total_request_timeout_is_retryable_provider_error(monkeypatch):
    class _HangingClient:
        async def post(self, *args, **kwargs):  # noqa: ANN002, ANN003
            await asyncio.Event().wait()

    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _HangingClient())
    monkeypatch.setattr(search_web_mod, "PERPLEXITY_REQUEST_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "PROVIDER_ERROR"
    assert error.is_retryable is True
    assert error.message == "Perplexity request timed out."


async def test_search_web_http_timeout_is_retryable_provider_error(monkeypatch):
    class _TimeoutClient:
        async def post(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(search_web_mod, "resolve_required_integration_api_key", _resolve_key)
    monkeypatch.setattr(search_web_mod, "_get_perplexity_http_client", lambda: _TimeoutClient())

    with pytest.raises(ToolError) as exc_info:
        await search_web_mod.search_web_text("latest agent research")

    error = exc_info.value
    assert error.error_type == "PROVIDER_ERROR"
    assert error.is_retryable is True
    assert "Perplexity request failed" in error.message
