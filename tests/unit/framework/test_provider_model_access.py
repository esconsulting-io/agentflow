from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agentflow_core.llm import tenant_resolution
from agentflow_core.llm.provider_model_access import (
    _PROVIDER_MODEL_ACCESS_FAILURE_TTL_SECONDS,
    ProviderCredentialValidationError,
    _access_caches,
    _candidate_provider_model_ids,
    _fetch_provider_model_ids,
    _model_is_listed,
    _normalize_provider_model_ids,
    _provider_list_probe_result,
    validate_candidate_provider_credentials,
)
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_resolution import resolve_provider_model_access
from tests.fixtures.provider_model_listing import ProviderModelListing


def _credentials(version: str) -> ResolvedLiteLLMCredentials:
    return ResolvedLiteLLMCredentials(
        params={"api_key": "test-provider-key"},
        billing_scope_id="test-scope",
        credential_version_id=version,
        billing_scope_kind="byo",
    )


@pytest.fixture(autouse=True)
def _clear_provider_model_access_state() -> None:
    _access_caches.probes.clear()
    assert not _access_caches.inflight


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
    provider_ids = {"models/gemini-3.5-flash", "models/gemini-3.5-flash-lite"}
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

        async def get(self, url: str, *, headers: dict[str, str], timeout: float):
            captured.update(url=url, headers=headers)
            return FakeResponse()

    with patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", return_value=FakeClient()):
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
@pytest.mark.parametrize(
    ("payload", "error_message"),
    [
        ({"models": [{"name": "rerank-v4.0-fast"}]}, None),
        (
            {"models": [{"name": "rerank-v4.0-fast"}], "next_page_token": "remaining-models"},
            "Cohere model discovery returned an incomplete response",
        ),
        (
            {"models": [{"name": "rerank-v4.0-fast"}], "next_page_token": False},
            "Cohere model discovery returned an incomplete response",
        ),
        (
            {"models": [{"name": " rerank-v4.0-fast"}]},
            "Cohere model discovery returned invalid model names",
        ),
    ],
)
async def test_candidate_cohere_credentials_require_complete_native_inventory(
    payload: dict, error_message: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never enable a priced reranker from malformed or partial provider evidence."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    class InventoryClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(respond), **kwargs)

    client = InventoryClient()
    monkeypatch.setattr("agentflow_core.llm.provider_model_access.get_provider_metadata_client", lambda _url: client)
    validation = validate_candidate_provider_credentials(
        provider="cohere", api_key="test-cohere-key", model_ids=["cohere/rerank-v4.0-fast"]
    )
    async with client:
        if error_message is None:
            await validation
        else:
            with pytest.raises(ProviderCredentialValidationError, match=error_message) as error:
                await validation
            assert error.value.code == "provider_error"

    assert len(requests) == 1
    assert str(requests[0].url) == "https://api.cohere.com/v1/models?endpoint=rerank&page_size=1000"
    assert requests[0].headers["Authorization"] == "Bearer test-cohere-key"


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

        async def get(self, url: str, *, headers: dict[str, str], timeout: float):
            assert headers["Authorization"] == "Bearer invalid-key"
            calls.append(url)
            return FakeResponse(401, {})

    with (
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", return_value=FakeClient()),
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

        async def get(self, url: str, *, headers: dict[str, str], timeout: float):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=type("Creds", (), {"params": {"api_key": "secret-google-key"}})(),
            ),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            return_value=FakeClient(),
        ),
    ):
        result = await _fetch_provider_model_ids(
            resolve_credentials=tenant_resolution.resolve_tenant_litellm_credentials,
            tenant_id="tenant-a",
            provider="google",
        )

    assert result == {"models/gemini-3.5-flash", "gemini-3.5-flash"}
    assert captured["url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert "key=" not in str(captured["url"])
    assert captured["headers"] == {
        "Accept": "application/json",
        "x-goog-api-key": "secret-google-key",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_key", [None, "tenant-cohere-key"])
async def test_cohere_inventory_uses_platform_key_only_without_tenant_key(monkeypatch, tenant_key) -> None:
    monkeypatch.setenv("COHERE_API_KEY", "platform-cohere-key")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"models": [{"name": "rerank-v4.0-fast"}]})

    credentials = ResolvedLiteLLMCredentials(
        params={} if tenant_key is None else {"api_key": tenant_key},
        billing_scope_id="test-scope",
        credential_version_id="v1",
        billing_scope_kind="byo" if tenant_key is not None else "platform",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with (
            patch(
                "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=credentials),
            ),
            patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", return_value=client),
        ):
            ids = await _fetch_provider_model_ids(
                resolve_credentials=tenant_resolution.resolve_tenant_litellm_credentials,
                tenant_id="tenant-a",
                provider="cohere",
            )
    assert ids == {"rerank-v4.0-fast"}
    assert len(requests) == 1
    assert str(requests[0].url) == "https://api.cohere.com/v1/models?endpoint=rerank&page_size=1000"
    assert requests[0].headers["Authorization"] == f"Bearer {tenant_key or 'platform-cohere-key'}"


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

        async def get(self, url: str, *, headers: dict[str, str], timeout: float):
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
    with patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", return_value=FakeClient()):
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
@pytest.mark.parametrize("response_status", [200, 401, 403, 404, 429, 503])
async def test_provider_inventory_distinguishes_rejected_credentials_from_unknown_access(response_status: int) -> None:
    class FakeResponse:
        status_code = response_status

        def json(self) -> dict[str, str]:
            return {"status": "ok"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, *, headers: dict[str, str], timeout: float):
            assert url == "https://api.openai.com/v1/models"
            assert headers["Authorization"] == "Bearer test-provider-key"
            return FakeResponse()

    with patch(
        "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
        return_value=FakeClient(),
    ):
        result = await _fetch_provider_model_ids(
            tenant_id="tenant-malformed",
            provider="openai",
            credentials=_credentials("credential-malformed"),
        )

    assert result == (set() if response_status in {401, 403} else None)


@pytest.mark.asyncio
async def test_resolve_provider_model_access_survives_single_provider_probe_failure() -> None:
    listing = ProviderModelListing(
        {"openai": httpx.ConnectError("provider down"), "google": {"models/gemini-3.5-flash"}}
    )

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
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

    async def slow_google_listing():
        slow_probe_started.set()
        await release_slow_probe.wait()
        return {"models/gemini-3.5-flash"}

    listing = ProviderModelListing(
        {"openai": {"gpt-5.5"}, "google": [slow_google_listing, {"models/gemini-3.5-flash"}]}
    )

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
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
            if not _access_caches.inflight:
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
    listing = ProviderModelListing({"openai": {"gpt-5.5", "gpt-5.5-mini"}})

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-v1")),
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
    ):
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=["openai/gpt-5.5", "openai/gpt-5.5-mini"],
        )

    assert access["openai/gpt-5.5"].accessible is True
    assert access["openai/gpt-5.5-mini"].accessible is True
    assert listing.calls["openai"] == 1


