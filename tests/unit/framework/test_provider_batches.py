from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from framework.batch import job_store, processor, provider_batches
from framework.batch.job_store import BatchJobOwnership, PendingJobItem
from framework.batch.models import CompletionRequest
from framework.batch.provider_batches import (
    ProviderBatchCancelled,
    ProviderBatchCompleted,
    ProviderBatchError,
    ProviderBatchFailed,
    ProviderBatchPending,
    ProviderBatchPollResult,
    ProviderBatchSubmission,
)
from framework.identity.principal import PrincipalRef
from tests.fixtures.batch_jobs import make_batch_job_ownership, make_provider_poll_ownership

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_BATCH_OWNER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.example.auth0.com/",
    subject="auth0|ada",
    kind="human",
).user_id


def _request(**overrides: Any) -> CompletionRequest:
    payload: dict[str, Any] = {
        "execution_mode": "provider_batch",
        "model": "openai/gpt-4.1-mini",
        "items": [{"id": "email-1", "content": "I love the product."}],
    }
    payload.update(overrides)
    return CompletionRequest.model_validate(payload)


class _BatchPollResponse:
    def __init__(self, payload: dict[str, Any], *, text: str = "") -> None:
        self._payload = payload
        self.text = text

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _BatchPollClient:
    def __init__(self, responses: list[_BatchPollResponse]) -> None:
        self._responses = responses

    async def __aenter__(self) -> _BatchPollClient:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def get(self, _url: str, **_kwargs: Any) -> _BatchPollResponse:
        if not self._responses:
            raise AssertionError("unexpected provider GET")
        return self._responses.pop(0)


