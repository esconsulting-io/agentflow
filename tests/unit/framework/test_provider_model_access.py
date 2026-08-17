from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from framework.llm.provider_model_access import (
    _candidate_provider_model_ids,
    _fetch_provider_model_ids,
    _model_is_listed,
    _normalize_provider_model_ids,
    _provider_list_probe_result,
    resolve_provider_model_access,
)


def test_openai_model_matches_provider_list() -> None:
    provider_ids = {"gpt-5.5", "gpt-5.5-pro", "gpt-5.4-mini"}
    assert _model_is_listed("openai/gpt-5.5-pro", provider_ids) is True
    assert _model_is_listed("openai/gpt-5.5", provider_ids) is True
    assert _model_is_listed("openai/gpt-5.4-ultra", provider_ids) is False


def test_openrouter_model_matches_provider_list() -> None:
    provider_ids = {"openai/gpt-5.4-mini", "google/gemini-3.5-flash"}
    assert _model_is_listed("openrouter/openai/gpt-5.4-mini", provider_ids) is True
    assert _model_is_listed("openrouter/google/gemini-3.5-flash", provider_ids) is True


def test_google_model_matches_provider_list() -> None:
    provider_ids = {"models/gemini-3.5-flash", "models/gemini-2.5-flash"}
    assert _model_is_listed("gemini/gemini-3.5-flash", provider_ids) is True


def test_normalize_openai_provider_payload() -> None:
    payload = {"data": [{"id": "gpt-5.5-pro"}, {"id": "gpt-5.4"}]}
    assert _normalize_provider_model_ids("openai", payload) == {"gpt-5.5-pro", "gpt-5.4"}


def test_candidate_provider_model_ids_include_bare_name() -> None:
    candidates = _candidate_provider_model_ids("openai/gpt-5.5-pro")
    assert "gpt-5.5-pro" in candidates
    assert "openai/gpt-5.5-pro" in candidates


def test_provider_list_probe_result_maps_exceptions_to_none() -> None:
    assert _provider_list_probe_result({"gpt-5.5"}) == {"gpt-5.5"}
    assert _provider_list_probe_result(None) is None
    assert _provider_list_probe_result(RuntimeError("probe failed")) is None


@pytest.mark.asyncio
async def test_fetch_google_provider_model_ids_uses_header_auth() -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, list[dict[str, str]]]:
            return {"models": [{"name": "models/gemini-3.5-flash"}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, *, headers: dict[str, str]):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=type("Creds", (), {"params": {"api_key": "secret-google-key"}})(),
            ),
        ),
        patch(
            "framework.llm.provider_model_access.httpx.AsyncClient",
            return_value=FakeClient(),
        ),
    ):
        result = await _fetch_provider_model_ids(tenant_id="tenant-a", provider="google")

    assert result == {"models/gemini-3.5-flash", "gemini-3.5-flash"}
    assert captured["url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert "key=" not in str(captured["url"])
    assert captured["headers"] == {
        "Accept": "application/json",
        "x-goog-api-key": "secret-google-key",
    }


@pytest.mark.asyncio
async def test_resolve_provider_model_access_survives_single_provider_probe_failure() -> None:
    async def fake_fetch(*, tenant_id: str, provider: str):
        _ = tenant_id
        if provider == "openai":
            raise httpx.ConnectError("provider down")
        if provider == "google":
            return {"models/gemini-3.5-flash", "gemini-3.5-flash"}
        return None

    with patch(
        "framework.llm.provider_model_access._fetch_provider_model_ids",
        side_effect=fake_fetch,
    ):
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=["openai/gpt-5.5", "gemini/gemini-3.5-flash"],
        )

    assert access["openai/gpt-5.5"].accessible is None
    assert access["gemini/gemini-3.5-flash"].accessible is True
