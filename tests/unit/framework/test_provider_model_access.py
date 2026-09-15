from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from framework.llm.provider_model_access import (
    _PROVIDER_MODEL_ACCESS_FAILURE_TTL_SECONDS,
    ProviderCredentialValidationError,
    _candidate_provider_model_ids,
    _fetch_provider_model_ids,
    _model_is_listed,
    _normalize_provider_model_ids,
    _provider_list_probe_result,
    _provider_model_access_cache,
    _provider_model_access_inflight,
    resolve_provider_model_access,
    validate_candidate_provider_credentials,
)
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials


def _credentials(version: str) -> ResolvedLiteLLMCredentials:
    return ResolvedLiteLLMCredentials(
        params={"api_key": "test-provider-key"},
        billing_scope_id="test-scope",
        credential_version_id=version,
        billing_scope_kind="byo",
    )


@pytest.fixture(autouse=True)
def _clear_provider_model_access_state() -> None:
    _provider_model_access_cache.clear()
    assert not _provider_model_access_inflight


def test_openai_model_matches_provider_list() -> None:
    provider_ids = {"gpt-5.5", "gpt-5.5-pro", "gpt-5.4-mini"}
    assert _model_is_listed("openai/gpt-5.5-pro", provider_ids) is True
    assert _model_is_listed("openai/gpt-5.5", provider_ids) is True
    assert _model_is_listed("openai/gpt-5.4-ultra", provider_ids) is False


def test_provider_model_match_does_not_cross_namespaces() -> None:
    assert _model_is_listed("openai/gpt-5.5", {"vendor/gpt-5.5"}) is False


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
async def test_candidate_anthropic_credentials_use_provider_auth_and_verify_requested_model() -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": [{"id": "claude-sonnet-4-6"}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, *, headers: dict[str, str]):
            captured.update(url=url, headers=headers)
            return FakeResponse()

    with patch("framework.llm.provider_model_access.httpx.AsyncClient", return_value=FakeClient()):
        await validate_candidate_provider_credentials(
            provider="anthropic",
            api_key="anthropic-key",
            model_ids=["anthropic/claude-sonnet-4-6"],
        )

    assert captured == {
        "url": "https://api.anthropic.com/v1/models",
        "headers": {
            "Accept": "application/json",
            "x-api-key": "anthropic-key",
            "anthropic-version": "2023-06-01",
        },
    }


@pytest.mark.asyncio
async def test_candidate_openrouter_credentials_require_authenticated_key_endpoint() -> None:
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, *, headers: dict[str, str]):
            assert headers["Authorization"] == "Bearer invalid-key"
            calls.append(url)
            return FakeResponse(401, {})

    with (
        patch("framework.llm.provider_model_access.httpx.AsyncClient", return_value=FakeClient()),
        pytest.raises(ProviderCredentialValidationError, match="HTTP 401"),
    ):
        await validate_candidate_provider_credentials(
            provider="openrouter",
            api_key="invalid-key",
            model_ids=["openrouter/poolside/laguna-s-2.1"],
        )

    assert calls == ["https://openrouter.ai/api/v1/key"]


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
async def test_fetch_openrouter_provider_model_ids_uses_only_canonical_extra_headers() -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, list[dict[str, str]]]:
            return {"data": [{"id": "poolside/laguna-s-2.1"}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, *, headers: dict[str, str]):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    credentials = ResolvedLiteLLMCredentials(
        params={
            "api_key": "openrouter-key",
            "extra_headers": {
                "HTTP-Referer": "https://agentflow.example",
                "X-OpenRouter-Title": "AgentFlow",
            },
            "HTTP-Referer": "https://ignored.example",
            "X-Title": "Ignored",
        },
        billing_scope_id="openrouter-scope",
        credential_version_id="openrouter-version",
        billing_scope_kind="platform",
    )
    with patch("framework.llm.provider_model_access.httpx.AsyncClient", return_value=FakeClient()):
        result = await _fetch_provider_model_ids(
            tenant_id="tenant-openrouter",
            provider="openrouter",
            credentials=credentials,
        )

    assert result == {"poolside/laguna-s-2.1"}
    assert captured["url"] == "https://openrouter.ai/api/v1/models"
    assert captured["headers"] == {
        "Accept": "application/json",
        "Authorization": "Bearer openrouter-key",
        "HTTP-Referer": "https://agentflow.example",
        "X-OpenRouter-Title": "AgentFlow",
    }


@pytest.mark.asyncio
async def test_fetch_provider_model_ids_rejects_non_authoritative_success_payload() -> None:
    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"status": "ok"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url: str, *, headers: dict[str, str]):
            assert headers["Authorization"] == "Bearer test-provider-key"
            return FakeResponse()

    with patch(
        "framework.llm.provider_model_access.httpx.AsyncClient",
        return_value=FakeClient(),
    ):
        result = await _fetch_provider_model_ids(
            tenant_id="tenant-malformed",
            provider="openai",
            credentials=_credentials("credential-malformed"),
        )

    assert result is None