async def test_validate_provider_batch_request_resolves_tenant_model_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def _resolve_tenant_model(tenant_id: str, model: str, *, allow_fallback: bool):
        calls.append(
            {
                "tenant_id": tenant_id,
                "model": model,
                "allow_fallback": allow_fallback,
            }
        )
        return SimpleNamespace(model="openai/gpt-4.1")

    async def _require_api_key(*, provider: str, model: str, tenant_id: str | None) -> str:
        assert provider == "openai"
        assert model == "openai/gpt-4.1"
        assert tenant_id == "tenant-a"
        return "sk-test"

    monkeypatch.setattr(provider_batches, "resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr(provider_batches, "_require_api_key", _require_api_key)

    await provider_batches.validate_provider_batch_request(
        _request(model="tenant-default-model", operation="sentiment"),
        tenant_id="tenant-a",
    )

    assert calls == [
        {
            "tenant_id": "tenant-a",
            "model": "tenant-default-model",
            "allow_fallback": False,
        }
    ]


async def test_validate_provider_batch_request_uses_tenant_default_when_model_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def _resolve_tenant_model(tenant_id: str, model: str, *, allow_fallback: bool):
        calls.append(
            {
                "tenant_id": tenant_id,
                "model": model,
                "allow_fallback": allow_fallback,
            }
        )
        return SimpleNamespace(model="anthropic/claude-sonnet-4-20250514")

    async def _require_api_key(*, provider: str, model: str, tenant_id: str | None) -> str:
        assert provider == "anthropic"
        assert model == "anthropic/claude-sonnet-4-20250514"
        assert tenant_id == "tenant-a"
        return "sk-ant-test"

    monkeypatch.setattr(provider_batches, "resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr(provider_batches, "_require_api_key", _require_api_key)

    await provider_batches.validate_provider_batch_request(
        _request(model=None, operation="sentiment"),
        tenant_id="tenant-a",
    )

    assert calls == [
        {
            "tenant_id": "tenant-a",
            "model": provider_batches.DEFAULT_TOOL_LLM_MODEL,
            "allow_fallback": True,
        }
    ]


async def test_submit_provider_batch_uses_resolved_tenant_model(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolve_tenant_model(tenant_id: str, model: str, *, allow_fallback: bool):
        assert tenant_id == "tenant-a"
        assert model == "tenant-default-model"
        assert allow_fallback is False
        return SimpleNamespace(model="anthropic/claude-sonnet-4-20250514")

    async def _submit_anthropic_batch(**kwargs: Any) -> dict[str, Any]:
        request = kwargs["request"]
        assert request.model == "anthropic/claude-sonnet-4-20250514"
        assert [item.custom_id for item in kwargs["work_items"]] == ["item_0"]
        return {
            "provider": "anthropic",
            "model": request.model,
            "provider_batch_id": "msgbatch_123",
            "provider_status": "in_progress",
        }

    monkeypatch.setattr(provider_batches, "resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr(provider_batches, "_submit_anthropic_batch", _submit_anthropic_batch)

    submission = await provider_batches.submit_provider_batch(
        job_id="job-1",
        request=_request(model="tenant-default-model", operation="purpose"),
        tenant_id="tenant-a",
    )

    assert submission.provider_metadata["provider"] == "anthropic"
    assert submission.provider_metadata["model"] == "anthropic/claude-sonnet-4-20250514"
    assert submission.provider_metadata["provider_batch_id"] == "msgbatch_123"
    assert submission.provider_metadata["item_count"] == 1


async def test_validate_provider_batch_request_rejects_unsupported_provider() -> None:
    with pytest.raises(ProviderBatchError, match="not supported"):
        await provider_batches.validate_provider_batch_request(_request(model="cohere/command-r"), tenant_id=None)


async def test_sentiment_operation_builds_json_work_item() -> None:
    work_items, response_format = provider_batches.build_provider_batch_work_items(
        _request(operation="sentiment", model="openai/gpt-4.1-mini")
    )

    assert [item.custom_id for item in work_items] == ["item_0"]
    assert response_format is not None
    schema = response_format["json_schema"]["schema"]
    assert schema["required"] == ["sentiment", "score", "confidence"]
    assert work_items[0].messages[0]["role"] == "system"
    assert "sentiment" in work_items[0].messages[0]["content"].lower()


async def test_openai_compatible_results_parse_indexed_json() -> None:
    output = {
        "custom_id": "item_0",
        "response": {
            "status_code": 200,
            "body": {"choices": [{"message": {"content": '{"score": 0.8, "label": "positive"}'}}]},
        },
    }

    results = provider_batches._parse_openai_compatible_jsonl(
        json.dumps(output) + "\n",
        {"type": "json_object"},
    )

    assert results == [
        {
            "index": 0,
            "success": True,
            "result": {"score": 0.8, "label": "positive"},
            "error": None,
        }
    ]


async def test_invalid_structured_provider_item_is_item_failure() -> None:
    output = {
        "custom_id": "item_0",
        "response": {
            "status_code": 200,
            "body": {"choices": [{"message": {"content": "not json"}}]},
        },
    }

    results = provider_batches._parse_openai_compatible_jsonl(
        json.dumps(output) + "\n",
        {"type": "json_object"},
    )

    assert results == [
        {
            "index": 0,
            "success": False,
            "result": None,
            "error": "Provider batch returned invalid JSON: Expecting value: line 1 column 1 (char 0)",
        }
    ]


async def test_litellm_poll_reads_success_and_error_output_files(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _litellm_auth_kwargs(**_kwargs: Any) -> dict[str, Any]:
        return {}

    async def _aretrieve_batch(**_kwargs: Any):
        return SimpleNamespace(
            status="completed",
            output_file_id="file-success",
            error_file_id="file-error",
            request_counts={"completed": 1, "failed": 1, "total": 2},
            usage={"total_tokens": 12},
        )

    async def _afile_content(*, file_id: str, **_kwargs: Any) -> str:
        if file_id == "file-success":
            return (
                json.dumps(
                    {
                        "custom_id": "item_0",
                        "response": {
                            "status_code": 200,
                            "body": {"choices": [{"message": {"content": '{"score": 0.8, "label": "positive"}'}}]},
                        },
                    }
                )
                + "\n"
            )
        if file_id == "file-error":
            return json.dumps({"custom_id": "item_1", "error": {"message": "rate limited"}}) + "\n"
        raise AssertionError(f"unexpected file id {file_id}")

    monkeypatch.setattr(provider_batches, "_litellm_auth_kwargs", _litellm_auth_kwargs)
    monkeypatch.setattr(provider_batches.litellm, "aretrieve_batch", _aretrieve_batch)
    monkeypatch.setattr(provider_batches.litellm, "afile_content", _afile_content)

    result = await provider_batches._poll_litellm_batch(
        request=_request(
            operation="sentiment",
            items=[
                {"id": "email-1", "content": "great"},
                {"id": "email-2", "content": "bad"},
            ],
            response_format={"type": "json_object"},
        ),
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-1",
        },
        tenant_id="tenant-a",
    )

    assert isinstance(result, ProviderBatchCompleted)
    assert result.status == "completed"
    assert result.provider_metadata["error_file_id"] == "file-error"
    assert result.provider_metadata["request_counts"] == {"completed": 1, "failed": 1, "total": 2}
    assert result.provider_metadata["usage"] == {"total_tokens": 12}
    assert result.item_results == [
        {
            "index": 0,
            "success": True,
            "result": {"score": 0.8, "label": "positive"},
            "error": None,
        },
        {
            "index": 1,
            "success": False,
            "result": None,
            "error": '{"message": "rate limited"}',
        },
    ]


@pytest.mark.parametrize(
    ("provider_status", "expected_type", "expected_status", "expected_error"),
    [
        pytest.param("validating", ProviderBatchPending, "pending", None, id="pending"),
        pytest.param("failed", ProviderBatchFailed, "failed", "Provider batch failed", id="failed"),
        pytest.param("expired", ProviderBatchFailed, "failed", "Provider batch failed", id="expired"),
        pytest.param(
            "cancelled",
            ProviderBatchCancelled,
            "cancelled",
            "Provider batch was cancelled",
            id="cancelled",
        ),
    ],
)
async def test_litellm_poll_maps_native_statuses_to_closed_results(
    monkeypatch: pytest.MonkeyPatch,
    provider_status: str,
    expected_type: type[ProviderBatchPollResult],
    expected_status: str,
    expected_error: str | None,
) -> None:
    monkeypatch.setattr(provider_batches, "_litellm_auth_kwargs", AsyncMock(return_value={}))
    monkeypatch.setattr(
        provider_batches.litellm,
        "aretrieve_batch",
        AsyncMock(return_value=SimpleNamespace(status=provider_status)),
    )

    result = await provider_batches._poll_litellm_batch(
        request=_request(),
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-1",
        },
        tenant_id="tenant-a",
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == provider_status
    assert getattr(result, "error", None) == expected_error


async def test_litellm_auth_kwargs_uses_tenant_key_for_tenant_managed_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve_tenant_api_key(tenant_id: str, model: str) -> str:
        assert tenant_id == "tenant-a"
        assert model == "openai/gpt-4.1-mini"
        return "tenant-openai-key"

    monkeypatch.setattr(provider_batches, "resolve_tenant_api_key", _resolve_tenant_api_key)

    kwargs = await provider_batches._litellm_auth_kwargs(
        provider="openai",
        model="openai/gpt-4.1-mini",
        tenant_id="tenant-a",
    )

    assert kwargs == {"api_key": "tenant-openai-key"}


async def test_litellm_auth_kwargs_leaves_external_litellm_providers_to_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve_tenant_api_key(_tenant_id: str, _model: str) -> str:
        raise AssertionError("Azure and Vertex are not tenant BYO-key providers")

    monkeypatch.delenv("AZURE_API_KEY", raising=False)
    monkeypatch.setattr(provider_batches, "resolve_tenant_api_key", _resolve_tenant_api_key)

    assert (
        await provider_batches._litellm_auth_kwargs(
            provider="azure",
            model="azure/gpt-4.1-mini",
            tenant_id="tenant-a",
        )
        == {}
    )
    assert (
        await provider_batches._litellm_auth_kwargs(
            provider="vertex_ai",
            model="vertex_ai/gemini-2.5-flash",
            tenant_id="tenant-a",
        )
        == {}
    )


async def test_xai_submission_uses_documented_file_batch_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _Response:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    class _Client:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> _Response:
            calls.append({"url": url, **kwargs})
            if url == "https://api.x.ai/v1/files":
                return _Response({"id": "file-1"})
            if url == "https://api.x.ai/v1/batches":
                return _Response({"batch_id": "batch-1"})
            raise AssertionError(f"unexpected xAI POST {url}")

    async def _require_api_key(*, provider: str, model: str, tenant_id: str | None) -> str:
        assert provider == "xai"
        assert model == "xai/grok-4-1-fast-reasoning"
        assert tenant_id == "tenant-a"
        return "xai-key"

    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(provider_batches, "_require_api_key", _require_api_key)
    request = _request(model="xai/grok-4-1-fast-reasoning", operation="sentiment")
    work_items, response_format = provider_batches.build_provider_batch_work_items(request)

    metadata = await provider_batches._submit_xai_batch(
        job_id="job-1",
        request=request,
        work_items=work_items,
        response_format=response_format,
        tenant_id="tenant-a",
    )

    assert metadata == {
        "provider": "xai",
        "model": "xai/grok-4-1-fast-reasoning",
        "provider_batch_id": "batch-1",
        "input_file_id": "file-1",
        "provider_status": "submitted",
    }
    upload_call, create_call = calls
    file_name, content, mime_type = upload_call["files"]["file"]
    assert file_name == "batch_requests.jsonl"
    assert mime_type == "application/jsonl"
    row = json.loads(content.decode("utf-8").strip())
    assert row["custom_id"] == "item_0"
    assert row["method"] == "POST"
    assert row["url"] == "/v1/chat/completions"
    assert row["body"]["model"] == "grok-4-1-fast-reasoning"
    assert row["body"]["response_format"] == response_format
    assert create_call["json"] == {"name": "agentflow_job-1", "input_file_id": "file-1"}


async def test_xai_polling_keeps_missing_pending_count_non_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"state": {}}

    class _Client:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def get(self, _url: str, **_kwargs: Any) -> _Response:
            return _Response()

    async def _require_api_key(*, provider: str, model: str, tenant_id: str | None) -> str:
        assert provider == "xai"
        assert model == "xai/grok-4-1-fast-reasoning"
        assert tenant_id == "tenant-a"
        return "xai-key"

    async def _fetch_xai_results(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("missing num_pending must not trigger result fetching")

    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(provider_batches, "_require_api_key", _require_api_key)
    monkeypatch.setattr(provider_batches, "_fetch_xai_results", _fetch_xai_results)

    result = await provider_batches._poll_xai_batch(
        request=_request(model="xai/grok-4-1-fast-reasoning", operation="sentiment"),
        provider_metadata={"model": "xai/grok-4-1-fast-reasoning", "provider_batch_id": "batch-1"},
        tenant_id="tenant-a",
    )

    assert isinstance(result, ProviderBatchPending)
    assert result.status == "pending"
    assert result.provider_metadata["provider_status"] == "processing"


@pytest.mark.parametrize(
    ("processing_status", "results_row", "expected_type", "expected_status"),
    [
        pytest.param("in_progress", None, ProviderBatchPending, "pending", id="pending"),
        pytest.param(
            "ended",
            {
                "custom_id": "item_0",
                "result": {
                    "type": "succeeded",
                    "message": {"content": [{"type": "text", "text": "positive"}]},
                },
            },
            ProviderBatchCompleted,
            "completed",
            id="completed",
        ),
        pytest.param(
            "ended",
            {"custom_id": "item_0", "result": {"type": "errored", "error": {"message": "rejected"}}},
            ProviderBatchFailed,
            "failed",
            id="failed-items",
        ),
    ],
)
async def test_anthropic_poll_maps_native_statuses_to_closed_results(
    monkeypatch: pytest.MonkeyPatch,
    processing_status: str,
    results_row: dict[str, Any] | None,
    expected_type: type[ProviderBatchPending] | type[ProviderBatchCompleted] | type[ProviderBatchFailed],
    expected_status: str,
) -> None:
    responses = [
        _BatchPollResponse(
            {"processing_status": processing_status, "request_counts": {"processing": 1}},
        )
    ]
    if results_row is not None:
        responses.append(_BatchPollResponse({}, text=json.dumps(results_row)))
    client = _BatchPollClient(responses)
    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(provider_batches, "_require_api_key", AsyncMock(return_value="anthropic-key"))

    result = await provider_batches._poll_anthropic_batch(
        request=_request(model="anthropic/claude-sonnet-4-20250514"),
        provider_metadata={
            "model": "anthropic/claude-sonnet-4-20250514",
            "provider_batch_id": "batch-1",
        },
        tenant_id="tenant-a",
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == processing_status
    assert not responses


@pytest.mark.parametrize(
    ("payload", "expected_type", "expected_status", "expected_provider_status", "expected_error"),
    [
        pytest.param(
            {"status": "queued", "state": {"num_pending": 1}},
            ProviderBatchPending,
            "pending",
            "processing",
            None,
            id="pending",
        ),
        pytest.param(
            {"status": "failed", "state": {"num_pending": 0}},
            ProviderBatchFailed,
            "failed",
            "failed",
            "xAI batch failed",
            id="failed",
        ),
        pytest.param(
            {"status": "expired", "state": {"num_pending": 0}},
            ProviderBatchFailed,
            "failed",
            "expired",
            "xAI batch expired",
            id="expired",
        ),
        pytest.param(
            {"status": "cancelled", "state": {"num_pending": 0}},
            ProviderBatchCancelled,
            "cancelled",
            "cancelled",
            "xAI batch cancelled",
            id="cancelled",
        ),
        pytest.param(
            {"status": "succeeded", "state": {"num_pending": 0}},
            ProviderBatchCompleted,
            "completed",
            "completed",
            None,
            id="completed",
        ),
    ],
)
async def test_xai_poll_maps_native_statuses_to_closed_results(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_type: type[ProviderBatchPollResult],
    expected_status: str,
    expected_provider_status: str,
    expected_error: str | None,
) -> None:
    client = _BatchPollClient([_BatchPollResponse(payload)])
    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(provider_batches, "_require_api_key", AsyncMock(return_value="xai-key"))
    monkeypatch.setattr(
        provider_batches,
        "_fetch_xai_results",
        AsyncMock(
            return_value=json.dumps(
                {
                    "custom_id": "item_0",
                    "batch_result": {
                        "response": {"chat_get_completion": {"choices": [{"message": {"content": "positive"}}]}}
                    },
                }
            )
        ),
    )

    result = await provider_batches._poll_xai_batch(
        request=_request(model="xai/grok-4-1-fast-reasoning"),
        provider_metadata={"model": "xai/grok-4-1-fast-reasoning", "provider_batch_id": "batch-1"},
        tenant_id="tenant-a",
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == expected_provider_status
    assert getattr(result, "error", None) == expected_error


@pytest.mark.parametrize(
    ("provider_status", "response_payload", "expected_type", "expected_status", "expected_error"),
    [
        pytest.param("JOB_STATE_PENDING", None, ProviderBatchPending, "pending", None, id="pending"),
        pytest.param(
            "JOB_STATE_FAILED",
            None,
            ProviderBatchFailed,
            "failed",
            "Provider batch failed",
            id="failed",
        ),
        pytest.param(
            "JOB_STATE_EXPIRED",
            None,
            ProviderBatchFailed,
            "failed",
            "Provider batch failed",
            id="expired",
        ),
        pytest.param(
            "JOB_STATE_CANCELLED",
            None,
            ProviderBatchCancelled,
            "cancelled",
            "Provider batch was cancelled",
            id="cancelled",
        ),
        pytest.param(
            "JOB_STATE_SUCCEEDED",
            {
                "inlinedResponses": [
                    {
                        "response": {
                            "candidates": [{"content": {"parts": [{"text": "positive"}]}}],
                        }
                    }
                ]
            },
            ProviderBatchCompleted,
            "completed",
            None,
            id="completed",
        ),
    ],
)
async def test_gemini_poll_maps_native_statuses_to_closed_results(
    monkeypatch: pytest.MonkeyPatch,
    provider_status: str,
    response_payload: dict[str, Any] | None,
    expected_type: type[ProviderBatchPollResult],
    expected_status: str,
    expected_error: str | None,
) -> None:
    payload: dict[str, Any] = {"metadata": {"state": provider_status}}
    if response_payload is not None:
        payload["response"] = response_payload
    client = _BatchPollClient([_BatchPollResponse(payload)])
    monkeypatch.setattr(provider_batches.httpx, "AsyncClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(provider_batches, "_require_api_key", AsyncMock(return_value="gemini-key"))

    result = await provider_batches._poll_gemini_batch(
        request=_request(model="google/gemini-2.5-flash"),
        provider_metadata={"model": "google/gemini-2.5-flash", "provider_batch_id": "operations/batch-1"},
        tenant_id="tenant-a",
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == provider_status
    assert getattr(result, "error", None) == expected_error


async def test_xai_results_prefer_custom_id_over_internal_batch_request_id() -> None:
    content = json.dumps(
        {
            "batch_request_id": "internal-request-id",
            "custom_id": "item_0",
            "batch_result": {
                "response": {
                    "chat_get_completion": {
                        "choices": [{"message": {"content": "positive"}}],
                    }
                }
            },
        }
    )

    results = provider_batches._parse_xai_results(content, response_format=None)

    assert results == [{"index": 0, "success": True, "result": "positive", "error": None}]


async def test_anthropic_results_preserve_message_usage() -> None:
    content = json.dumps(
        {
            "custom_id": "item_0",
            "result": {
                "type": "succeeded",
                "message": {
                    "content": [{"type": "text", "text": "positive"}],
                    "model": "claude-sonnet-4-20250514",
                    "usage": {
                        "input_tokens": 2000,
                        "output_tokens": 1000,
                        "cache_read_input_tokens": 80,
                        "cache_creation_input_tokens": 120,
                    },
                },
            },
        }
    )

    results = provider_batches._parse_anthropic_jsonl(content, response_format=None)

    assert results == [
        {
            "index": 0,
            "success": True,
            "result": "positive",
            "error": None,
            "usage": {
                "input_tokens": 2200,
                "prompt_tokens": 2200,
                "output_tokens": 1000,
                "completion_tokens": 1000,
                "total_tokens": 3200,
                "cache_read_input_tokens": 80,
                "cache_creation_input_tokens": 120,
            },
            "provider_usage": {
                "input_tokens": 2000,
                "output_tokens": 1000,
                "cache_read_input_tokens": 80,
                "cache_creation_input_tokens": 120,
            },
            "provider_model": "claude-sonnet-4-20250514",
        }
    ]


async def test_gemini_results_normalize_usage_metadata() -> None:
    content = json.dumps(
        {
            "key": "item_0",
            "response": {
                "candidates": [{"content": {"parts": [{"text": "positive"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 3,
                    "thoughtsTokenCount": 2,
                    "totalTokenCount": 17,
                    "cachedContentTokenCount": 4,
                },
            },
        }
    )

    results = provider_batches._parse_gemini_jsonl(content, response_format=None)

    assert results == [
        {
            "index": 0,
            "success": True,
            "result": "positive",
            "error": None,
            "usage": {
                "input_tokens": 12,
                "output_tokens": 5,
                "total_tokens": 17,
                "cache_read_input_tokens": 4,
                "reasoning_tokens": 2,
            },
        }
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('```json\n{"answer": "yes"}\n```', {"answer": "yes"}),
        ('```json\n{"answer": "yes"}\n```\nextra prose', {"answer": "yes"}),
        ('{"answer": "yes"}', {"answer": "yes"}),
    ],
)
async def test_provider_batch_result_content_parses_supported_json_fence_shapes(
    content: str,
    expected: dict[str, str],
) -> None:
    assert provider_batches._parse_result_content(content, {"type": "json_object"}) == expected


@pytest.mark.parametrize(
    "content",
    [
        'prefix ```json\n{"answer": "yes"}\n``` suffix',
        "not json at all",
    ],
)
async def test_provider_batch_result_content_rejects_unsupported_json_fence_shapes(content: str) -> None:
    with pytest.raises(ProviderBatchError, match="Provider batch returned invalid JSON"):
        provider_batches._parse_result_content(content, {"type": "json_object"})


async def test_gemini_text_extraction_handles_missing_candidate_content() -> None:
    assert provider_batches._extract_gemini_text({"candidates": [{}]}) == ""
    assert provider_batches._extract_gemini_text({"candidates": [{"content": None}]}) == ""


async def test_provider_submission_uses_persisted_batch_items(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_item_ids: list[str | None] = []

    async def _mark_processing(job_id: str) -> BatchJobOwnership:
        assert job_id == "job-1"
        return make_batch_job_ownership(job_id)

    async def _get_pending_items(job_id: str) -> list[PendingJobItem]:
        assert job_id == "job-1"
        return [
            PendingJobItem(index=0, data={"id": "email-1", "content": "first"}),
            PendingJobItem(index=1, data={"id": "email-2", "content": "second"}),
        ]

    async def _submit_provider_batch(*, job_id: str, request: CompletionRequest, tenant_id: str | None):
        assert job_id == "job-1"
        assert tenant_id == "tenant-a"
        captured_item_ids.extend(item.id for item in request.items)
        return ProviderBatchSubmission(
            provider_metadata={
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch_123",
            }
        )

    async def _mark_provider_batch_submitted(
        ownership: BatchJobOwnership,
        provider_metadata: dict[str, Any],
    ) -> bool:
        assert ownership == make_batch_job_ownership("job-1")
        assert provider_metadata["provider_batch_id"] == "batch_123"
        return True

    monkeypatch.setattr(processor, "mark_processing", _mark_processing)
    monkeypatch.setattr(processor, "get_pending_items", _get_pending_items)
    monkeypatch.setattr(processor, "submit_provider_batch", _submit_provider_batch)
    monkeypatch.setattr(processor, "mark_provider_batch_submitted", _mark_provider_batch_submitted)

    await processor.process_provider_batch_submission(
        job_id="job-1",
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
        },
        tenant_id="tenant-a",
    )

    assert captured_item_ids == ["email-1", "email-2"]


async def test_provider_submission_terminalizes_claim_when_preprocessing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_batch_job_ownership("job-1")
    mark_failed = AsyncMock()
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(processor, "get_pending_items", AsyncMock(side_effect=RuntimeError("database unavailable")))
    monkeypatch.setattr(processor, "mark_failed", mark_failed)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", AsyncMock())

    await processor.process_provider_batch_submission("job-1", {"operation": "sentiment"}, "tenant-a")

    mark_failed.assert_awaited_once_with(ownership, "database unavailable")


async def test_provider_submission_timeout_is_left_for_ambiguity_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_batch_job_ownership("job-1")
    mark_failed = AsyncMock()
    deliver_webhook = AsyncMock()
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(
        processor,
        "get_pending_items",
        AsyncMock(return_value=[SimpleNamespace(index=0, data={"id": "email-1", "text": "hello"})]),
    )
    monkeypatch.setattr(processor, "submit_provider_batch", AsyncMock(side_effect=TimeoutError("response lost")))
    monkeypatch.setattr(processor, "mark_failed", mark_failed)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", deliver_webhook)

    await processor.process_provider_batch_submission(
        "job-1",
        {"execution_mode": "provider_batch", "operation": "sentiment", "model": "openai/gpt-4.1-mini"},
        "tenant-a",
    )

    mark_failed.assert_not_awaited()
    deliver_webhook.assert_not_awaited()


async def test_provider_submission_handoff_failure_cancels_known_provider_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_batch_job_ownership("job-1")
    submission = ProviderBatchSubmission(
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-1",
        }
    )
    cancel_provider_batch = AsyncMock()
    mark_failed = AsyncMock()
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(
        processor,
        "get_pending_items",
        AsyncMock(return_value=[SimpleNamespace(index=0, data={"id": "email-1", "text": "hello"})]),
    )
    monkeypatch.setattr(processor, "submit_provider_batch", AsyncMock(return_value=submission))
    monkeypatch.setattr(
        processor,
        "mark_provider_batch_submitted",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )
    monkeypatch.setattr(processor, "cancel_provider_batch", cancel_provider_batch)
    monkeypatch.setattr(processor, "mark_failed", mark_failed)

    await processor.process_provider_batch_submission(
        "job-1",
        {"execution_mode": "provider_batch", "operation": "sentiment", "model": "openai/gpt-4.1-mini"},
        "tenant-a",
    )

    cancel_provider_batch.assert_awaited_once_with(
        provider_metadata=submission.provider_metadata,
        tenant_id="tenant-a",
    )
    mark_failed.assert_not_awaited()


@pytest.mark.parametrize(
    ("poll_result", "expected_terminal_status"),
    [
        pytest.param(
            ProviderBatchPending(provider_metadata={"provider_status": "in_progress"}),
            None,
            id="pending",
        ),
        pytest.param(
            ProviderBatchCompleted(
                provider_metadata={"provider_status": "completed"},
                item_results=[
                    {
                        "index": 0,
                        "success": True,
                        "result": {"score": 0.8},
                        "error": None,
                        "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                    }
                ],
            ),
            "completed",
            id="completed",
        ),
        pytest.param(
            ProviderBatchFailed(
                provider_metadata={"provider_status": "expired"},
                item_results=[{"index": 0, "success": False, "result": None, "error": "expired"}],
                error="Provider batch failed",
            ),
            "failed",
            id="failed",
        ),
        pytest.param(
            ProviderBatchCancelled(
                provider_metadata={"provider_status": "cancelled"},
                error="Provider batch was cancelled",
            ),
            "cancelled",
            id="cancelled",
        ),
    ],
)
async def test_submitted_provider_poll_routes_each_closed_result_branch(
    monkeypatch: pytest.MonkeyPatch,
    poll_result: ProviderBatchPollResult,
    expected_terminal_status: str | None,
) -> None:
    ownership = make_provider_poll_ownership("job-1")
    record_usage = AsyncMock()
    release_poll = AsyncMock(return_value=True)
    complete_poll = AsyncMock(return_value=True)
    fail_poll = AsyncMock(return_value=True)
    cancel_poll = AsyncMock(return_value=True)
    verify_ownership = AsyncMock(return_value=True)
    deliver_webhook = AsyncMock()
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(return_value=poll_result))
    monkeypatch.setattr(processor, "_record_provider_batch_usage_event", record_usage)
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", complete_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail_poll)
    monkeypatch.setattr(processor, "cancel_provider_batch_poll", cancel_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", verify_ownership)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", deliver_webhook)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
        },
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
                "item_count": 1,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    if expected_terminal_status == "completed":
        record_usage.assert_awaited_once()
        verify_ownership.assert_awaited_once_with(ownership)
        complete_poll.assert_awaited_once_with(ownership, poll_result.provider_metadata, poll_result.item_results)
    else:
        record_usage.assert_not_awaited()
        complete_poll.assert_not_awaited()
    if expected_terminal_status == "failed":
        fail_poll.assert_awaited_once_with(
            ownership,
            poll_result.error,
            poll_result.provider_metadata,
            poll_result.item_results,
        )
    else:
        fail_poll.assert_not_awaited()
    if expected_terminal_status == "cancelled":
        cancel_poll.assert_awaited_once_with(ownership, poll_result.error, poll_result.provider_metadata)
    else:
        cancel_poll.assert_not_awaited()
    if expected_terminal_status is None:
        release_poll.assert_awaited_once_with(ownership, poll_result.provider_metadata)
        deliver_webhook.assert_not_awaited()
    else:
        deliver_webhook.assert_awaited_once()
        assert deliver_webhook.await_args.kwargs["status"] == expected_terminal_status


async def test_provider_poll_lease_loss_cancels_in_flight_remote_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-lease-loss")
    work_started = asyncio.Event()
    work_cancelled = asyncio.Event()

    async def _blocked_work() -> None:
        work_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            work_cancelled.set()

    monkeypatch.setattr(job_store, "refresh_provider_poll_lease", AsyncMock(return_value=None))
    with pytest.raises(job_store.BatchJobClaimLost, match="Provider poll claim lost"):
        await job_store.run_with_provider_poll_lease(_blocked_work(), ownership, interval_seconds=0.001)

    assert work_started.is_set()
    assert work_cancelled.is_set()


async def test_cancelled_provider_poll_releases_its_owned_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-task-cancelled")
    poll_started = asyncio.Event()
    poll_cancelled = asyncio.Event()
    release_poll = AsyncMock(return_value=True)

    async def _blocked_provider_poll(**_kwargs: Any) -> ProviderBatchPollResult:
        poll_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            poll_cancelled.set()
        raise AssertionError("cancelled provider poll cannot return")

    monkeypatch.setattr(processor, "poll_provider_batch", _blocked_provider_poll)
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    task = asyncio.create_task(
        processor.poll_submitted_provider_batch_job(
            ownership=ownership,
            request_payload={
                "execution_mode": "provider_batch",
                "operation": "sentiment",
                "model": "openai/gpt-4.1-mini",
            },
            metadata={
                "provider_batch": {
                    "provider": "openai",
                    "model": "openai/gpt-4.1-mini",
                    "provider_batch_id": "batch-1",
                }
            },
            tenant_id="tenant-a",
            owner_user_id=_BATCH_OWNER_ID,
        )
    )
    await poll_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert poll_cancelled.is_set()
    release_poll.assert_awaited_once_with(ownership)


@pytest.mark.parametrize(
    "poll_error",
    [
        pytest.param(ProviderBatchError("provider response was invalid"), id="provider-contract-error"),
        pytest.param(httpx.TransportError("provider transport unavailable"), id="transport-error"),
    ],
)
async def test_submitted_provider_poll_keeps_polling_errors_outside_result_model(
    monkeypatch: pytest.MonkeyPatch,
    poll_error: Exception,
) -> None:
    ownership = make_provider_poll_ownership("job-1")
    fail_poll = AsyncMock(return_value=True)
    deliver_webhook = AsyncMock()
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(side_effect=poll_error))
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail_poll)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", deliver_webhook)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
        },
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    fail_poll.assert_awaited_once_with(ownership, str(poll_error))
    deliver_webhook.assert_awaited_once()
    assert deliver_webhook.await_args.kwargs["status"] == "failed"


async def test_completed_provider_poll_rejects_incomplete_results(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-1")
    failed_errors: list[str] = []

    async def _poll_provider_batch(**_kwargs: Any) -> ProviderBatchPollResult:
        return ProviderBatchCompleted(
            provider_metadata={},
            item_results=[{"index": 0, "success": True, "result": {"score": 0.8}, "error": None}],
        )

    async def _complete_provider_batch_poll(*_args: Any) -> bool:
        raise AssertionError("incomplete provider results must not complete the job")

    async def _fail_provider_batch_poll(_ownership: Any, error: str, *_args: Any) -> bool:
        failed_errors.append(error)
        return True

    async def _deliver_batch_webhook(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", _complete_provider_batch_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", _fail_provider_batch_poll)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", _deliver_batch_webhook)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
        },
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
                "item_count": 2,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    assert len(failed_errors) == 1
    assert "missing indexes: [1]" in failed_errors[0]


async def test_completed_openai_provider_poll_records_batch_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-1")
    usage_calls: list[dict[str, Any]] = []
    saved_results: list[dict[str, Any]] = []

    async def _poll_provider_batch(**_kwargs: Any) -> ProviderBatchPollResult:
        return ProviderBatchCompleted(
            provider_metadata={"provider_status": "completed", "request_counts": {"completed": 1, "total": 1}},
            item_results=[
                {
                    "index": 0,
                    "success": True,
                    "result": {"score": 0.8},
                    "error": None,
                    "usage": {"prompt_tokens": 2000, "completion_tokens": 1000, "total_tokens": 3000},
                }
            ],
        )

    async def _complete_provider_batch_poll(
        _ownership: Any,
        _provider_metadata: dict[str, Any],
        results: list[dict[str, Any]],
    ) -> bool:
        saved_results.extend(results)
        return True

    async def _deliver_batch_webhook(**_kwargs: Any) -> None:
        return None

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    from framework.llm import litellm_service

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", _complete_provider_batch_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "_deliver_batch_webhook", _deliver_batch_webhook)
    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-5.4-mini",
        },
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-5.4-mini",
                "provider_batch_id": "batch-1",
                "item_count": 1,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    assert saved_results
    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["tenant_id"] == "tenant-a"
    assert usage["usage_event_key"] == "provider_batch_usage_job-1"
    assert usage["model"] == "openai/gpt-5.4-mini"
    assert usage["input_tokens"] == 2000
    assert usage["output_tokens"] == 1000
    assert usage["total_cost_usd"] == pytest.approx(0.003, abs=1e-10)
    assert usage["pricing_basis"]["service_tier"] == "batch"
    assert usage["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"
    assert usage["metadata"]["operation"] == "provider_batch"
    assert usage["metadata"]["batch_job_id"] == "job-1"


async def test_xai_provider_batch_usage_uses_provider_reported_cost_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    result = await processor._record_provider_batch_usage_event(
        job_id="job-1",
        request=_request(model="xai/grok-4", operation="sentiment"),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={
            "provider": "xai",
            "model": "xai/grok-4",
            "provider_batch_id": "batch-1",
            "provider_status": "completed",
            "item_count": 1,
        },
        item_results=[
            {
                "index": 0,
                "success": True,
                "result": {"score": 0.8},
                "error": None,
                "usage": {
                    "prompt_tokens": 2000,
                    "completion_tokens": 1000,
                    "cost_in_usd_ticks": 42_000_000,
                },
            }
        ],
    )

    assert result is None
    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["total_cost_usd"] == pytest.approx(0.0042, abs=1e-10)
    assert usage["pricing_basis"]["service_tier"] == "batch"
    assert usage["pricing_basis"]["service_tier_pricing"] == "provider_reported"
    assert usage["pricing_basis"]["provider_reported_cost"] is True
    assert usage["pricing_basis"]["provider_reported_cost_source"] == "usage.cost_in_usd_ticks"
    assert usage["pricing_basis"]["estimated_component_allocation"] is True
    assert usage["metadata"]["operation"] == "provider_batch"


async def test_provider_batch_producer_emits_the_canonical_durable_usage_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.llm import litellm_service
    from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE

    captured: dict[str, Any] = {}

    async def _enqueue_outbox(handler_name: str, payload: dict[str, Any]) -> str:
        assert handler_name == HANDLER_RECORD_LLM_USAGE
        captured.update(payload)
        return "00000000-0000-0000-0000-000000000001"

    @asynccontextmanager
    async def _tenant_context(_tenant_id: str):
        yield

    monkeypatch.setattr(litellm_service, "enqueue_outbox", _enqueue_outbox)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    await processor._record_provider_batch_usage_event(
        job_id="job-codec-parity",
        request=_request(model="openai/gpt-5.4-mini", operation="sentiment"),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-5.4-mini",
            "provider_batch_id": "batch-codec-parity",
            "provider_status": "completed",
            "item_count": 1,
        },
        item_results=[
            {
                "index": 0,
                "success": True,
                "result": {"score": 0.8},
                "error": None,
                "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
            }
        ],
    )

    usage_event = LlmUsageOutboxPayload.decode(captured)
    assert captured == usage_event.to_payload()
    assert usage_event.usage_event_key == "provider_batch_usage_job-codec-parity"
    assert usage_event.tenant_name == "tenant-a"
    assert usage_event.user_id == _BATCH_OWNER_ID
    assert usage_event.principal_type == "human"
    assert usage_event.pricing_basis["provider_batch"] is True
    assert usage_event.metadata["operation"] == "provider_batch"


async def test_provider_batch_usage_fails_when_durable_usage_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _record_llm_usage_event(**_kwargs: Any) -> bool:
        return False

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    with pytest.raises(ProviderBatchError, match="usage row could not be enqueued"):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="openai/gpt-5.4-mini", operation="sentiment"),
            tenant_id="tenant-a",
            owner_user_id=_BATCH_OWNER_ID,
            provider_metadata={
                "provider": "openai",
                "model": "openai/gpt-5.4-mini",
                "provider_batch_id": "batch-1",
                "provider_status": "completed",
                "item_count": 1,
            },
            item_results=[
                {
                    "index": 0,
                    "success": True,
                    "result": {"score": 0.8},
                    "error": None,
                    "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
                }
            ],
        )


async def test_xai_cost_tick_parser_rejects_non_numeric_shapes() -> None:
    assert processor._usd_from_ticks(42_000_000) == pytest.approx(0.0042, abs=1e-10)
    assert processor._usd_from_ticks("42000000") is None
    assert processor._usd_from_ticks(True) is None


async def test_provider_batch_usage_normalizers_reject_non_integer_counts() -> None:
    anthropic = provider_batches._normalize_anthropic_usage(
        {"input_tokens": True, "output_tokens": "5", "cache_read_input_tokens": 3}
    )
    assert anthropic["input_tokens"] == 3
    assert anthropic["output_tokens"] == 0

    gemini = provider_batches._normalize_gemini_usage(
        {"usageMetadata": {"promptTokenCount": "5", "candidatesTokenCount": False, "totalTokenCount": 9}}
    )
    assert gemini == {"input_tokens": 0, "output_tokens": 9, "total_tokens": 9}

    with pytest.raises(ValueError, match="cache_read_input_tokens"):
        processor._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cache_read_input_tokens": True,
            }
        )
    with pytest.raises(ValueError, match="reasoning_tokens"):
        processor._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "completion_tokens_details": {"reasoning_tokens": False},
            }
        )


