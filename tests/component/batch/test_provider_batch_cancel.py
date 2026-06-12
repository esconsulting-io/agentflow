from __future__ import annotations

from typing import Any

import pytest

from framework.batch import provider_batches
from framework.batch.provider_batches import ProviderBatchError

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

    async def _require_api_key(*, provider: str, model: str, tenant_id: str | None) -> str:
        assert provider == "google"
        assert model == "google/gemini-2.5-flash"
        assert tenant_id == "tenant-a"
        return "gemini-key"

    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(provider_batches, "_require_api_key", _require_api_key)

    await provider_batches.cancel_provider_batch(
        provider_metadata={
            "provider": "google",
            "model": "google/gemini-2.5-flash",
            "provider_batch_id": "operations/batch-123",
        },
        tenant_id="tenant-a",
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
