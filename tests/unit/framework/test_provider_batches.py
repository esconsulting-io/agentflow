from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

import httpx
import pytest

from agentflow_core.batch import job_store, processor, provider_batch_pricing, provider_batches, webhooks
from agentflow_core.batch.job_store import PendingJobItem
from agentflow_core.batch.models import CompletionRequest
from agentflow_core.batch.provider_batches import (
    ProviderBatchCancelled,
    ProviderBatchCompleted,
    ProviderBatchError,
    ProviderBatchFailed,
    ProviderBatchPending,
    ProviderBatchPollResult,
    ProviderBatchSubmission,
)
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.job_control import job_claim, job_recovery
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.batch_jobs import make_batch_job_ownership, make_provider_poll_ownership
from tests.fixtures.llm_usage_finalization import capture_dispatch_finalization

pytestmark = [pytest.mark.asyncio]


_BATCH_OWNER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.example.auth0.com/",
    subject="auth0|ada",
    kind="human",
).user_id
_TEST_CREDENTIALS = ResolvedLiteLLMCredentials(
    billing_scope_id="billing-scope-test",
    credential_version_id="credential-version-test",
    billing_scope_kind="platform",
)
_TEST_CHARGE_PLAN = ProviderChargePlan(
    installation_id="installation-test",
    billing_scope_id="billing-scope-test",
    credential_version_id="credential-version-test",
    provider="openai",
    operation="chat_completion",
    effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
    request_dimensions={"service_tier": "batch"},
)
_REAL_DESERIALIZE_PROVIDER_CHARGE_PLAN = provider_batch_pricing.deserialize_provider_charge_plan
_TEST_BUDGET_CONTEXT = tenant_budget_context("tenant-a").model_dump(mode="json", by_alias=True)


def _test_batch_charge_plan(provider: str, model: str) -> ProviderChargePlan:
    if provider == "xai":
        return ProviderChargePlan(
            installation_id=_TEST_CHARGE_PLAN.installation_id,
            billing_scope_id=_TEST_CHARGE_PLAN.billing_scope_id,
            credential_version_id=_TEST_CHARGE_PLAN.credential_version_id,
            provider=provider,
            operation=_TEST_CHARGE_PLAN.operation,
            effective_at=_TEST_CHARGE_PLAN.effective_at,
            request_dimensions=_TEST_CHARGE_PLAN.request_dimensions,
        )
    input_rate = Decimal("0.00125") if model == "openai/gpt-5.4" else Decimal("0.0005")
    output_rate = Decimal("0.002")
    base_dimensions = {"long_context_tier": "standard", "service_tier": "batch"}
    entries: list[ProviderRateEntry] = []
    for meter, rate in (
        ("input_tokens", input_rate),
        ("output_tokens", output_rate),
        ("cached_input_tokens", input_rate / Decimal(10)),
    ):
        entries.append(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1000),
                unit_price=rate,
                dimensions=base_dimensions,
            )
        )
    if provider in {"anthropic", "bedrock"}:
        for ttl, multiplier in (("5m", Decimal("1.25")), ("1h", Decimal(2))):
            entries.append(
                ProviderRateEntry(
                    model=model,
                    operation="chat_completion",
                    meter="cache_write_input_tokens",
                    unit="token",
                    unit_size=Decimal(1000),
                    unit_price=input_rate * multiplier,
                    dimensions={**base_dimensions, "cache_ttl": ttl},
                )
            )
    else:
        entries.append(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="cache_write_input_tokens",
                unit="token",
                unit_size=Decimal(1000),
                unit_price=input_rate,
                dimensions=base_dimensions,
            )
        )
    rate_card = ProviderRateCard(
        rate_card_id=f"rate-card-{provider}-{hashlib.sha256(model.encode()).hexdigest()[:12]}",
        billing_scope_id=_TEST_CHARGE_PLAN.billing_scope_id,
        provider=provider,
        source=f"{provider}-pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=_TEST_CHARGE_PLAN.effective_at,
        entries=tuple(entries),
    )
    return ProviderChargePlan(
        installation_id=_TEST_CHARGE_PLAN.installation_id,
        billing_scope_id=_TEST_CHARGE_PLAN.billing_scope_id,
        credential_version_id=_TEST_CHARGE_PLAN.credential_version_id,
        provider=provider,
        operation=_TEST_CHARGE_PLAN.operation,
        effective_at=_TEST_CHARGE_PLAN.effective_at,
        request_dimensions=_TEST_CHARGE_PLAN.request_dimensions,
        rate_card=rate_card,
    )


def _test_dispatch_attempt(job_id: str, tenant_id: str) -> ProviderDispatchAttempt:
    return ProviderDispatchAttempt(
        attempt_id=str(uuid.uuid5(uuid.NAMESPACE_URL, job_id)),
        tenant_id=tenant_id,
        usage_event_key=f"provider_batch_usage_{job_id}",
    )


@pytest.fixture(autouse=True)
async def _provider_billing_identity(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    def charge_plan_for_metadata(metadata: dict[str, Any]) -> ProviderChargePlan:
        provider = str(metadata.get("provider") or "openai")
        model = str(metadata.get("model") or "openai/gpt-4.1-mini")
        return _test_batch_charge_plan(provider, model)

    async def capture_charge_plan(**kwargs: Any) -> ProviderChargePlan:
        model = str(kwargs["model"])
        return _test_batch_charge_plan(model.split("/", 1)[0], model)

    monkeypatch.setattr(
        processor,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=_TEST_CREDENTIALS),
    )
    monkeypatch.setattr(
        processor,
        "capture_provider_charge_plan",
        AsyncMock(side_effect=capture_charge_plan),
    )
    monkeypatch.setattr(processor, "deserialize_provider_charge_plan", charge_plan_for_metadata)

    async def get_job_status(job_id: str) -> dict[str, Any]:
        return {
            "id": job_id,
            "metadata": {"tenant_id": "tenant-a", "budget_context": _TEST_BUDGET_CONTEXT},
        }

    monkeypatch.setattr(processor, "get_status", get_job_status)

    async def admitted_attempt(job_id: str, _provider_metadata: dict[str, Any], *, tenant_id: str):
        return _test_dispatch_attempt(job_id, tenant_id)

    monkeypatch.setattr(processor, "provider_batch_dispatch_attempt", admitted_attempt)
    monkeypatch.setattr(
        processor, "captured_provider_batch_credentials", AsyncMock(return_value={"api_key": "captured-key"})
    )
    async with tenant_context("tenant-a"):
        yield


def _request(**overrides: Any) -> CompletionRequest:
    payload: dict[str, Any] = {
        "execution_mode": "provider_batch",
        "model": "openai/gpt-4.1-mini",
        "items": [{"id": "email-1", "content": "I love the product."}],
    }
    payload.update(overrides)
    return CompletionRequest.model_validate(payload)


@pytest.mark.parametrize(
    ("provider", "batch_id"),
    [
        ("openai", "../batch-1"),
        ("anthropic", "msgbatch_1/results"),
        ("xai", "batch-1?admin=true"),
        ("google", "operations/../batch-1"),
        ("google", "operations/batch%2F1"),
        ("google", "operations/batch-1#fragment"),
    ],
)
async def test_provider_batch_ids_reject_path_and_url_delimiters(provider: str, batch_id: str) -> None:
    with pytest.raises(ProviderBatchError, match="invalid resource format"):
        provider_batches._validated_provider_batch_id(provider, batch_id)