async def test_provider_batch_usage_rejects_malformed_detail_objects() -> None:
    with pytest.raises(ValueError, match="prompt_tokens_details"):
        processor._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "prompt_tokens_details": [],
            }
        )
    with pytest.raises(ValueError, match="completion_tokens_details"):
        processor._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "completion_tokens_details": [],
            }
        )


async def test_provider_batch_usage_prices_each_item_before_long_context_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    await processor._record_provider_batch_usage_event(
        job_id="job-1",
        request=_request(model="openai/gpt-5.4", operation="sentiment"),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-5.4",
            "provider_batch_id": "batch-1",
            "provider_status": "completed",
            "item_count": 2,
        },
        item_results=[
            {
                "index": 0,
                "success": True,
                "result": {"score": 0.8},
                "error": None,
                "usage": {"prompt_tokens": 200_000, "completion_tokens": 0},
            },
            {
                "index": 1,
                "success": True,
                "result": {"score": 0.7},
                "error": None,
                "usage": {"prompt_tokens": 200_000, "completion_tokens": 0},
            },
        ],
    )

    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["input_tokens"] == 400_000
    assert usage["total_cost_usd"] == pytest.approx(0.5, abs=1e-10)
    assert usage["pricing_basis"]["batch_cost_computation"] == "per_item"
    assert usage["pricing_basis"]["batch_rate_tiers"] == ["standard"]


