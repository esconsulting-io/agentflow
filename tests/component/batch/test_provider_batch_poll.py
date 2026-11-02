from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from framework.batch import provider_batches
from framework.batch.models import CompletionRequest
from framework.batch.provider_batches import ProviderBatchCompleted

pytestmark = [pytest.mark.component, pytest.mark.asyncio]


def _request(**overrides: Any) -> CompletionRequest:
    payload: dict[str, Any] = {
        "execution_mode": "provider_batch",
        "model": "openai/gpt-4.1-mini",
        "operation": "sentiment",
        "items": [{"id": "email-1", "content": "I love the product."}],
    }
    payload.update(overrides)
    return CompletionRequest.model_validate(payload)


async def test_poll_provider_batch_maps_litellm_completed_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _aretrieve_batch(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["batch_id"] == "batch-provider-1"
        assert kwargs["custom_llm_provider"] == "openai"
        assert kwargs["api_key"] == "captured-key"
        return SimpleNamespace(
            status="completed",
            output_file_id="file-output",
            error_file_id=None,
            request_counts={"completed": 1, "failed": 0, "total": 1},
            usage={"total_tokens": 17},
        )

    async def _afile_content(**kwargs: Any) -> str:
        assert kwargs["file_id"] == "file-output"
        assert kwargs["api_key"] == "captured-key"
        return (
            json.dumps(
                {
                    "custom_id": "item_0",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": '{"sentiment":"positive","score":0.91}'}}]},
                    },
                }
            )
            + "\n"
        )

    monkeypatch.setattr(provider_batches.litellm, "aretrieve_batch", _aretrieve_batch)
    monkeypatch.setattr(provider_batches.litellm, "afile_content", _afile_content)

    result = await provider_batches.poll_provider_batch(
        request=_request(response_format={"type": "json_object"}),
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-provider-1",
        },
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, ProviderBatchCompleted)
    assert result.status == "completed"
    assert result.provider_metadata["provider_status"] == "completed"
    assert result.provider_metadata["usage"] == {"total_tokens": 17}
    assert result.item_results == [
        {
            "index": 0,
            "success": True,
            "result": {"sentiment": "positive", "score": 0.91},
            "error": None,
        }
    ]