@pytest.mark.parametrize(
    ("provider", "batch_id"),
    [
        ("openai", "batch_123"),
        ("anthropic", "msgbatch_123"),
        ("xai", "batch-123"),
        ("google", "operations/batch-123"),
        ("google", "batches/batch-123"),
    ],
)
async def test_provider_batch_ids_accept_canonical_provider_formats(provider: str, batch_id: str) -> None:
    assert provider_batches._validated_provider_batch_id(provider, batch_id) == batch_id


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
        self.urls: list[str] = []

    async def __aenter__(self) -> _BatchPollClient:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def get(self, url: str, **_kwargs: Any) -> _BatchPollResponse:
        self.urls.append(url)
        if not self._responses:
            raise AssertionError("unexpected provider GET")
        return self._responses.pop(0)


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
            "body": {"choices": [{"message": {"content": '```json\n{"score": 0.8, "label": "positive"}\n```'}}]},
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
    async def _aretrieve_batch(**kwargs: Any):
        assert kwargs["api_key"] == "captured-key"
        return SimpleNamespace(
            status="completed",
            output_file_id="file-success",
            error_file_id="file-error",
            request_counts={"completed": 1, "failed": 1, "total": 2},
            usage={"total_tokens": 12},
        )

    async def _afile_content(*, file_id: str, **kwargs: Any) -> str:
        assert kwargs["api_key"] == "captured-key"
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
        credential_params={"api_key": "captured-key"},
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
    ("provider_status", "expected_type"),
    [
        pytest.param("failed", ProviderBatchFailed, id="failed"),
        pytest.param("cancelled", ProviderBatchCancelled, id="cancelled"),
    ],
)
async def test_litellm_terminal_failure_fetches_partial_billable_results(
    monkeypatch: pytest.MonkeyPatch,
    provider_status: str,
    expected_type: type[ProviderBatchFailed] | type[ProviderBatchCancelled],
) -> None:
    monkeypatch.setattr(
        provider_batches.litellm,
        "aretrieve_batch",
        AsyncMock(
            return_value=SimpleNamespace(
                status=provider_status,
                output_file_id="file-partial",
                error_file_id=None,
                request_counts={"completed": 1, "failed": 1, "total": 2},
                usage=None,
                metadata={},
            )
        ),
    )
    file_content = AsyncMock(
        return_value=json.dumps(
            {
                "custom_id": "item_0",
                "response": {
                    "status_code": 200,
                    "body": {
                        "choices": [{"message": {"content": "positive"}}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                    },
                },
            }
        )
    )
    monkeypatch.setattr(provider_batches.litellm, "afile_content", file_content)

    result = await provider_batches._poll_litellm_batch(
        request=_request(),
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-1",
        },
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, expected_type)
    assert result.item_results[0]["usage"] == {"prompt_tokens": 2, "completion_tokens": 1}
    assert result.billable_results_complete is True
    file_content.assert_awaited_once()


async def test_litellm_submission_maps_authoritative_bad_request_to_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejection = provider_batches.litellm.BadRequestError(
        message="invalid batch payload",
        model="openai/gpt-4.1-mini",
        llm_provider="openai",
    )
    monkeypatch.setattr(provider_batches.litellm, "acreate_file", AsyncMock(side_effect=rejection))

    with pytest.raises(provider_batches.ProviderBatchNotAcceptedError, match="invalid batch payload"):
        request = _request(model="openai/gpt-4.1-mini")
        items, response_format = provider_batches.build_provider_batch_work_items(request)
        await provider_batches._submit_litellm_batch(
            provider="openai",
            job_id="job-1",
            request=request,
            work_items=items,
            response_format=response_format,
            credential_params={"api_key": "captured-openai-key"},
        )


def _anthropic_custom_id(job_id: str, index: int) -> str:
    token = base64.urlsafe_b64encode(hashlib.sha256(job_id.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    return f"af_{token}_{index}"


async def test_anthropic_submission_uses_deterministic_job_bound_custom_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payloads: list[dict[str, Any]] = []

    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, _url: str, **kwargs: Any) -> _BatchPollResponse:
            captured_payloads.append(kwargs["json"])
            return _BatchPollResponse({"id": "msgbatch_1", "processing_status": "in_progress"})

    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: _Client())
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    }
    request = _request(
        model="anthropic/claude-sonnet-4-6",
        response_format={"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}},
    )
    submitted = await provider_batches.submit_provider_batch(
        job_id="job-1", request=request, credential_params={"api_key": "anthropic-key"}
    )
    metadata = submitted.provider_metadata
    item = captured_payloads[0]["requests"][0]
    assert item["custom_id"] == _anthropic_custom_id("job-1", 0)
    assert item["params"]["output_config"]["format"] == {"type": "json_schema", "schema": schema}
    assert "stream" not in item["params"]
    assert metadata["provider_job_name"] == "job-1"
    assert metadata["custom_id_schema"] == "agentflow_job_v1"


async def test_malformed_anthropic_batch_schema_is_refused_before_dispatch(monkeypatch):
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    transport = AsyncMock()
    monkeypatch.setattr(provider_batches, "create_http_client", transport)
    request = _request(model="anthropic/claude-sonnet-4-6", response_format={"type": "json_schema"})
    with pytest.raises(ProviderRequestNotSent):
        await provider_batches.submit_provider_batch(
            job_id="job-1", request=request, credential_params={"api_key": "fixture-key"}
        )
    transport.assert_not_called()


@pytest.mark.parametrize(
    ("status_code", "expected_error"),
    [
        pytest.param(422, "ProviderBatchNotAcceptedError", id="authoritative-422"),
        pytest.param(500, "HTTPStatusError", id="ambiguous-500"),
    ],
)
async def test_native_submission_classifies_only_authoritative_rejections(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected_error: str,
) -> None:
    request_message = httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches")
    response = httpx.Response(status_code, request=request_message, json={"error": {"message": "rejected"}})

    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, _url: str, **_kwargs: Any) -> httpx.Response:
            return response

    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: _Client())
    request = _request(model="anthropic/claude-sonnet-4-6")
    work_items, _ = provider_batches.build_provider_batch_work_items(request)
    error_type = (
        provider_batches.ProviderBatchNotAcceptedError
        if expected_error == "ProviderBatchNotAcceptedError"
        else httpx.HTTPStatusError
    )

    with pytest.raises(error_type):
        await provider_batches._submit_anthropic_batch(
            job_id="job-1",
            request=request,
            work_items=work_items,
            response_format=None,
            api_key="anthropic-key",
        )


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
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == provider_status
    assert getattr(result, "error", None) == expected_error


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

    monkeypatch.setattr(provider_batches, "create_http_client", _Client)
    request = _request(model="xai/grok-4-1-fast-reasoning", operation="sentiment")
    work_items, response_format = provider_batches.build_provider_batch_work_items(request)

    metadata = await provider_batches._submit_xai_batch(
        job_id="job-1",
        request=request,
        work_items=work_items,
        response_format=response_format,
        api_key="xai-key",
    )

    assert metadata == {
        "provider": "xai",
        "model": "xai/grok-4-1-fast-reasoning",
        "provider_batch_id": "batch-1",
        "input_file_id": "file-1",
        "provider_status": "submitted",
    }
    upload_call, create_call = calls
    assert upload_call["headers"]["Authorization"] == "Bearer xai-key"
    assert create_call["headers"]["Authorization"] == "Bearer xai-key"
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

        async def get(self, url: str, **_kwargs: Any) -> _Response:
            if url.endswith("/results"):
                raise AssertionError("missing num_pending must not trigger result fetching")
            return _Response()

    monkeypatch.setattr(provider_batches, "create_http_client", _Client)

    result = await provider_batches._poll_xai_batch(
        request=_request(model="xai/grok-4-1-fast-reasoning", operation="sentiment"),
        provider_metadata={"model": "xai/grok-4-1-fast-reasoning", "provider_batch_id": "batch-1"},
        credential_params={"api_key": "captured-key"},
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
    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: client)

    result = await provider_batches._poll_anthropic_batch(
        request=_request(model="anthropic/claude-sonnet-4-6"),
        provider_metadata={
            "model": "anthropic/claude-sonnet-4-6",
            "provider_batch_id": "batch-1",
        },
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == processing_status
    assert not responses


async def test_anthropic_recovery_proves_exact_job_bound_result_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_id = _anthropic_custom_id("job-1", 0)
    responses = [
        _BatchPollResponse(
            {
                "processing_status": "ended",
                "request_counts": {
                    "processing": 0,
                    "succeeded": 1,
                    "errored": 0,
                    "canceled": 0,
                    "expired": 0,
                },
            }
        ),
        _BatchPollResponse(
            {},
            text=json.dumps(
                {
                    "custom_id": custom_id,
                    "result": {
                        "type": "succeeded",
                        "message": {"content": [{"type": "text", "text": "positive"}]},
                    },
                }
            ),
        ),
    ]
    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: _BatchPollClient(responses))

    result = await provider_batches._poll_anthropic_batch(
        request=_request(model="anthropic/claude-sonnet-4-6"),
        provider_metadata={
            "model": "anthropic/claude-sonnet-4-6",
            "provider_batch_id": "msgbatch_1",
            "provider_job_name": "job-1",
            "custom_id_schema": "agentflow_job_v1",
            "item_count": 1,
        },
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, ProviderBatchCompleted)
    assert result.provider_metadata["provider_correlation_id"] == "job-1"
    assert result.item_results[0]["index"] == 0