async def test_xai_provider_batch_cost_breakdown_records_cost_only_row(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    result = await processor._record_provider_batch_usage_event(
        job_id="job-1",
        request=_request(model="xai/grok-4", operation="sentiment"),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={
            "provider": "xai",
            "model": "xai/grok-4",
            "provider_batch_id": "batch-1",
            "provider_status": "completed",
            "cost_breakdown": {"total_cost_usd_ticks": 42_000_000},
        },
        item_results=[],
    )

    assert result is None
    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["total_cost_usd"] == pytest.approx(0.0042, abs=1e-10)
    assert usage["pricing_basis"]["batch_cost_computation"] == "provider_reported_cost_only"
    assert usage["pricing_basis"]["estimated_component_allocation"] is False


async def test_provider_batch_usage_requires_billable_usage_details(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "record_llm_usage_event", _record_llm_usage_event)

    with pytest.raises(ProviderBatchError, match="completed without billable usage details"):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="anthropic/claude-sonnet-4-5-20250929", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={
                "provider": "anthropic",
                "model": "anthropic/claude-sonnet-4-5-20250929",
                "provider_batch_id": "batch-1",
                "provider_status": "completed",
                "item_count": 1,
            },
            item_results=[
                {
                    "index": 0,
                    "success": True,
                    "result": {"score": 0.8},
                    "error": None,
                }
            ],
        )

    assert usage_calls == []