@pytest.mark.asyncio
async def test_resolve_provider_model_access_survives_single_provider_probe_failure() -> None:
    async def fake_fetch(*, tenant_id: str, provider: str, **_kwargs):
        _ = tenant_id
        if provider == "openai":
            raise httpx.ConnectError("provider down")
        if provider == "google":
            return {"models/gemini-3.5-flash", "gemini-3.5-flash"}
        return None

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            side_effect=fake_fetch,
        ),
    ):
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=["openai/gpt-5.5", "gemini/gemini-3.5-flash"],
        )

    assert access["openai/gpt-5.5"].accessible is None
    assert access["gemini/gemini-3.5-flash"].accessible is True


@pytest.mark.asyncio
async def test_resolve_provider_model_access_preserves_fast_provider_when_another_times_out() -> None:
    slow_probe_started = asyncio.Event()
    release_slow_probe = asyncio.Event()

    async def fake_fetch(*, provider: str, **_kwargs):
        if provider == "openai":
            return {"gpt-5.5"}
        if provider == "google":
            slow_probe_started.set()
            await release_slow_probe.wait()
            return {"models/gemini-3.5-flash"}
        return None

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            side_effect=fake_fetch,
        ),
    ):
        access = await resolve_provider_model_access(
            tenant_id="tenant-partial-timeout",
            model_ids=["openai/gpt-5.5", "gemini/gemini-3.5-flash"],
            deadline_s=0.05,
        )

        assert slow_probe_started.is_set()
        assert access["openai/gpt-5.5"].accessible is True
        assert access["gemini/gemini-3.5-flash"].accessible is None

        release_slow_probe.set()
        for _ in range(10):
            if not _provider_model_access_inflight:
                break
            await asyncio.sleep(0)

        warmed_access = await resolve_provider_model_access(
            tenant_id="tenant-partial-timeout",
            model_ids=["openai/gpt-5.5", "gemini/gemini-3.5-flash"],
            deadline_s=0.05,
        )
        assert warmed_access["openai/gpt-5.5"].accessible is True
        assert warmed_access["gemini/gemini-3.5-flash"].accessible is True


@pytest.mark.asyncio
async def test_resolve_provider_model_access_fetches_once_per_provider() -> None:
    fetch = AsyncMock(return_value={"gpt-5.5", "gpt-5.5-mini"})

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            fetch,
        ),
    ):
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=["openai/gpt-5.5", "openai/gpt-5.5-mini"],
        )

    assert access["openai/gpt-5.5"].accessible is True
    assert access["openai/gpt-5.5-mini"].accessible is True
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_model_access_reuses_fresh_success_for_same_credential_version() -> None:
    resolve_credentials = AsyncMock(return_value=_credentials("credential-v1"))
    fetch = AsyncMock(return_value={"gpt-5.5"})

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            resolve_credentials,
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", fetch),
    ):
        first = await resolve_provider_model_access(tenant_id="tenant-cache", model_ids=["openai/gpt-5.5"])
        second = await resolve_provider_model_access(tenant_id="tenant-cache", model_ids=["openai/gpt-5.5"])

    assert first == second
    assert first["openai/gpt-5.5"].accessible is True
    assert resolve_credentials.await_count == 2
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_model_access_single_flights_concurrent_probes() -> None:
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    fetch_count = 0

    async def fetch(**_kwargs):
        nonlocal fetch_count
        fetch_count += 1
        probe_started.set()
        await release_probe.wait()
        return {"gpt-5.5"}

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-shared")),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", side_effect=fetch),
    ):
        first = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-concurrent", model_ids=["openai/gpt-5.5"])
        )
        second = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-concurrent", model_ids=["openai/gpt-5.5"])
        )
        await probe_started.wait()
        release_probe.set()
        first_result, second_result = await asyncio.gather(first, second)

    assert fetch_count == 1
    assert first_result == second_result
    assert first_result["openai/gpt-5.5"].accessible is True


@pytest.mark.asyncio
async def test_provider_model_access_isolates_tenants_and_credential_rotations() -> None:
    versions = {"tenant-a": "credential-a-v1", "tenant-b": "credential-b-v1"}
    fetch = AsyncMock(return_value={"gpt-5.5"})

    async def resolve_credentials(
        tenant_id: str,
        _model: str,
        *,
        credential_mode: str,
    ) -> ResolvedLiteLLMCredentials:
        assert credential_mode == "active"
        return _credentials(versions[tenant_id])

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            side_effect=resolve_credentials,
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", fetch),
    ):
        await resolve_provider_model_access(tenant_id="tenant-a", model_ids=["openai/gpt-5.5"])
        await resolve_provider_model_access(tenant_id="tenant-a", model_ids=["openai/gpt-5.5"])
        versions["tenant-a"] = "credential-a-v2"
        await resolve_provider_model_access(tenant_id="tenant-a", model_ids=["openai/gpt-5.5"])
        await resolve_provider_model_access(tenant_id="tenant-b", model_ids=["openai/gpt-5.5"])

    assert fetch.await_count == 3
    assert set(_provider_model_access_cache) == {
        ("tenant-a", "openai", "credential-a-v1", "active"),
        ("tenant-a", "openai", "credential-a-v2", "active"),
        ("tenant-b", "openai", "credential-b-v1", "active"),
    }
    assert "test-provider-key" not in repr(_provider_model_access_cache.keys())