@pytest.mark.asyncio
async def test_provider_model_access_reuses_fresh_success_for_same_credential_version() -> None:
    resolve_credentials = AsyncMock(return_value=_credentials("credential-v1"))
    listing = ProviderModelListing({"openai": {"gpt-5.5"}})

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            resolve_credentials,
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
    ):
        first = await resolve_provider_model_access(tenant_id="tenant-cache", model_ids=["openai/gpt-5.5"])
        second = await resolve_provider_model_access(tenant_id="tenant-cache", model_ids=["openai/gpt-5.5"])

    assert first == second
    assert first["openai/gpt-5.5"].accessible is True
    assert resolve_credentials.await_count == 2
    assert listing.calls["openai"] == 1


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
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-shared")),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": fetch}).client_for,
        ),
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
    versions = {"tenant-a": "credential-a-v1", "tenant-b": "credential-a-v2"}
    listing = ProviderModelListing({"openai": [{"gpt-5.5"}, {"gpt-5.4"}, {"gpt-5.5"}]})

    async def resolve_credentials(
        tenant_id: str,
        _model: str,
        *,
        credential_mode: str,
        provider_snapshot=None,
    ) -> ResolvedLiteLLMCredentials:
        assert provider_snapshot is None
        assert credential_mode == "active"
        return _credentials(versions[tenant_id])

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            side_effect=resolve_credentials,
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
    ):

        async def accessible(tenant: str) -> bool | None:
            result = await resolve_provider_model_access(tenant_id=tenant, model_ids=["openai/gpt-5.5"])
            return result["openai/gpt-5.5"].accessible

        assert await accessible("tenant-a") is True
        assert await accessible("tenant-a") is True
        versions["tenant-a"] = "credential-a-v2"
        assert await accessible("tenant-a") is False
        assert await accessible("tenant-b") is True

    assert listing.calls["openai"] == 3
    assert "test-provider-key" not in repr(_access_caches.probes.keys())


