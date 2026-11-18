from __future__ import annotations

from typing import Any

import pytest

from framework.batch import provider_batches
from framework.batch.provider_batches import ProviderBatchCredentialUnavailableError, ProviderBatchError
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = [pytest.mark.component, pytest.mark.asyncio]


async def test_cancel_provider_batch_uses_gemini_cancel_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> _Response:
            calls.append({"url": url, **kwargs})
            return _Response()

    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", _Client)

    await provider_batches.cancel_provider_batch(
        provider_metadata={
            "provider": "google",
            "model": "google/gemini-3.5-flash-lite",
            "provider_batch_id": "operations/batch-123",
        },
        credential_params={"api_key": "gemini-key"},
    )

    assert calls == [
        {
            "url": "https://generativelanguage.googleapis.com/v1beta/operations/batch-123:cancel",
            "headers": {"x-goog-api-key": "gemini-key"},
        }
    ]


async def test_validate_provider_batch_model_rejects_unsupported_provider() -> None:
    with pytest.raises(ProviderBatchError, match="not supported"):
        provider_batches.validate_provider_batch_model("cohere/command-r")


def _submitted(credential_version_id: str) -> dict[str, Any]:
    return {
        "provider": "google",
        "model": "google/gemini-3.5-flash-lite",
        "provider_batch_id": "operations/batch-123",
        "submission": {
            "agentflow_execution_charge_plan": {"credential_version_id": credential_version_id},
        },
    }


def _active_credential(monkeypatch: pytest.MonkeyPatch, *, version: str, params: dict[str, Any]) -> None:
    async def _resolve(tenant_id: str, model: str) -> ResolvedLiteLLMCredentials:
        assert (tenant_id, model) == ("tenant-a", "google/gemini-3.5-flash-lite")
        return ResolvedLiteLLMCredentials(params=params, credential_version_id=version)

    monkeypatch.setattr(provider_batches, "resolve_tenant_litellm_credentials", _resolve)


async def test_batch_operations_use_the_credential_version_the_batch_was_admitted_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _active_credential(monkeypatch, version="credential-v1", params={"api_key": "admitted-key"})

    params = await provider_batches.captured_provider_batch_credentials(
        tenant_id="tenant-a", provider_metadata=_submitted("credential-v1")
    )

    assert params == {"api_key": "admitted-key"}


@pytest.mark.parametrize(
    ("version", "params"),
    [
        pytest.param("credential-v2", {"api_key": "rotated-key"}, id="rotated"),
        pytest.param("credential-v1", {}, id="key-revoked"),
    ],
)
async def test_batch_operations_fail_loudly_when_the_admitted_credential_is_gone(
    monkeypatch: pytest.MonkeyPatch, version: str, params: dict[str, Any]
) -> None:
    _active_credential(monkeypatch, version=version, params=params)

    with pytest.raises(ProviderBatchCredentialUnavailableError):
        await provider_batches.captured_provider_batch_credentials(
            tenant_id="tenant-a", provider_metadata=_submitted("credential-v1")
        )


async def test_batch_operations_without_a_captured_credential_version_never_resolve_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_resolution(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a batch without its admitted credential must not borrow the current one")

    monkeypatch.setattr(provider_batches, "resolve_tenant_litellm_credentials", _no_resolution)
    metadata = _submitted("credential-v1")
    metadata.pop("submission")

    with pytest.raises(ProviderBatchError, match="no captured credential version"):
        await provider_batches.captured_provider_batch_credentials(tenant_id="tenant-a", provider_metadata=metadata)