async def test_anthropic_recovery_rejects_results_bound_to_another_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _BatchPollResponse(
            {
                "processing_status": "ended",
                "request_counts": {"processing": 0, "succeeded": 1, "errored": 0},
            }
        ),
        _BatchPollResponse(
            {},
            text=json.dumps(
                {
                    "custom_id": _anthropic_custom_id("job-2", 0),
                    "result": {
                        "type": "succeeded",
                        "message": {"content": [{"type": "text", "text": "wrong batch"}]},
                    },
                }
            ),
        ),
    ]
    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: _BatchPollClient(responses))

    with pytest.raises(ProviderBatchError, match="does not match AgentFlow job"):
        await provider_batches._poll_anthropic_batch(
            request=_request(model="anthropic/claude-sonnet-4-6"),
            provider_metadata={
                "model": "anthropic/claude-sonnet-4-6",
                "provider_batch_id": "msgbatch_1",
                "provider_job_name": "job-1",
                "custom_id_schema": "agentflow_job_v1",
                "item_count": 1,
            },
            credential_params={"api_key": "captured-key"},
        )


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
    results_page = {
        "results": [
            {
                "custom_id": "item_0",
                "batch_result": {
                    "response": {"chat_get_completion": {"choices": [{"message": {"content": "positive"}}]}}
                },
            }
        ]
    }
    client = _BatchPollClient([_BatchPollResponse(payload), _BatchPollResponse(results_page)])
    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: client)
    results_url = "https://api.x.ai/v1/batches/batch-1/results"

    result = await provider_batches._poll_xai_batch(
        request=_request(model="xai/grok-4-1-fast-reasoning"),
        provider_metadata={"model": "xai/grok-4-1-fast-reasoning", "provider_batch_id": "batch-1"},
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == expected_provider_status
    assert getattr(result, "error", None) == expected_error
    if isinstance(result, ProviderBatchPending):
        assert results_url not in client.urls
    else:
        assert client.urls.count(results_url) == 1
        assert result.item_results[0]["success"] is True
        assert result.billable_results_complete is True


@pytest.mark.parametrize(
    ("provider_status", "response_payload", "expected_type", "expected_status", "expected_error"),
    [
        pytest.param("JOB_STATE_PENDING", None, ProviderBatchPending, "pending", None, id="pending"),
        pytest.param(
            "JOB_STATE_FAILED",
            {
                "inlinedResponses": [
                    {
                        "response": {
                            "candidates": [{"content": {"parts": [{"text": "partial"}]}}],
                            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1},
                        }
                    }
                ]
            },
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
            {
                "inlinedResponses": [
                    {
                        "response": {
                            "candidates": [{"content": {"parts": [{"text": "partial"}]}}],
                            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1},
                        }
                    }
                ]
            },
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
                            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1},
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
    monkeypatch.setattr(provider_batches, "create_http_client", lambda *_args, **_kwargs: client)

    result = await provider_batches._poll_gemini_batch(
        request=_request(model="google/gemini-3.5-flash-lite"),
        provider_metadata={"model": "google/gemini-3.5-flash-lite", "provider_batch_id": "operations/batch-1"},
        credential_params={"api_key": "captured-key"},
    )

    assert isinstance(result, expected_type)
    assert result.status == expected_status
    assert result.provider_metadata["provider_status"] == provider_status
    assert getattr(result, "error", None) == expected_error
    if response_payload is not None:
        assert result.item_results[0]["usage"] == {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3}
        assert result.billable_results_complete is True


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
                    "model": "claude-sonnet-4-6",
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
            "provider_model": "claude-sonnet-4-6",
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


async def test_gemini_text_extraction_handles_missing_candidate_content() -> None:
    assert provider_batches._extract_gemini_text({"candidates": [{}]}) == ""
    assert provider_batches._extract_gemini_text({"candidates": [{"content": None}]}) == ""


async def test_production_provider_batch_rejects_tenantless_dispatch_before_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.llm import litellm_service

    mark_processing = AsyncMock()
    monkeypatch.setattr(processor, "mark_processing", mark_processing)
    submit = AsyncMock()
    monkeypatch.setattr(processor, "submit_provider_batch", submit)

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="requires a tenant_id"):
        await processor.process_provider_batch_submission(
            job_id="job-tenantless",
            request_payload={"operation": "sentiment"},
            tenant_id=None,
            user_id=_BATCH_OWNER_ID,
        )

    mark_processing.assert_not_awaited()
    submit.assert_not_awaited()


_SUBMISSION_PAYLOAD = {
    "execution_mode": "provider_batch",
    "operation": "sentiment",
    "model": "openai/gpt-4.1-mini",
    "model_policy_overlay": None,
    "budget_context": _TEST_BUDGET_CONTEXT,
    "runtime_scope_snapshot": None,
}