@pytest.mark.asyncio
async def test_provider_model_access_isolates_platform_and_byo_credential_sources() -> None:
    resolve_credentials = AsyncMock(return_value=_credentials("shared-version"))
    listing = ProviderModelListing({"openai": [{"gpt-platform"}, {"gpt-byo"}]})

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            resolve_credentials,
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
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
    assert listing.calls["openai"] == 2


@pytest.mark.asyncio
async def test_provider_model_access_failure_is_briefly_cached_and_never_hides_model() -> None:
    now = 100.0
    listing = ProviderModelListing({"openai": [None, {"gpt-5.5"}]})

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-failure")),
        ),
        patch("agentflow_core.llm.provider_model_access.get_provider_metadata_client", listing.client_for),
        patch("agentflow_core.llm.provider_model_access.time.monotonic", side_effect=lambda: now),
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
    assert listing.calls["openai"] == 2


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
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-cancel")),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": fetch}).client_for,
        ),
    ):
        caller = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-cancel", model_ids=["openai/gpt-5.5"])
        )
        await probe_started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        assert len(_access_caches.inflight) == 1
        release_probe.set()
        for _ in range(10):
            if not _access_caches.inflight:
                break
            await asyncio.sleep(0)

        assert not _access_caches.inflight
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
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials("credential-task-cancel")),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": fetch}).client_for,
        ),
    ):
        caller = asyncio.create_task(
            resolve_provider_model_access(tenant_id="tenant-task-cancel", model_ids=["openai/gpt-5.5"])
        )
        await probe_started.wait()
        probe_task = next(iter(_access_caches.inflight.values()))
        probe_task.cancel()

        canceled_result = await caller
        await asyncio.sleep(0)
        assert not _access_caches.inflight

        recovered = await resolve_provider_model_access(
            tenant_id="tenant-task-cancel",
            model_ids=["openai/gpt-5.5"],
        )

    assert canceled_result["openai/gpt-5.5"].accessible is None
    assert recovered["openai/gpt-5.5"].accessible is True
    assert fetch_count == 2