@pytest.mark.asyncio
async def test_provider_model_access_isolates_platform_and_byo_credential_sources() -> None:
    resolve_credentials = AsyncMock(return_value=_credentials("shared-version"))
    fetch = AsyncMock(side_effect=[{"gpt-platform"}, {"gpt-byo"}])

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            resolve_credentials,
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", fetch),
    ):
        platform = await resolve_provider_model_access(
            tenant_id="tenant-mode",
            model_ids=["openai/gpt-platform", "openai/gpt-byo"],
            credential_mode="platform",
        )
        byo = await resolve_provider_model_access(
            tenant_id="tenant-mode",
            model_ids=["openai/gpt-platform", "openai/gpt-byo"],
            credential_mode="byo",
        )

    assert platform["openai/gpt-platform"].accessible is True
    assert platform["openai/gpt-byo"].accessible is False
    assert byo["openai/gpt-platform"].accessible is False
    assert byo["openai/gpt-byo"].accessible is True
    assert [call.kwargs["credential_mode"] for call in resolve_credentials.await_args_list] == [
        "platform",
        "byo",
    ]
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_provider_model_access_failure_is_briefly_cached_and_never_hides_model() -> None:
    now = 100.0
    fetch = AsyncMock(side_effect=[None, {"gpt-5.5"}])

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-failure")),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", fetch),
        patch("framework.llm.provider_model_access.time.monotonic", side_effect=lambda: now),
    ):
        first = await resolve_provider_model_access(tenant_id="tenant-failure", model_ids=["openai/gpt-5.5"])
        second = await resolve_provider_model_access(tenant_id="tenant-failure", model_ids=["openai/gpt-5.5"])
        now += _PROVIDER_MODEL_ACCESS_FAILURE_TTL_SECONDS + 0.001
        recovered = await resolve_provider_model_access(
            tenant_id="tenant-failure",
            model_ids=["openai/gpt-5.5"],
        )

    assert first["openai/gpt-5.5"].accessible is None
    assert second["openai/gpt-5.5"].accessible is None
    assert recovered["openai/gpt-5.5"].accessible is True
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_provider_model_access_caller_cancellation_does_not_leak_or_poison_shared_probe() -> None:
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    fetch_count = 0

    async def fetch(**_kwargs):
        nonlocal fetch_count
        fetch_count += 1
        probe_started.set()
        await release_probe.wait()
        return {"gpt-5.5"}

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-cancel")),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", side_effect=fetch),
    ):
        caller = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-cancel", model_ids=["openai/gpt-5.5"])
        )
        await probe_started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        assert len(_provider_model_access_inflight) == 1
        release_probe.set()
        for _ in range(10):
            if not _provider_model_access_inflight:
                break
            await asyncio.sleep(0)

        assert not _provider_model_access_inflight
        recovered = await resolve_provider_model_access(
            tenant_id="tenant-cancel",
            model_ids=["openai/gpt-5.5"],
        )

    assert recovered["openai/gpt-5.5"].accessible is True
    assert fetch_count == 1


@pytest.mark.asyncio
async def test_provider_model_access_probe_cancellation_cleans_inflight_and_allows_retry() -> None:
    probe_started = asyncio.Event()
    never_release = asyncio.Event()
    fetch_count = 0

    async def fetch(**_kwargs):
        nonlocal fetch_count
        fetch_count += 1
        if fetch_count == 1:
            probe_started.set()
            await never_release.wait()
        return {"gpt-5.5"}

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-task-cancel")),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", side_effect=fetch),
    ):
        caller = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-task-cancel", model_ids=["openai/gpt-5.5"])
        )
        await probe_started.wait()
        probe_task = next(iter(_provider_model_access_inflight.values()))
        probe_task.cancel()

        canceled_result = await caller
        await asyncio.sleep(0)
        assert not _provider_model_access_inflight

        recovered = await resolve_provider_model_access(
            tenant_id="tenant-task-cancel",
            model_ids=["openai/gpt-5.5"],
        )

    assert canceled_result["openai/gpt-5.5"].accessible is None
    assert recovered["openai/gpt-5.5"].accessible is True
    assert fetch_count == 2