@pytest.fixture
def submission_flow(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub the job store and provider edges around the real submission ordering."""
    ownership = make_batch_job_ownership("job-1")
    flow = SimpleNamespace(
        ownership=ownership,
        attempt=_test_dispatch_attempt("job-1", "tenant-a"),
        admit=AsyncMock(),
        checkpoint=AsyncMock(return_value=True),
        submit=AsyncMock(
            return_value=ProviderBatchSubmission(
                provider_metadata={
                    "provider": "openai",
                    "model": "openai/gpt-4.1-mini",
                    "provider_batch_id": "batch-1",
                }
            )
        ),
        mark_submitted=AsyncMock(return_value=True),
        mark_failed=AsyncMock(return_value=True),
        record_failure=AsyncMock(return_value=True),
        deliver_webhook=AsyncMock(),
        cancel=AsyncMock(),
    )
    flow.admit.return_value = flow.attempt
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(
        processor,
        "get_pending_items",
        AsyncMock(
            return_value=[
                PendingJobItem(index=0, data={"id": "email-1", "content": "first"}),
                PendingJobItem(index=1, data={"id": "email-2", "content": "second"}),
            ]
        ),
    )
    monkeypatch.setattr(processor, "resolved_provider_batch_request", AsyncMock(side_effect=lambda request, _: request))
    # The job's stored funding and scope snapshots are what admission restores for the owner.
    monkeypatch.setattr(
        processor,
        "get_status",
        AsyncMock(
            return_value={
                "id": "job-1",
                "metadata": {
                    "tenant_id": "tenant-a",
                    "budget_context": _TEST_BUDGET_CONTEXT,
                    "runtime_scope_snapshot": None,
                },
            }
        ),
    )
    monkeypatch.setattr(processor, "arm_provider_dispatch_accounting", flow.admit)
    monkeypatch.setattr(processor, "checkpoint_provider_batch_submission_intent", flow.checkpoint)
    monkeypatch.setattr(processor, "submit_provider_batch", flow.submit)
    monkeypatch.setattr(processor, "mark_provider_batch_submitted", flow.mark_submitted)
    monkeypatch.setattr(processor, "mark_failed", flow.mark_failed)
    monkeypatch.setattr(processor, "record_provider_attempt_failure", flow.record_failure)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", flow.deliver_webhook)
    monkeypatch.setattr(processor, "cancel_provider_batch", flow.cancel)
    return flow


async def _submit_job_1(payload: dict[str, Any] | None = None) -> None:
    await processor.process_provider_batch_submission(
        "job-1",
        payload or _SUBMISSION_PAYLOAD,
        "tenant-a",
        _BATCH_OWNER_ID,
    )


async def test_provider_submission_admits_checkpoints_then_sends_with_the_captured_credential(
    submission_flow: SimpleNamespace,
) -> None:
    order: list[str] = []
    admitted_principals: list[str | None] = []

    def _admit(**_kwargs: Any) -> ProviderDispatchAttempt:
        order.append("admit")
        principal = current_auth_principal.get()
        admitted_principals.append(principal.user_id if principal is not None else None)
        return submission_flow.attempt

    submission_flow.admit.side_effect = _admit
    submission_flow.checkpoint.side_effect = lambda *_args, **_kwargs: order.append("checkpoint") or True
    submission_flow.submit.side_effect = lambda **_kwargs: (
        order.append("send")
        or ProviderBatchSubmission(
            provider_metadata={"provider": "openai", "model": "openai/gpt-4.1-mini", "provider_batch_id": "batch-1"}
        )
    )

    await _submit_job_1()

    assert order == ["admit", "checkpoint", "send"]
    admit_kwargs = submission_flow.admit.await_args.kwargs
    # The job is admitted as its owner, once, with the captured charge plan and both pending items.
    assert admitted_principals == [_BATCH_OWNER_ID]
    assert admit_kwargs["charge_plan"].credential_version_id == "credential-version-test"
    first_item, second_item = admit_kwargs["request_params"]["items"]
    assert "first" in json.dumps(first_item) and "second" in json.dumps(second_item)
    checkpoint_kwargs = submission_flow.checkpoint.await_args.kwargs
    assert checkpoint_kwargs["execution_charge_plan"]["schema"] == "agentflow.provider_charge_plan.v1"
    assert checkpoint_kwargs["execution_charge_plan"]["credential_version_id"] == "credential-version-test"
    assert checkpoint_kwargs["dispatch_attempt"] == {
        "attempt_id": submission_flow.attempt.attempt_id,
        "usage_event_key": submission_flow.attempt.usage_event_key,
    }
    submit_kwargs = submission_flow.submit.await_args.kwargs
    assert submit_kwargs["credential_params"] is _TEST_CREDENTIALS.params
    assert [item.id for item in submit_kwargs["request"].items] == ["email-1", "email-2"]
    submission_flow.record_failure.assert_not_awaited()
    submission_flow.mark_failed.assert_not_awaited()


async def test_provider_submission_without_an_owner_fails_before_admission(
    submission_flow: SimpleNamespace,
) -> None:
    await processor.process_provider_batch_submission("job-1", _SUBMISSION_PAYLOAD, "tenant-a", None)

    submission_flow.admit.assert_not_awaited()
    submission_flow.submit.assert_not_awaited()
    submission_flow.mark_failed.assert_awaited_once()
    assert "user_id" in submission_flow.mark_failed.await_args.args[1]


async def test_provider_submission_budget_denial_fails_the_job_without_any_send(
    submission_flow: SimpleNamespace,
) -> None:
    from agentflow_core.budget.errors import BudgetLimitReached

    submission_flow.admit.side_effect = BudgetLimitReached()

    await _submit_job_1()

    submission_flow.checkpoint.assert_not_awaited()
    submission_flow.submit.assert_not_awaited()
    submission_flow.record_failure.assert_not_awaited()
    submission_flow.mark_failed.assert_awaited_once()
    assert submission_flow.deliver_webhook.await_args.kwargs["status"] == "failed"


async def test_provider_submission_releases_its_admission_when_the_checkpoint_loses_the_claim(
    submission_flow: SimpleNamespace,
) -> None:
    submission_flow.checkpoint.return_value = False

    await _submit_job_1()

    submission_flow.submit.assert_not_awaited()
    failure = submission_flow.record_failure.await_args.kwargs
    assert failure["provider_dispatch_attempt"] is submission_flow.attempt
    assert failure["usage_event_key"] == submission_flow.attempt.usage_event_key
    assert failure["provider_started"] is False
    assert failure["no_spend_proven"] is True
    assert failure["operation"] == "provider_batch"


async def test_provider_submission_releases_its_admission_when_preparation_fails_before_send(
    submission_flow: SimpleNamespace,
) -> None:
    submission_flow.checkpoint.side_effect = RuntimeError("database unavailable")

    await _submit_job_1()

    submission_flow.submit.assert_not_awaited()
    failure = submission_flow.record_failure.await_args.kwargs
    assert failure["provider_started"] is False
    assert failure["error_type"] == "RuntimeError"
    submission_flow.mark_failed.assert_awaited_once_with(submission_flow.ownership, "database unavailable")


async def test_provider_submission_terminalizes_claim_when_preprocessing_fails(
    submission_flow: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(processor, "get_pending_items", AsyncMock(side_effect=RuntimeError("database unavailable")))

    await _submit_job_1({**_SUBMISSION_PAYLOAD, "model_policy_overlay": None})

    submission_flow.admit.assert_not_awaited()
    submission_flow.record_failure.assert_not_awaited()
    submission_flow.mark_failed.assert_awaited_once_with(submission_flow.ownership, "database unavailable")


async def test_provider_submission_timeout_keeps_the_admitted_hold_for_ambiguity_recovery(
    submission_flow: SimpleNamespace,
) -> None:
    submission_flow.submit.side_effect = TimeoutError("response lost")

    await _submit_job_1()

    submission_flow.record_failure.assert_not_awaited()
    submission_flow.mark_failed.assert_not_awaited()
    submission_flow.deliver_webhook.assert_not_awaited()


async def test_provider_submission_authoritative_rejection_proves_no_spend_and_terminalizes_claim(
    submission_flow: SimpleNamespace,
) -> None:
    submission_flow.submit.side_effect = provider_batches.ProviderBatchNotAcceptedError(
        "provider rejected batch payload"
    )

    await _submit_job_1()

    failure = submission_flow.record_failure.await_args.kwargs
    assert failure["provider_dispatch_attempt"] is submission_flow.attempt
    assert failure["provider_started"] is True
    assert failure["no_spend_proven"] is True
    assert failure["error_type"] == "ProviderBatchNotAcceptedError"
    submission_flow.mark_failed.assert_awaited_once_with(submission_flow.ownership, "provider rejected batch payload")
    assert submission_flow.deliver_webhook.await_args.kwargs["status"] == "failed"


async def test_vertex_provider_job_fails_before_admission(submission_flow: SimpleNamespace) -> None:
    await _submit_job_1({**_SUBMISSION_PAYLOAD, "model": "vertex_ai/gemini-3.5-flash-lite"})

    submission_flow.admit.assert_not_awaited()
    submission_flow.checkpoint.assert_not_awaited()
    submission_flow.submit.assert_not_awaited()
    assert "not supported" in submission_flow.mark_failed.await_args.args[1]
    submission_flow.deliver_webhook.assert_awaited_once()


async def test_provider_submission_handoff_failure_cancels_known_provider_job(
    submission_flow: SimpleNamespace,
) -> None:
    submission_flow.mark_submitted.side_effect = RuntimeError("database unavailable")

    await _submit_job_1()

    submission_flow.cancel.assert_awaited_once_with(
        provider_metadata=submission_flow.submit.return_value.provider_metadata,
        credential_params=_TEST_CREDENTIALS.params,
    )
    submission_flow.record_failure.assert_not_awaited()
    submission_flow.mark_failed.assert_not_awaited()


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
                billable_results_complete=True,
            ),
            "failed",
            id="failed",
        ),
        pytest.param(
            ProviderBatchCancelled(
                provider_metadata={"provider_status": "cancelled"},
                item_results=[{"index": 0, "success": False, "result": None, "error": "cancelled"}],
                error="Provider batch was cancelled",
                billable_results_complete=True,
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
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", complete_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail_poll)
    monkeypatch.setattr(processor, "cancel_provider_batch_poll", cancel_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", verify_ownership)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", deliver_webhook)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-4.1-mini",
        },
        metadata={
            "runtime_scope_snapshot": None,
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
                "item_count": 1,
            },
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    if expected_terminal_status is not None:
        record_usage.assert_awaited_once()
        verify_ownership.assert_awaited_once_with(ownership)
        # Failed and cancelled batches with no item usage are accounted as a provider-proven zero charge.
        assert (record_usage.await_args.kwargs["pricing_basis"]["cost_source"] == "provider_zero_charge_proof") is (
            expected_terminal_status in {"failed", "cancelled"}
        )
    if expected_terminal_status == "completed":
        complete_poll.assert_awaited_once_with(ownership, poll_result.provider_metadata, poll_result.item_results)
    else:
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


async def test_completed_legacy_provider_batch_is_accounted_then_terminally_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("legacy-provider-job")
    result = ProviderBatchCompleted(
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
    )
    record_usage = AsyncMock()
    release_poll = AsyncMock(return_value=True)
    complete_poll = AsyncMock(return_value=True)
    fail_poll = AsyncMock(return_value=True)
    deliver_webhook = AsyncMock()
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(return_value=result))
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", complete_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", deliver_webhook)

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
                "provider_batch_id": "batch-legacy",
                "item_count": 1,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    record_usage.assert_awaited_once()
    fail_poll.assert_awaited_once_with(
        ownership,
        "Legacy provider batch has no runtime scope snapshot and cannot safely deliver results",
        result.provider_metadata,
        result.item_results,
    )
    complete_poll.assert_not_awaited()
    deliver_webhook.assert_awaited_once()
    assert deliver_webhook.await_args.kwargs["status"] == "failed"


async def test_failed_provider_batch_without_spend_evidence_stays_submitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("job-no-spend-evidence")
    release = AsyncMock(return_value=True)
    fail = AsyncMock()
    monkeypatch.setattr(
        processor,
        "poll_provider_batch",
        AsyncMock(
            return_value=ProviderBatchFailed(
                provider_metadata={"provider_status": "failed"},
                item_results=[],
                error="Provider batch failed",
            )
        ),
    )
    monkeypatch.setattr(processor, "release_provider_poll_lease", release)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", AsyncMock())

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={"execution_mode": "provider_batch", "model": "openai/gpt-4.1-mini"},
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

    release.assert_awaited_once()
    assert release.await_args.args[1]["provider_status"] == "failed"
    fail.assert_not_awaited()


async def test_failed_provider_batch_accounts_partial_success_before_terminalizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("job-partial-spend")
    item_results = [
        {
            "index": 0,
            "success": True,
            "result": "partial",
            "error": None,
            "usage": {"input_tokens": 2, "output_tokens": 1},
        },
        {"index": 2, "success": False, "result": None, "error": "provider rejected item"},
    ]
    record = AsyncMock()
    fail = AsyncMock(return_value=True)
    monkeypatch.setattr(
        processor,
        "poll_provider_batch",
        AsyncMock(
            return_value=ProviderBatchFailed(
                provider_metadata={"provider_status": "failed"},
                item_results=item_results,
                error="Provider batch failed",
                billable_results_complete=True,
            )
        ),
    )
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", AsyncMock())

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={"execution_mode": "provider_batch", "model": "openai/gpt-4.1-mini"},
        metadata={
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
                "item_count": 3,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    record.assert_awaited_once()
    # The one successful item's usage is billed even though the batch failed.
    assert (record.await_args.kwargs["input_tokens"], record.await_args.kwargs["output_tokens"]) == (2, 1)
    assert record.await_args.kwargs["metadata"]["item_count"] == 3
    assert record.await_args.kwargs["success"] is False
    fail.assert_awaited_once_with(
        ownership,
        "Provider batch failed",
        {"provider_status": "failed"},
        item_results,
    )


async def test_terminal_failures_without_complete_billable_results_cannot_prove_zero_charge() -> None:
    with pytest.raises(ProviderBatchError, match="no complete provider billable-results evidence"):
        await processor._record_terminal_provider_batch_spend(
            job_id="job-missing-item-count",
            request=_request(),
            tenant_id="tenant-a",
            owner_user_id=_BATCH_OWNER_ID,
            provider_metadata={
                "provider": "openai",
                "model": "openai/gpt-4.1-mini",
                "provider_batch_id": "batch-1",
                "provider_status": "failed",
                "item_count": 1,
            },
            item_results=[{"index": 0, "success": False, "result": None, "error": "failed"}],
            billable_results_complete=False,
            job_created_at=None,
            success=False,
        )


async def test_completed_provider_batch_accounting_failure_releases_lease_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("job-1")
    result = ProviderBatchCompleted(
        provider_metadata={"provider_status": "completed"},
        item_results=[
            {
                "index": 0,
                "success": True,
                "result": {"score": 1},
                "error": None,
                "usage": {"input_tokens": 2, "output_tokens": 1},
            }
        ],
    )
    release = AsyncMock(return_value=True)
    complete = AsyncMock()
    fail = AsyncMock()
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(return_value=result))
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(
        usage_recording,
        "record_llm_usage_event",
        AsyncMock(side_effect=RuntimeError("tenant database unavailable")),
    )
    monkeypatch.setattr(processor, "release_provider_poll_lease", release)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", complete)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={"execution_mode": "provider_batch", "model": "openai/gpt-4.1-mini"},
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

    release.assert_awaited_once()
    assert release.await_args.args[1]["provider_status"] == "completed"
    complete.assert_not_awaited()
    fail.assert_not_awaited()


async def test_failed_xai_batch_records_exact_receipt_before_terminalizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("job-1")
    result = ProviderBatchFailed(
        provider_metadata={
            "provider_status": "failed",
            "cost_breakdown": {"total_cost_usd_ticks": 1_250_000},
        },
        item_results=[],
        error="Provider batch failed",
    )
    record = AsyncMock()
    fail = AsyncMock(return_value=True)
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(return_value=result))
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", AsyncMock())

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={"execution_mode": "provider_batch", "model": "xai/grok-4-1-fast-reasoning"},
        metadata={
            "provider_batch": {
                "provider": "xai",
                "model": "xai/grok-4-1-fast-reasoning",
                "provider_batch_id": "batch-1",
                "item_count": 1,
            }
        },
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
    )

    record.assert_awaited_once()
    assert record.await_args.kwargs["success"] is False
    fail.assert_awaited_once()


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
    with pytest.raises(job_claim.BatchJobClaimLost, match="Provider poll claim lost"):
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
    release_poll = AsyncMock(return_value=True)
    fail_poll = AsyncMock()
    deliver_webhook = AsyncMock()
    monkeypatch.setattr(processor, "poll_provider_batch", AsyncMock(side_effect=poll_error))
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail_poll)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", deliver_webhook)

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

    release_poll.assert_awaited_once_with(ownership)
    fail_poll.assert_not_awaited()
    deliver_webhook.assert_not_awaited()


async def test_completed_provider_poll_rejects_incomplete_results(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = make_provider_poll_ownership("job-1")
    release_poll = AsyncMock(return_value=True)

    async def _poll_provider_batch(**_kwargs: Any) -> ProviderBatchPollResult:
        return ProviderBatchCompleted(
            provider_metadata={},
            item_results=[{"index": 0, "success": True, "result": {"score": 0.8}, "error": None}],
        )

    async def _complete_provider_batch_poll(*_args: Any) -> bool:
        raise AssertionError("incomplete provider results must not complete the job")

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", _complete_provider_batch_poll)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", AsyncMock())
    monkeypatch.setattr(processor, "release_provider_poll_lease", release_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", AsyncMock())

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

    release_poll.assert_awaited_once_with(ownership)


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
                    "provider_model": "gpt-5.4-mini",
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

    async def _fake_deliver_batch_webhook(**_kwargs: Any) -> None:
        return None

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "complete_provider_batch_poll", _complete_provider_batch_poll)
    monkeypatch.setattr(processor, "verify_provider_poll_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", _fake_deliver_batch_webhook)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    await processor.poll_submitted_provider_batch_job(
        ownership=ownership,
        request_payload={
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-5.4",
        },
        metadata={
            "runtime_scope_snapshot": None,
            "provider_batch": {
                "provider": "openai",
                "model": "openai/gpt-5.4-mini",
                "provider_batch_id": "batch-1",
                "item_count": 1,
            },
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
    assert usage["total_cost_usd"] == Decimal("0.00300")
    assert usage["pricing_basis"]["service_tier"] == "batch"
    assert usage["pricing_basis"]["pricing_source"] == "provider_rate_card"
    assert usage["pricing_basis"]["batch_provider_models"] == ["openai/gpt-5.4-mini"]
    assert usage["pricing_basis"]["batch_provider_reported_models"] == ["gpt-5.4-mini"]
    assert usage["requested_model_name"] == "openai/gpt-5.4"
    assert usage["resolved_model_name"] == "openai/gpt-5.4-mini"
    assert usage["served_model_name"] == "openai/gpt-5.4-mini"
    assert usage["rate_card_id"] == usage["execution_charge"].source_reference
    assert usage["metadata"]["operation"] == "provider_batch"
    assert usage["metadata"]["batch_job_id"] == "job-1"


async def test_xai_provider_batch_usage_uses_provider_reported_cost_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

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
    assert usage["total_cost_usd"] == Decimal("0.0042")
    assert usage["pricing_basis"]["service_tier"] == "batch"
    assert usage["pricing_basis"]["service_tier_pricing"] == "provider_reported"
    assert usage["pricing_basis"]["provider_reported_cost_source"] == "usage.cost_in_usd_ticks"
    assert all(
        usage[field] == Decimal(0)
        for field in ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd")
    )
    assert usage["execution_charge"].source == "provider_receipt"
    assert usage["rate_card_id"] is None
    assert usage["metadata"]["operation"] == "provider_batch"


async def test_provider_terminal_results_persist_explicit_zero_charge_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    await processor._record_provider_batch_usage_event(
        job_id="job-zero-charge",
        request=_request(),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={
            "provider": "openai",
            "model": "openai/gpt-4.1-mini",
            "provider_batch_id": "batch-1",
            "provider_status": "failed",
            "item_count": 1,
        },
        item_results=[{"index": 0, "success": False, "result": None, "error": "failed"}],
        success=False,
        provider_backed_zero_charge=True,
    )

    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["total_cost_usd"] == Decimal(0)
    assert usage["execution_charge"].source == "provider_receipt"
    assert usage["rate_card_id"] is None
    assert usage["pricing_basis"]["cost_source"] == "provider_zero_charge_proof"
    assert usage["metadata"]["usage_source"] == "provider_terminal_results"
    assert usage["metadata"]["operation"] == "provider_batch"


async def test_xai_provider_batch_sums_complete_item_receipts_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    await processor._record_provider_batch_usage_event(
        job_id="job-1",
        request=_request(model="xai/grok-4", operation="sentiment"),
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        provider_metadata={"provider": "xai", "model": "xai/grok-4"},
        item_results=[
            {
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "cost_in_usd_ticks": 1,
                }
            },
            {
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 3,
                    "cost_in_usd_ticks": 2,
                }
            },
        ],
    )

    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["input_tokens"] == 3
    assert usage["output_tokens"] == 4
    assert usage["total_cost_usd"] == Decimal("0.0000000003")


async def test_xai_provider_batch_rejects_partial_item_receipts(monkeypatch: pytest.MonkeyPatch) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(
        ProviderBatchError,
        match="usage item 1 has missing or invalid cost_in_usd_ticks",
    ):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={"provider": "xai", "model": "xai/grok-4"},
            item_results=[
                {
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "cost_in_usd_ticks": 1,
                    }
                },
                {"usage": {"prompt_tokens": 1, "completion_tokens": 1}},
            ],
        )

    record_usage.assert_not_awaited()


async def test_xai_provider_batch_rejects_malformed_item_receipt(monkeypatch: pytest.MonkeyPatch) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(
        ProviderBatchError,
        match="usage item 0 has missing or invalid cost_in_usd_ticks",
    ):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={"provider": "xai", "model": "xai/grok-4"},
            item_results=[
                {
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "cost_in_usd_ticks": "1",
                    }
                }
            ],
        )

    record_usage.assert_not_awaited()


async def test_xai_provider_batch_requires_receipt_for_zero_token_usage(monkeypatch: pytest.MonkeyPatch) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(
        ProviderBatchError,
        match="usage item 0 has missing or invalid cost_in_usd_ticks",
    ):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={"provider": "xai", "model": "xai/grok-4"},
            item_results=[{"usage": {"prompt_tokens": 0, "completion_tokens": 0}}],
        )

    record_usage.assert_not_awaited()


async def test_xai_provider_batch_rejects_completed_item_without_usage(monkeypatch: pytest.MonkeyPatch) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(
        ProviderBatchError,
        match="item 1 has no exact cost evidence",
    ):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={"provider": "xai", "model": "xai/grok-4"},
            item_results=[
                {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost_in_usd_ticks": 1}},
                {"success": True, "result": {"score": 0.8}},
            ],
        )

    record_usage.assert_not_awaited()


async def test_xai_provider_batch_rejects_failed_item_without_zero_cost_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(ProviderBatchError, match="item 1 has no exact cost evidence"):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={"provider": "xai", "model": "xai/grok-4"},
            item_results=[
                {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost_in_usd_ticks": 1}},
                {"success": False, "error": "provider rejected item"},
            ],
        )

    record_usage.assert_not_awaited()


async def test_xai_provider_batch_prefers_aggregate_receipt_over_item_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    await processor._record_provider_batch_usage_event(
        job_id="job-1",
        request=_request(model="xai/grok-4", operation="sentiment"),
        tenant_id="tenant-a",
        provider_metadata={
            "provider": "xai",
            "model": "xai/grok-4",
            "cost_breakdown": {"total_cost_usd_ticks": 9},
        },
        item_results=[
            {
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "cost_in_usd_ticks": 1,
                }
            },
            {
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "cost_in_usd_ticks": "malformed-but-ignored",
                }
            },
        ],
    )

    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["total_cost_usd"] == Decimal("0.0000000009")
    assert usage["pricing_basis"]["provider_reported_cost_source"] == "cost_breakdown.total_cost_usd_ticks"


async def test_xai_provider_batch_rejects_malformed_aggregate_receipt(monkeypatch: pytest.MonkeyPatch) -> None:

    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", record_usage)

    with pytest.raises(ProviderBatchError, match="invalid aggregate total_cost_usd_ticks"):
        await processor._record_provider_batch_usage_event(
            job_id="job-1",
            request=_request(model="xai/grok-4", operation="sentiment"),
            tenant_id="tenant-a",
            provider_metadata={
                "provider": "xai",
                "model": "xai/grok-4",
                "cost_breakdown": {"total_cost_usd_ticks": "9"},
            },
            item_results=[
                {
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "cost_in_usd_ticks": 1,
                    }
                }
            ],
        )

    record_usage.assert_not_awaited()


async def test_provider_batch_producer_emits_the_canonical_durable_usage_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
    from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload

    outcomes = capture_dispatch_finalization(monkeypatch)
    dimensions = {"long_context_tier": "standard", "service_tier": "batch"}
    rate_card = ProviderRateCard(
        rate_card_id="rate-card-openai-batch-v1",
        billing_scope_id="billing-scope-test",
        provider="openai",
        source="openai-pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1000),
                unit_price=rate,
                dimensions=dimensions,
            )
            for meter, rate in (
                ("input_tokens", Decimal("0.0005")),
                ("output_tokens", Decimal("0.002")),
                ("cached_input_tokens", Decimal("0.00005")),
                ("cache_write_input_tokens", Decimal("0.0005")),
            )
        ),
    )
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="openai",
        operation="chat_completion",
        effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
        request_dimensions={"service_tier": "batch"},
        rate_card=rate_card,
    )
    monkeypatch.setattr(processor, "deserialize_provider_charge_plan", lambda _metadata: charge_plan)
    attempt = ProviderDispatchAttempt(
        attempt_id=str(uuid.uuid4()),
        tenant_id="tenant-a",
        usage_event_key="provider_batch_usage_job-codec-parity:claim-1",
        price_snapshot=snapshot_provider_rate_card(
            rate_card=rate_card,
            model_name="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={"service_tier": "batch"},
            ceiling_usd=Decimal("1"),
            conservative=False,
        ),
        funding=AttemptFundingEvidence(
            tenant_id="tenant-a",
            captured_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
            context=None,
            user_id=_BATCH_OWNER_ID,
            principal_type="human",
        ),
    )

    async def _admitted_attempt(job_id: str, _metadata: dict[str, Any], *, tenant_id: str) -> ProviderDispatchAttempt:
        assert (job_id, tenant_id) == ("job-codec-parity", "tenant-a")
        return attempt

    monkeypatch.setattr(processor, "provider_batch_dispatch_attempt", _admitted_attempt)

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

    [outcome] = outcomes
    assert outcome.attempt is attempt
    usage_event = LlmUsageOutboxPayload.decode(outcome.payload)
    assert outcome.payload == usage_event.to_payload()
    assert usage_event.usage_event_key == attempt.usage_event_key
    # Every billed line is one of the rates the attempt froze at admission.
    assert usage_event.price_snapshot == attempt.price_snapshot
    assert all(attempt.price_snapshot.contains_charge_line(line) for line in usage_event.execution_charge.lines)
    assert usage_event.tenant_name == "tenant-a"
    assert usage_event.user_id == _BATCH_OWNER_ID
    assert usage_event.principal_type == "human"
    assert usage_event.pricing_basis["provider_batch"] is True
    assert usage_event.metadata["operation"] == "provider_batch"
    assert usage_event.execution_charge is not None
    assert usage_event.execution_charge.source_reference == rate_card.rate_card_id
    assert usage_event.rate_card_id == rate_card.rate_card_id


async def test_provider_batch_usage_fails_when_durable_usage_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _record_llm_usage_event(**_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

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
    from agentflow_core.llm.billing.provider_receipts import usd_from_xai_ticks

    assert usd_from_xai_ticks(42_000_000) == Decimal("0.0042")
    assert usd_from_xai_ticks("42000000") is None
    assert usd_from_xai_ticks(True) is None


async def test_provider_batch_extracts_openrouter_cache_write_tokens() -> None:
    assert provider_batch_pricing._batch_usage_tokens(
        {
            "prompt_tokens": 18,
            "completion_tokens": 3,
            "prompt_tokens_details": {"cached_tokens": 11, "cache_write_tokens": 7},
        }
    ) == {
        "input_tokens": 18,
        "output_tokens": 3,
        "cached_tokens": 11,
        "cache_write_tokens": 7,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "cache_write_ttl_breakdown_present": 0,
        "reasoning_tokens": 0,
    }


async def test_anthropic_provider_batch_prices_mixed_cache_write_ttls_separately() -> None:
    model = "anthropic/claude-sonnet-4-6"
    effective_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    dimensions = {"long_context_tier": "standard", "service_tier": "batch"}
    rate_card = ProviderRateCard(
        rate_card_id="anthropic-batch-mixed-cache-ttl-v1",
        billing_scope_id="billing-scope-test",
        provider="anthropic",
        source="anthropic-pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=effective_at,
        entries=(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="cache_write_input_tokens",
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal("0.000003"),
                dimensions={**dimensions, "cache_ttl": "5m"},
            ),
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="cache_write_input_tokens",
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal("0.000006"),
                dimensions={**dimensions, "cache_ttl": "1h"},
            ),
        ),
    )
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="anthropic",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=rate_card,
    )

    breakdown = provider_batch_pricing._provider_batch_rate_card_breakdown(
        charge_plan=charge_plan,
        requested_model=model,
        usage_items=[
            {
                "usage": {
                    "prompt_tokens": 1024,
                    "completion_tokens": 0,
                    "prompt_tokens_details": {
                        "cache_creation_tokens": 1024,
                        "cache_creation_token_details": {
                            "ephemeral_5m_input_tokens": 324,
                            "ephemeral_1h_input_tokens": 700,
                        },
                    },
                }
            }
        ],
    )

    charge = breakdown["execution_charge"]
    assert charge.source_reference == rate_card.rate_card_id
    assert [(line.quantity, line.unit_price, line.dimensions["cache_ttl"]) for line in charge.lines] == [
        (Decimal(324), Decimal("0.000003"), "5m"),
        (Decimal(700), Decimal("0.000006"), "1h"),
    ]
    assert breakdown["cache_write_cost_usd"] == Decimal("0.005172")
    assert breakdown["total_cost_usd"] == Decimal("0.005172")


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openai", "openai/catalog-only-batch-model"),
        ("google", "gemini/catalog-only-batch-model"),
    ],
)
async def test_provider_batch_rate_card_canonicalizes_catalog_only_bare_served_model(
    provider: str,
    model: str,
) -> None:
    charge_plan = _test_batch_charge_plan(provider, model)

    breakdown = provider_batch_pricing._provider_batch_rate_card_breakdown(
        charge_plan=charge_plan,
        requested_model=model,
        usage_items=[
            {
                "provider_model": "catalog-only-batch-model",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            }
        ],
    )

    assert breakdown["pricing_basis"]["batch_provider_models"] == [model]
    assert breakdown["pricing_basis"]["batch_provider_reported_models"] == ["catalog-only-batch-model"]
    assert breakdown["execution_charge"].total == Decimal("0.0015")


async def test_provider_batch_rate_card_rejects_unknown_served_variant() -> None:
    model = "openai/gpt-5.4-mini"
    charge_plan = _test_batch_charge_plan("openai", model)

    with pytest.raises(
        ProviderBatchError,
        match="returned unknown served model 'gpt-5.4-mini-unlisted' for provider 'openai'",
    ):
        provider_batch_pricing._provider_batch_rate_card_breakdown(
            charge_plan=charge_plan,
            requested_model=model,
            usage_items=[
                {
                    "provider_model": "gpt-5.4-mini-unlisted",
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                }
            ],
        )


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
        provider_batch_pricing._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cache_read_input_tokens": True,
            }
        )
    with pytest.raises(ValueError, match="reasoning_tokens"):
        provider_batch_pricing._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "completion_tokens_details": {"reasoning_tokens": False},
            }
        )


async def test_provider_batch_usage_rejects_malformed_detail_objects() -> None:
    with pytest.raises(ValueError, match="prompt_tokens_details"):
        provider_batch_pricing._batch_usage_tokens(
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "prompt_tokens_details": [],
            }
        )
    with pytest.raises(ValueError, match="completion_tokens_details"):
        provider_batch_pricing._batch_usage_tokens(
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

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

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
    assert {line.dimensions["long_context_tier"] for line in usage["execution_charge"].lines} == {"standard"}


@pytest.mark.parametrize(
    ("item_results", "expected_usage_source"),
    [
        ([], "missing"),
        ([{"usage": {"prompt_tokens": 0, "completion_tokens": 0}}], "item_results"),
    ],
    ids=["missing-usage", "zero-token-usage"],
)
async def test_xai_provider_batch_cost_without_billable_usage_persists_total_with_unavailable_components(
    monkeypatch: pytest.MonkeyPatch,
    item_results: list[dict[str, Any]],
    expected_usage_source: str,
) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    await processor._record_provider_batch_usage_event(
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
        item_results=item_results,
    )

    assert len(usage_calls) == 1
    usage = usage_calls[0]
    assert usage["total_cost_usd"] == Decimal("0.0042")
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert (
        sum(usage[field] for field in ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd"))
        == 0
    )
    assert usage["pricing_basis"]["provider_reported_cost_source"] == "cost_breakdown.total_cost_usd_ticks"
    assert usage["metadata"]["usage_source"] == expected_usage_source


async def test_provider_batch_usage_requires_billable_usage_details(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_calls: list[dict[str, Any]] = []

    async def _record_llm_usage_event(**kwargs: Any) -> bool:
        usage_calls.append(kwargs)
        return True

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", _record_llm_usage_event)

    with pytest.raises(ProviderBatchError, match="terminal state without billable usage details"):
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

    async def _fake_deliver_batch_webhook(**_kwargs: Any) -> None:
        raise AssertionError("invalid request payloads cannot deliver completion webhooks")

    monkeypatch.setattr(processor, "poll_provider_batch", _poll_provider_batch)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", _fail_provider_batch_poll)
    monkeypatch.setattr(webhooks, "deliver_batch_webhook", _fake_deliver_batch_webhook)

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
        provider_batches._validate_provider_item_results(
            "job-1",
            [
                {"index": 0, "success": True, "result": {}, "error": None},
                {"index": 0, "success": False, "result": None, "error": "failed"},
            ],
            expected_count=2,
        )


async def test_job_store_json_column_decoder_preserves_jsonb_scalar_strings() -> None:
    assert job_recovery._decode_json_column("plain summary") == "plain summary"
    assert job_recovery._decode_json_column('{"score": 0.8}') == {"score": 0.8}
    assert job_recovery._decode_json_column('["renewal", "risk"]') == ["renewal", "risk"]


_POLL_PAYLOAD = {"execution_mode": "provider_batch", "operation": "sentiment", "model": "openai/gpt-4.1-mini"}
_POLL_METADATA = {
    "provider_batch": {
        "provider": "openai",
        "model": "openai/gpt-4.1-mini",
        "provider_batch_id": "batch-1",
        "submission": {"agentflow_execution_charge_plan": {"credential_version_id": "credential-version-test"}},
    }
}


async def test_provider_poll_uses_the_credential_the_batch_was_admitted_with(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = AsyncMock(return_value={"api_key": "admitted-key"})
    poll = AsyncMock(return_value=ProviderBatchPending(provider_metadata={"provider_status": "in_progress"}))
    monkeypatch.setattr(processor, "captured_provider_batch_credentials", captured)
    monkeypatch.setattr(processor, "poll_provider_batch", poll)
    monkeypatch.setattr(processor, "release_provider_poll_lease", AsyncMock(return_value=True))

    await processor._poll_owned_provider_batch_job(
        ownership=make_provider_poll_ownership("job-1"),
        request_payload=_POLL_PAYLOAD,
        metadata=_POLL_METADATA,
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        job_created_at=None,
    )

    assert captured.await_args.kwargs == {
        "tenant_id": "tenant-a",
        "provider_metadata": _POLL_METADATA["provider_batch"],
    }
    assert poll.await_args.kwargs["credential_params"] == {"api_key": "admitted-key"}


async def test_provider_poll_with_a_rotated_credential_never_polls_and_keeps_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_provider_poll_ownership("job-1")
    poll = AsyncMock()
    release = AsyncMock(return_value=True)
    fail = AsyncMock()
    monkeypatch.setattr(
        processor,
        "captured_provider_batch_credentials",
        AsyncMock(side_effect=provider_batches.ProviderBatchCredentialUnavailableError("credential rotated")),
    )
    monkeypatch.setattr(processor, "poll_provider_batch", poll)
    monkeypatch.setattr(processor, "release_provider_poll_lease", release)
    monkeypatch.setattr(processor, "fail_provider_batch_poll", fail)

    assert await processor._poll_owned_provider_batch_job(
        ownership=ownership,
        request_payload=_POLL_PAYLOAD,
        metadata=_POLL_METADATA,
        tenant_id="tenant-a",
        owner_user_id=_BATCH_OWNER_ID,
        job_created_at=None,
    )

    poll.assert_not_awaited()
    fail.assert_not_awaited()
    release.assert_awaited_once_with(ownership)