@pytest.mark.asyncio
async def test_inventory_reuses_transport_without_reusing_tenant_auth(monkeypatch):
    from agentflow_core.llm import provider_metadata_http
    from agentflow_core.llm.provider_model_access import _request_provider_model_ids

    await provider_metadata_http.close_provider_metadata_client()
    requests, clients = [], []
    real_client = httpx.AsyncClient

    def handle(request):
        requests.append(request)
        return httpx.Response(
            200, json={"data": [{"id": "gpt-5.5"}]}, headers={"set-cookie": "provider_session=tenant-a; Path=/"}
        )

    def create(**kwargs):
        client = real_client(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(provider_metadata_http, "create_http_client", create)
    try:
        for tenant, key in (("tenant-a", "key-a"), ("tenant-b", "key-b"), ("tenant-a", "key-a")):
            credentials = _credentials(tenant)
            credentials.params["api_key"] = key
            assert await _request_provider_model_ids(tenant_id=tenant, provider="openai", credentials=credentials) == {
                "gpt-5.5"
            }
        assert len(clients) == 1
        assert all("cookie" not in request.headers for request in requests)
        assert [request.headers["authorization"] for request in requests] == [
            "Bearer key-a",
            "Bearer key-b",
            "Bearer key-a",
        ]
        await provider_metadata_http.close_provider_metadata_client()
        assert clients[0].is_closed
        assert provider_metadata_http.get_provider_metadata_client("https://api.openai.com/v1/models") is not clients[0]
    finally:
        await provider_metadata_http.close_provider_metadata_client()


async def test_hung_provider_does_not_exhaust_another_providers_inventory_transport(monkeypatch):
    from agentflow_core.llm import provider_metadata_http, provider_model_access

    release = asyncio.Event()
    hung_connections = 0
    transport_full = asyncio.Event()

    async def hang(_reader, writer):
        nonlocal hung_connections
        hung_connections += 1
        if hung_connections >= 20:  # provider_metadata_http's max_connections
            transport_full.set()
        await release.wait()
        writer.close()

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        body = b'{"data": [{"id": "claude-x"}]}'
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\nconnection: close\r\n\r\n%b"
            % (len(body), body)
        )
        await writer.drain()
        writer.close()

    await provider_metadata_http.close_provider_metadata_client()
    hung_server = await asyncio.start_server(hang, "127.0.0.1", 0)
    healthy_server = await asyncio.start_server(answer, "127.0.0.1", 0)
    urls = {
        "openai": f"http://127.0.0.1:{hung_server.sockets[0].getsockname()[1]}/v1/models",
        "anthropic": f"http://127.0.0.1:{healthy_server.sockets[0].getsockname()[1]}/v1/models",
    }
    monkeypatch.setattr(provider_model_access, "PROVIDER_LIST_URLS", urls)
    # More hung probes than one transport has connections.
    hung = [
        asyncio.create_task(
            provider_model_access._request_provider_model_ids(
                tenant_id=f"tenant-{index}", provider="openai", credentials=_credentials(f"v{index}"), timeout_s=30
            )
        )
        for index in range(25)
    ]
    try:
        # Every connection the hung provider's transport allows is now held open.
        await transport_full.wait()
        assert not any(task.done() for task in hung)
        assert await provider_model_access._request_provider_model_ids(
            tenant_id="tenant-healthy", provider="anthropic", credentials=_credentials("healthy"), timeout_s=1
        ) == {"claude-x"}
    finally:
        for task in hung:
            task.cancel()
        await asyncio.gather(*hung, return_exceptions=True)
        await provider_metadata_http.close_provider_metadata_client()
        release.set()
        hung_server.close()
        healthy_server.close()
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_openrouter_embedding_decision_and_chat_inventories_are_cached_separately(monkeypatch):
    """The settings picker must not exclude native models because they are absent from /models' chat default."""
    from agentflow_core.llm import provider_model_access as access

    calls = []

    def respond(request):
        calls.append(request.url)
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {}})
        if request.url.path == "/api/v1/embeddings/models":
            return httpx.Response(200, json={"data": [{"id": "openai/text-embedding-3-small"}]})
        native = request.url.params.get("endpoints") == "/api/alpha/decisions"
        return httpx.Response(200, json={"data": [{"id": "typesafe/jev-1.14" if native else "openai/gpt-5.4-mini"}]})

    monkeypatch.setattr(
        tenant_resolution,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=_credentials("inventory-version")),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(access, "get_provider_metadata_client", lambda _: client)
        models = [
            "openrouter/typesafe/jev-1.14",
            "openrouter/openai/gpt-5.4-mini",
            "openrouter/openai/text-embedding-3-small",
        ]
        result = await tenant_resolution.resolve_provider_model_access(tenant_id="tenant", model_ids=models)
        assert {model: value.accessible for model, value in result.items()} == dict.fromkeys(models, True)
        assert len(calls) == 6  # One key check + one inventory per category; no call per model.
        assert (
            await tenant_resolution.resolve_provider_model_access(
                tenant_id="tenant", model_ids=models, cached_only=True
            )
        ) == result
        assert len(calls) == 6
        await validate_candidate_provider_credentials(provider="openrouter", api_key="candidate", model_ids=models)
