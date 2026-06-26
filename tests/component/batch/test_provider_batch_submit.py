from __future__ import annotations

import json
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


async def test_submit_provider_batch_builds_litellm_jsonl_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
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

    submission = await provider_batches.submit_provider_batch(
        job_id="job-123",
        request=_request(),
        tenant_id=None,
    )

    assert submission.provider_metadata == {
        "provider": "openai",
        "model": "openai/gpt-4.1-mini",
        "provider_batch_id": "batch-provider-1",
        "input_file_id": "file-provider-1",
        "provider_status": "validating",
        "item_count": 2,
    }
    upload = uploads[0]
    filename, content, mime_type = upload["file"]
    assert filename == "batch_requests.jsonl"
    assert mime_type == "application/jsonl"
    rows = [json.loads(line) for line in content.decode("utf-8").splitlines()]
    assert [row["custom_id"] for row in rows] == ["item_0", "item_1"]
    assert rows[0]["method"] == "POST"
    assert rows[0]["url"] == "/v1/chat/completions"
    assert rows[0]["body"]["model"] == "gpt-4.1-mini"
    assert "response_format" in rows[0]["body"]
    assert uploads[0]["api_key"] == "test-provider-key"
    assert batches == [
        {
            "api_key": "test-provider-key",
            "completion_window": "24h",
            "endpoint": "/v1/chat/completions",
            "input_file_id": "file-provider-1",
            "custom_llm_provider": "openai",
            "metadata": {"agentflow_job_id": "job-123"},
            "model": "openai/gpt-4.1-mini",
        }
    ]
