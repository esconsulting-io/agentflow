from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from framework.batch import provider_batches
from framework.batch.models import CompletionRequest

pytestmark = [pytest.mark.component, pytest.mark.asyncio]


def _request(**overrides: Any) -> CompletionRequest:
    payload: dict[str, Any] = {
        "execution_mode": "provider_batch",
        "model": "openai/gpt-4.1-mini",
        "operation": "sentiment",
        "items": [
            {"id": "email-1", "content": "I love the product."},
            {"id": "email-2", "content": "The setup was confusing."},
        ],
    }
    payload.update(overrides)
    return CompletionRequest.model_validate(payload)


async def test_submit_provider_batch_sends_with_the_captured_credential_only(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads: list[dict[str, Any]] = []
    batches: list[dict[str, Any]] = []

    async def _acreate_file(**kwargs: Any) -> SimpleNamespace:
        uploads.append(kwargs)
        return SimpleNamespace(id="file-provider-1")

    async def _acreate_batch(**kwargs: Any) -> SimpleNamespace:
        batches.append(kwargs)
        return SimpleNamespace(id="batch-provider-1", status="validating")

    async def _no_resolution(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("submission must not re-resolve the model or credential its attempt captured")

    monkeypatch.setattr(provider_batches.litellm, "acreate_file", _acreate_file)
    monkeypatch.setattr(provider_batches.litellm, "acreate_batch", _acreate_batch)
    monkeypatch.setattr(provider_batches, "resolve_tenant_litellm_credentials", _no_resolution)
    monkeypatch.setattr(provider_batches, "resolve_tenant_model", _no_resolution)

    submission = await provider_batches.submit_provider_batch(
        job_id="job-123",
        request=_request(max_tokens=256),
        credential_params={"api_key": "captured-provider-key"},
    )

    assert [upload["api_key"] for upload in uploads] == ["captured-provider-key"]
    assert [batch["api_key"] for batch in batches] == ["captured-provider-key"]
    assert submission.provider_metadata["provider_batch_id"] == "batch-provider-1"
    assert submission.provider_metadata["item_count"] == 2


async def test_native_submission_without_a_captured_key_fails_before_any_provider_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_client(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("no provider request may be built without the captured credential")

    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", _no_client)

    with pytest.raises(provider_batches.ProviderBatchError, match="Captured provider batch credentials"):
        await provider_batches.submit_provider_batch(
            job_id="job-123",
            request=_request(model="anthropic/claude-sonnet-4-20250514", max_tokens=256),
            credential_params={},
        )
