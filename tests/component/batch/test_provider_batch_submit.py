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


async def test_submit_provider_batch_is_rejected_before_upload_or_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads: list[dict[str, Any]] = []
    batches: list[dict[str, Any]] = []

    async def _acreate_file(**kwargs: Any) -> SimpleNamespace:
        uploads.append(kwargs)
        return SimpleNamespace(id="file-provider-1")

    async def _acreate_batch(**kwargs: Any) -> SimpleNamespace:
        batches.append(kwargs)
        return SimpleNamespace(id="batch-provider-1", status="validating")

    async def _litellm_auth_kwargs(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"api_key": "test-provider-key"}

    monkeypatch.setattr(provider_batches.litellm, "acreate_file", _acreate_file)
    monkeypatch.setattr(provider_batches.litellm, "acreate_batch", _acreate_batch)
    monkeypatch.setattr(provider_batches, "_litellm_auth_kwargs", _litellm_auth_kwargs)

    with pytest.raises(provider_batches.ProviderBatchError, match="do not yet support funder admission"):
        await provider_batches.submit_provider_batch(
            job_id="job-123",
            request=_request(),
            tenant_id=None,
        )

    assert uploads == []
    assert batches == []