async def test_submitted_provider_poll_marks_invalid_payload_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-1")
    failed_errors: list[str] = []

    async def _poll_provider_batch(**_kwargs: Any) -> ProviderBatchPollResult:
        raise AssertionError("invalid requests should not reach provider polling")

    async def _fail_provider_batch_poll(_ownership: Any, error: str) -> bool:
        failed_errors.append(error)
        return True

    async def _deliver_batch_webhook(**_kwargs: Any) -> None:
        raise AssertionError("invalid request payloads cannot deliver completion webhooks")

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", _fail_provider_batch_poll)
    monkeypatch.setattr(processor, "_deliver_batch_webhook", _deliver_batch_webhook)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
            "items": [],
        },
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    assert len(failed_errors) == 1
    assert "items must not be empty" in failed_errors[0]


async def test_provider_item_result_validation_rejects_duplicate_indexes() -> None:
    with pytest.raises(ProviderBatchError, match="duplicate item index 0"):
        processor._validate_provider_item_results(
            "job-1",
            [
                {"index": 0, "success": True, "result": {}, "error": None},
                {"index": 0, "success": False, "result": None, "error": "failed"},
            ],
            expected_count=2,
        )


async def test_job_store_json_column_decoder_preserves_jsonb_scalar_strings() -> None:
    assert job_store._decode_json_column("plain summary") == "plain summary"
    assert job_store._decode_json_column('{"score": 0.8}') == {"score": 0.8}
    assert job_store._decode_json_column('["renewal", "risk"]') == ["renewal", "risk"]
