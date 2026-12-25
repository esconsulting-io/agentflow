"""Discounted provider Batch API lifecycle for AgentFlow completion batches."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Collection, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Any, Literal, TypeAlias

import httpx
import litellm
from litellm.exceptions import (
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)
from typing_extensions import TypeIs

from agentflow_core.batch.models import BATCH_MAX_TOKENS, CompletionRequest
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import get_canonical_model_id
from agentflow_core.llm.providers.anthropic import anthropic_request_body
from agentflow_core.llm.providers.chat import ChatRequest, with_json_object_instruction
from agentflow_core.llm.providers.errors import ProviderRequestError, ProviderRequestNotSent
from agentflow_core.llm.providers.litellm_transport import configure_transport
from agentflow_core.llm.task_executor import build_message_builder
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials, resolve_tenant_model
from agentflow_core.llm.utils import extract_provider, parse_batch_json_response
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.http_client import create_http_client

logger = get_logger()

PROVIDER_BATCH_EXECUTION_MODE = "provider_batch"
LitellmBatchProvider: TypeAlias = Literal["openai", "azure", "vertex_ai"]
LITELLM_BATCH_PROVIDERS: frozenset[LitellmBatchProvider] = frozenset({"openai", "azure", "vertex_ai"})
SUBMITTABLE_LITELLM_BATCH_PROVIDERS = frozenset({"openai", "azure"})
NATIVE_BATCH_PROVIDERS = frozenset({"anthropic", "xai", "google"})
SUPPORTED_PROVIDER_BATCH_PROVIDERS = SUBMITTABLE_LITELLM_BATCH_PROVIDERS | NATIVE_BATCH_PROVIDERS
_LITELLM_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "expired"})
_XAI_COMPLETED_STATUSES = frozenset({"completed", "succeeded"})
_XAI_FAILED_STATUSES = frozenset({"failed", "expired"})
_CUSTOM_ID_RE = re.compile(r"^item_(\d+)$")
_HTTP_TIMEOUT = httpx.Timeout(120.0, connect=20.0)
# The completion window AgentFlow requests (OpenAI/Azure ``completion_window``)
# and the one Anthropic and xAI document; a batch can be billed until it closes.
PROVIDER_BATCH_COMPLETION_WINDOW_HOURS = 24
_LITELLM_COMPLETION_WINDOW: Literal["24h"] = "24h"  # PROVIDER_BATCH_COMPLETION_WINDOW_HOURS, as litellm types it
_ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_JOB_CUSTOM_ID_SCHEMA = "agentflow_job_v1"
_AUTHORITATIVE_NO_ACCEPTANCE_HTTP_STATUSES = frozenset({400, 401, 403, 404, 413, 415, 422, 429})
_LITELLM_NO_ACCEPTANCE_ERRORS = (
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)


class ProviderBatchError(RuntimeError):
    """Raised when a provider Batch API request cannot be executed safely."""


class ProviderBatchNotAcceptedError(ProviderBatchError):
    """Raised only when the provider authoritatively rejected the submission."""


class ProviderBatchCredentialUnavailableError(ProviderBatchError):
    """The credential a batch was admitted with is missing, rotated or revoked."""


@dataclass(frozen=True)
class ProviderBatchWorkItem:
    index: int
    custom_id: str
    messages: list[dict[str, Any]]


@dataclass(frozen=True)
class ProviderBatchSubmission:
    provider_metadata: dict[str, Any]


@dataclass(frozen=True)
class ProviderBatchPending:
    provider_metadata: dict[str, Any]
    status: Literal["pending"] = field(default="pending", init=False)


@dataclass(frozen=True)
class ProviderBatchCompleted:
    provider_metadata: dict[str, Any]
    item_results: list[dict[str, Any]]
    billable_results_complete: bool = False
    status: Literal["completed"] = field(default="completed", init=False)


@dataclass(frozen=True)
class ProviderBatchFailed:
    provider_metadata: dict[str, Any]
    item_results: list[dict[str, Any]]
    error: str
    billable_results_complete: bool = False
    status: Literal["failed"] = field(default="failed", init=False)


@dataclass(frozen=True)
class ProviderBatchCancelled:
    provider_metadata: dict[str, Any]
    error: str
    item_results: list[dict[str, Any]] = field(default_factory=list)
    billable_results_complete: bool = False
    status: Literal["cancelled"] = field(default="cancelled", init=False)


ProviderBatchPollResult: TypeAlias = (
    ProviderBatchPending | ProviderBatchCompleted | ProviderBatchFailed | ProviderBatchCancelled
)


def is_provider_batch_request(request_or_payload: CompletionRequest | dict[str, Any]) -> bool:
    if isinstance(request_or_payload, CompletionRequest):
        return request_or_payload.execution_mode == PROVIDER_BATCH_EXECUTION_MODE
    return str(request_or_payload.get("execution_mode") or "local") == PROVIDER_BATCH_EXECUTION_MODE


def provider_for_model(model: str) -> str:
    provider = extract_provider(model, default="openai")
    return str(provider or "openai").strip().lower()


def provider_model_name(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


def canonical_provider_batch_model_id(
    provider_model: object,
    *,
    provider: str,
    allowed_models: Collection[str],
) -> str:
    """Resolve served model evidence within the expected provider's captured card."""
    if type(provider_model) is not str or not provider_model or provider_model != provider_model.strip():
        raise ProviderBatchError(f"Provider batch returned invalid served model evidence for provider {provider!r}")

    candidates: set[str] = set()
    if provider_model in allowed_models:
        candidates.add(provider_model)
    canonical_model = get_canonical_model_id(provider_model)
    if canonical_model is not None and canonical_model in allowed_models:
        candidates.add(canonical_model)
    if "/" not in provider_model:
        candidates.update(model for model in allowed_models if provider_model_name(model) == provider_model)

    if len(candidates) == 1:
        return candidates.pop()
    if len(candidates) > 1:
        raise ProviderBatchError(
            f"Provider batch returned ambiguous served model {provider_model!r} for provider {provider!r}"
        )
    raise ProviderBatchError(
        f"Provider batch returned unknown served model {provider_model!r} for provider {provider!r}"
    )


def request_model(request: CompletionRequest) -> str:
    """The batch's model; submission resolves it through the tenant model waterfall when the caller names none."""
    if request.model is None:
        raise ProviderBatchError("Batch request has no model; batch submission resolves one before admission")
    return request.model.strip()


async def _resolved_batch_model(
    request: CompletionRequest,
    tenant_id: str | None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> str:
    model = request_model(request)
    if not tenant_id:
        return model
    resolved = await resolve_tenant_model(
        tenant_id,
        model,
        principal=principal,
        allow_fallback=False,
    )
    return resolved.model


async def resolved_provider_batch_request(
    request: CompletionRequest,
    tenant_id: str | None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> CompletionRequest:
    """Return the exact finite request shape that will be sent to the provider."""

    model = await _resolved_batch_model(request, tenant_id, principal=principal)
    return request.model_copy(
        update={
            "model": model,
            "max_tokens": request.max_tokens or BATCH_MAX_TOKENS,
        }
    )


def validate_provider_batch_model(model: str) -> str:
    provider = provider_for_model(model)
    if provider not in SUPPORTED_PROVIDER_BATCH_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_PROVIDER_BATCH_PROVIDERS))
        raise ProviderBatchError(
            f"Provider batch execution is not supported for model {model!r} "
            f"(provider {provider!r}). Supported providers: {supported}."
        )
    return provider


async def validate_provider_batch_request(
    request: CompletionRequest,
    tenant_id: str | None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> None:
    """Fail closed before a provider-batch job is persisted."""
    model = await _resolved_batch_model(request, tenant_id, principal=principal)
    provider = validate_provider_batch_model(model)
    if request.reasoning is not None and request.reasoning.mode != "omitted":
        raise ProviderBatchError(
            "Provider batch execution does not yet support canonical reasoning controls; "
            "use execution_mode='local' for reasoning-enabled batch completions."
        )
    if provider in {"anthropic", "xai", "google", "openai"}:
        # The same resolution submission captures; there is no environment fallback.
        _captured_api_key((await resolve_tenant_litellm_credentials(tenant_id, model)).params)


def resolved_request_response_format(request: CompletionRequest) -> dict[str, Any] | None:
    return request.to_config().resolved_response_format()


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def build_provider_batch_work_items(
    request: CompletionRequest,
) -> tuple[list[ProviderBatchWorkItem], dict[str, Any] | None]:
    config = request.to_config()
    message_builder = build_message_builder(config)
    work_items: list[ProviderBatchWorkItem] = []
    for index, item in enumerate(config.items):
        work_items.append(ProviderBatchWorkItem(index=index, custom_id=f"item_{index}", messages=message_builder(item)))
    return work_items, config.resolved_response_format()


async def submit_provider_batch(
    *,
    job_id: str,
    request: CompletionRequest,
    credential_params: Mapping[str, Any],
) -> ProviderBatchSubmission:
    """Send an already resolved request with the credential its admitted attempt captured.

    The caller resolved the model and admitted the job's dispatch attempt under
    this exact credential version; re-resolving either here could send a
    different request or bill a different credential than the attempt records.
    """
    model = request_model(request)
    provider = validate_provider_batch_model(model)
    work_items, response_format = build_provider_batch_work_items(request)

    if _is_litellm_batch_provider(provider):
        metadata = await _submit_litellm_batch(
            provider=provider,
            job_id=job_id,
            request=request,
            work_items=work_items,
            response_format=response_format,
            credential_params=credential_params,
        )
    elif provider == "anthropic":
        metadata = await _submit_anthropic_batch(
            response_format=response_format,
            job_id=job_id,
            request=request,
            work_items=work_items,
            api_key=_captured_api_key(credential_params),
        )
    elif provider == "xai":
        metadata = await _submit_xai_batch(
            job_id=job_id,
            request=request,
            work_items=work_items,
            response_format=response_format,
            api_key=_captured_api_key(credential_params),
        )
    elif provider == "google":
        metadata = await _submit_gemini_batch(
            job_id=job_id,
            request=request,
            work_items=work_items,
            response_format=response_format,
            api_key=_captured_api_key(credential_params),
        )
    else:
        raise ProviderBatchError(f"Unsupported provider batch provider: {provider}")

    metadata.setdefault("provider", provider)
    metadata.setdefault("model", model)
    metadata.setdefault("item_count", len(work_items))
    return ProviderBatchSubmission(provider_metadata=metadata)


async def poll_provider_batch(
    *,
    request: CompletionRequest,
    provider_metadata: dict[str, Any],
    credential_params: Mapping[str, Any],
) -> ProviderBatchPollResult:
    provider = str(provider_metadata.get("provider") or provider_for_model(request_model(request))).lower()
    provider_metadata = dict(provider_metadata)
    provider_metadata["provider_batch_id"] = _validated_provider_batch_id(
        provider,
        _required_str(provider_metadata, "provider_batch_id"),
    )
    if _is_litellm_batch_provider(provider):
        return await _poll_litellm_batch(
            request=request, provider_metadata=provider_metadata, credential_params=credential_params
        )
    if provider == "anthropic":
        return await _poll_anthropic_batch(
            request=request, provider_metadata=provider_metadata, credential_params=credential_params
        )
    if provider == "xai":
        return await _poll_xai_batch(
            request=request, provider_metadata=provider_metadata, credential_params=credential_params
        )
    if provider == "google":
        return await _poll_gemini_batch(
            request=request, provider_metadata=provider_metadata, credential_params=credential_params
        )
    raise ProviderBatchError(f"Unsupported provider batch provider: {provider}")


async def cancel_provider_batch(*, provider_metadata: dict[str, Any], credential_params: Mapping[str, Any]) -> None:
    provider = str(provider_metadata.get("provider") or "").lower()
    model = str(provider_metadata.get("model") or "")
    batch_id = _validated_provider_batch_id(provider, _required_str(provider_metadata, "provider_batch_id"))
    if _is_litellm_batch_provider(provider):
        configure_transport()
        kwargs = dict(credential_params)
        await litellm.acancel_batch(batch_id=batch_id, custom_llm_provider=provider, model=model, **kwargs)
        return
    if provider == "anthropic":
        api_key = _captured_api_key(credential_params)
        async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
            response = await client.post(
                f"https://api.anthropic.com/v1/messages/batches/{batch_id}/cancel",
                headers=_anthropic_headers(api_key),
            )
            response.raise_for_status()
        return
    if provider == "xai":
        api_key = _captured_api_key(credential_params)
        async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
            response = await client.post(
                f"https://api.x.ai/v1/batches/{batch_id}:cancel",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            response.raise_for_status()
        return
    if provider == "google":
        api_key = _captured_api_key(credential_params)
        async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
            response = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/{batch_id}:cancel",
                headers={"x-goog-api-key": api_key},
            )
            response.raise_for_status()
        return
    raise ProviderBatchError(f"Unsupported provider batch provider: {provider}")


def _is_litellm_batch_provider(provider: str) -> TypeIs[LitellmBatchProvider]:
    return provider in LITELLM_BATCH_PROVIDERS


async def _submit_litellm_batch(
    *,
    provider: LitellmBatchProvider,
    job_id: str,
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
    credential_params: Mapping[str, Any],
) -> dict[str, Any]:
    configure_transport()
    model = request_model(request)
    jsonl = _openai_compatible_jsonl(request, work_items, response_format).encode("utf-8")
    kwargs = dict(credential_params)
    file_obj = await _litellm_submission_request(
        litellm.acreate_file(
            file=("batch_requests.jsonl", jsonl, "application/jsonl"),
            purpose="batch",
            custom_llm_provider=provider,
            model=model,
            **kwargs,
        )
    )
    input_file_id = _object_value(file_obj, "id")
    if not input_file_id:
        raise ProviderBatchError(f"{provider} file upload did not return a file id")
    batch = await _litellm_submission_request(
        litellm.acreate_batch(
            completion_window=_LITELLM_COMPLETION_WINDOW,
            endpoint="/v1/chat/completions",
            input_file_id=input_file_id,
            custom_llm_provider=provider,
            metadata={"agentflow_job_id": job_id},
            model=model,
            **kwargs,
        )
    )
    provider_batch_id = _object_value(batch, "id")
    provider_status = _object_value(batch, "status")
    if not provider_batch_id:
        raise ProviderBatchError(f"{provider} batch create did not return a batch id")
    return {
        "provider": provider,
        "model": model,
        "provider_batch_id": provider_batch_id,
        "input_file_id": input_file_id,
        "provider_status": provider_status or "submitted",
    }


async def _poll_litellm_batch(
    *,
    request: CompletionRequest,
    provider_metadata: dict[str, Any],
    credential_params: Mapping[str, Any],
) -> ProviderBatchPollResult:
    configure_transport()
    provider = str(provider_metadata["provider"])
    if not _is_litellm_batch_provider(provider):
        # The caller routed here on the lower-cased provider; litellm rejects any other spelling.
        raise ProviderBatchError(f"Unsupported provider batch provider: {provider}")
    model = str(provider_metadata.get("model") or request_model(request))
    batch_id = _required_str(provider_metadata, "provider_batch_id")
    kwargs = dict(credential_params)
    batch = await litellm.aretrieve_batch(batch_id=batch_id, custom_llm_provider=provider, model=model, **kwargs)
    provider_status = str(_object_value(batch, "status") or "unknown")
    raw_batch_metadata = _object_value(batch, "metadata")
    batch_metadata = raw_batch_metadata if isinstance(raw_batch_metadata, dict) else {}
    output_file_id = _object_value(batch, "output_file_id")
    error_file_id = _object_value(batch, "error_file_id")
    metadata = {
        "provider_status": provider_status,
        "output_file_id": output_file_id,
        "error_file_id": error_file_id,
        "request_counts": _object_value(batch, "request_counts"),
        "usage": _object_value(batch, "usage"),
        "provider_correlation_id": batch_metadata.get("agentflow_job_id"),
    }
    if provider_status not in _LITELLM_TERMINAL_STATUSES:
        return ProviderBatchPending(provider_metadata=metadata)
    if provider_status == "completed" and not output_file_id and not error_file_id:
        raise ProviderBatchError(f"{provider} completed batch {batch_id} without output_file_id or error_file_id")

    results: list[dict[str, Any]] = []
    response_format = resolved_request_response_format(request)
    if output_file_id:
        content = await litellm.afile_content(
            file_id=output_file_id,
            custom_llm_provider=provider,
            model=model,
            **kwargs,
        )
        results.extend(_parse_openai_compatible_jsonl(_decode_content(content), response_format))
    if error_file_id:
        content = await litellm.afile_content(
            file_id=error_file_id,
            custom_llm_provider=provider,
            model=model,
            **kwargs,
        )
        results.extend(_parse_openai_compatible_jsonl(_decode_content(content), response_format))
    if provider_status == "cancelled":
        return ProviderBatchCancelled(
            provider_metadata=metadata,
            error="Provider batch was cancelled",
            item_results=results,
            billable_results_complete=bool(output_file_id or error_file_id),
        )
    if provider_status != "completed":
        return ProviderBatchFailed(
            provider_metadata=metadata,
            item_results=results,
            error="Provider batch failed",
            billable_results_complete=bool(output_file_id or error_file_id),
        )
    return _result_from_item_results(
        provider_metadata=metadata,
        item_results=results,
        billable_results_complete=True,
    )


async def _submit_anthropic_batch(
    *,
    job_id: str,
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
    api_key: str,
) -> dict[str, Any]:
    model = request_model(request)
    body = {
        "requests": [
            {
                "custom_id": _anthropic_job_custom_id(job_id, item.index),
                "params": _anthropic_message_params(request, item.messages, response_format),
            }
            for item in work_items
        ]
    }
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        response = await client.post(
            "https://api.anthropic.com/v1/messages/batches",
            headers=_anthropic_headers(api_key),
            json=body,
        )
        _raise_for_submission_status(response)
        payload = response.json()
    provider_batch_id = str(payload.get("id") or "")
    if not provider_batch_id:
        raise ProviderBatchError("Anthropic batch create did not return an id")
    return {
        "provider": "anthropic",
        "model": model,
        "provider_batch_id": provider_batch_id,
        "provider_status": payload.get("processing_status") or "in_progress",
        "provider_job_name": job_id,
        "custom_id_schema": ANTHROPIC_JOB_CUSTOM_ID_SCHEMA,
    }


async def _poll_anthropic_batch(
    *,
    request: CompletionRequest,
    provider_metadata: dict[str, Any],
    credential_params: Mapping[str, Any],
) -> ProviderBatchPollResult:
    api_key = _captured_api_key(credential_params)
    batch_id = _required_str(provider_metadata, "provider_batch_id")
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        response = await client.get(
            f"https://api.anthropic.com/v1/messages/batches/{batch_id}",
            headers=_anthropic_headers(api_key),
        )
        response.raise_for_status()
        payload = response.json()
        provider_status = str(payload.get("processing_status") or "unknown")
        metadata = {"provider_status": provider_status, "request_counts": payload.get("request_counts")}
        if provider_status != "ended":
            return ProviderBatchPending(provider_metadata=metadata)
        results_response = await client.get(
            f"https://api.anthropic.com/v1/messages/batches/{batch_id}/results",
            headers=_anthropic_headers(api_key),
        )
        results_response.raise_for_status()
    identity_bound = provider_metadata.get("custom_id_schema") == ANTHROPIC_JOB_CUSTOM_ID_SCHEMA
    expected_job_id = _required_str(provider_metadata, "provider_job_name") if identity_bound else None
    results = _parse_anthropic_jsonl(
        results_response.text,
        resolved_request_response_format(request),
        expected_job_id=expected_job_id,
    )
    if expected_job_id is not None:
        _validate_anthropic_result_identity(results, provider_metadata.get("item_count"))
        metadata["provider_correlation_id"] = expected_job_id
    return _result_from_item_results(
        provider_metadata=metadata,
        item_results=results,
        billable_results_complete=True,
    )


async def _submit_xai_batch(
    *,
    job_id: str,
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
    api_key: str,
) -> dict[str, Any]:
    model = request_model(request)
    jsonl = _openai_compatible_jsonl(request, work_items, response_format).encode("utf-8")
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        upload = await client.post(
            "https://api.x.ai/v1/files",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": ("batch_requests.jsonl", jsonl, "application/jsonl")},
        )
        _raise_for_submission_status(upload)
        file_payload = upload.json()
        input_file_id = str(file_payload.get("id") or file_payload.get("file_id") or "")
        if not input_file_id:
            raise ProviderBatchError("xAI file upload did not return a file id")
        created = await client.post(
            "https://api.x.ai/v1/batches",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"name": f"agentflow_{job_id}", "input_file_id": input_file_id},
        )
        _raise_for_submission_status(created)
        payload = created.json()
    provider_batch_id = str(payload.get("batch_id") or payload.get("id") or "")
    if not provider_batch_id:
        raise ProviderBatchError("xAI batch create did not return a batch id")
    return {
        "provider": "xai",
        "model": model,
        "provider_batch_id": provider_batch_id,
        "input_file_id": input_file_id,
        "provider_status": "submitted",
    }


async def _poll_xai_batch(
    *,
    request: CompletionRequest,
    provider_metadata: dict[str, Any],
    credential_params: Mapping[str, Any],
) -> ProviderBatchPollResult:
    api_key = _captured_api_key(credential_params)
    batch_id = _required_str(provider_metadata, "provider_batch_id")
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        response = await client.get(
            f"https://api.x.ai/v1/batches/{batch_id}",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        payload = response.json()
        raw_state = payload.get("state")
        state = raw_state if isinstance(raw_state, dict) else {}
        raw_status = str(payload.get("status") or "").lower()
        pending_count = _optional_int(state.get("num_pending"))
        if raw_status in _XAI_FAILED_STATUSES:
            provider_status = raw_status
        elif raw_status == "cancelled":
            provider_status = "cancelled"
        elif raw_status in _XAI_COMPLETED_STATUSES or pending_count == 0:
            provider_status = "completed"
        else:
            provider_status = "processing"
        metadata = {
            "provider_status": provider_status,
            "request_counts": state,
            "cost_breakdown": payload.get("cost_breakdown"),
            "provider_correlation_id": payload.get("name"),
        }
        if provider_status != "processing":
            results_text = await _fetch_xai_results(client, batch_id, api_key)
            results = _parse_xai_results(results_text, resolved_request_response_format(request))
        if provider_status == "cancelled":
            return ProviderBatchCancelled(
                provider_metadata=metadata,
                error="xAI batch cancelled",
                item_results=results,
                billable_results_complete=True,
            )
        if provider_status in {"failed", "expired"}:
            return ProviderBatchFailed(
                provider_metadata=metadata,
                item_results=results,
                error=f"xAI batch {provider_status}",
                billable_results_complete=True,
            )
        if provider_status != "completed":
            return ProviderBatchPending(provider_metadata=metadata)
    return _result_from_item_results(
        provider_metadata=metadata,
        item_results=results,
        billable_results_complete=True,
    )


async def _submit_gemini_batch(
    *,
    job_id: str,
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
    api_key: str,
) -> dict[str, Any]:
    model = request_model(request)
    jsonl = _gemini_jsonl(request, work_items, response_format).encode("utf-8")
    provider_model = provider_model_name(model)
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        input_file_id = await _upload_gemini_file(client, api_key, job_id, jsonl)
        created = await client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{provider_model}:batchGenerateContent",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"batch": {"display_name": f"agentflow_{job_id}", "input_config": {"file_name": input_file_id}}},
        )
        _raise_for_submission_status(created)
        payload = created.json()
    provider_batch_id = str(payload.get("name") or payload.get("batch", {}).get("name") or "")
    if not provider_batch_id:
        raise ProviderBatchError("Gemini batch create did not return an operation name")
    return {
        "provider": "google",
        "model": model,
        "provider_batch_id": provider_batch_id,
        "input_file_id": input_file_id,
        "provider_status": "submitted",
    }


async def _poll_gemini_batch(
    *,
    request: CompletionRequest,
    provider_metadata: dict[str, Any],
    credential_params: Mapping[str, Any],
) -> ProviderBatchPollResult:
    api_key = _captured_api_key(credential_params)
    batch_id = _required_str(provider_metadata, "provider_batch_id")
    async with create_http_client(timeout=_HTTP_TIMEOUT) as client:
        response = await client.get(
            f"https://generativelanguage.googleapis.com/v1beta/{batch_id}",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()
        raw_metadata_payload = payload.get("metadata")
        metadata_payload = raw_metadata_payload if isinstance(raw_metadata_payload, dict) else {}
        provider_status = str(metadata_payload.get("state") or payload.get("state") or "unknown")
        metadata = {
            "provider_status": provider_status,
            "request_counts": payload.get("batchStats") or metadata_payload.get("batchStats"),
            "provider_correlation_id": payload.get("displayName") or metadata_payload.get("displayName"),
        }
        if provider_status not in {
            "JOB_STATE_SUCCEEDED",
            "JOB_STATE_FAILED",
            "JOB_STATE_CANCELLED",
            "JOB_STATE_EXPIRED",
        }:
            return ProviderBatchPending(provider_metadata=metadata)
        raw_response_payload = payload.get("response")
        response_payload = raw_response_payload if isinstance(raw_response_payload, dict) else {}
        responses_file = response_payload.get("responsesFile") or response_payload.get("responses_file")
        has_inline_responses = "inlinedResponses" in response_payload or "inlined_responses" in response_payload
        billable_results_complete = bool(responses_file or has_inline_responses)
        metadata["output_file_id"] = responses_file
        if responses_file:
            file_response = await client.get(
                f"https://generativelanguage.googleapis.com/download/v1beta/{responses_file}:download?alt=media",
                headers={"x-goog-api-key": api_key},
            )
            file_response.raise_for_status()
            results = _parse_gemini_jsonl(file_response.text, resolved_request_response_format(request))
        else:
            results = _parse_gemini_inline(response_payload, resolved_request_response_format(request))
        if provider_status == "JOB_STATE_CANCELLED":
            return ProviderBatchCancelled(
                provider_metadata=metadata,
                error="Provider batch was cancelled",
                item_results=results,
                billable_results_complete=billable_results_complete,
            )
        if provider_status != "JOB_STATE_SUCCEEDED":
            return ProviderBatchFailed(
                provider_metadata=metadata,
                item_results=results,
                error="Provider batch failed",
                billable_results_complete=billable_results_complete,
            )
    return _result_from_item_results(
        provider_metadata=metadata,
        item_results=results,
        billable_results_complete=billable_results_complete,
    )


def _openai_compatible_jsonl(
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
) -> str:
    provider_model = provider_model_name(request_model(request))
    lines = []
    for item in work_items:
        body: dict[str, Any] = {"model": provider_model, "messages": item.messages}
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if response_format:
            body["response_format"] = response_format
        lines.append(
            json.dumps({"custom_id": item.custom_id, "method": "POST", "url": "/v1/chat/completions", "body": body})
        )
    return "\n".join(lines) + "\n"


def _anthropic_message_params(
    request: CompletionRequest, messages: list[dict[str, Any]], response_format: dict[str, Any] | None
) -> dict[str, Any]:
    try:
        if response_format is not None:
            if response_format.get("type") == "json_object":
                messages = with_json_object_instruction(messages)
            elif response_format.get("type") != "json_schema":
                raise ValueError("Unsupported Anthropic batch response format")
        return anthropic_request_body(
            ChatRequest(
                request_model(request),
                {
                    "messages": messages,
                    "max_tokens": request.max_tokens if request.max_tokens is not None else BATCH_MAX_TOKENS,
                    "temperature": request.temperature,
                    "response_format": response_format,
                },
            ),
            stream=None,
        )
    except (KeyError, TypeError, ValueError, ProviderRequestError) as exc:
        raise ProviderRequestNotSent("Invalid Anthropic batch item before dispatch") from exc


def _gemini_jsonl(
    request: CompletionRequest,
    work_items: list[ProviderBatchWorkItem],
    response_format: dict[str, Any] | None,
) -> str:
    lines = []
    for item in work_items:
        lines.append(
            json.dumps(
                {
                    "key": item.custom_id,
                    "request": _gemini_generate_content_request(request, item.messages, response_format),
                }
            )
        )
    return "\n".join(lines) + "\n"


def _gemini_generate_content_request(
    request: CompletionRequest,
    messages: list[dict[str, Any]],
    response_format: dict[str, Any] | None,
) -> dict[str, Any]:
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = str(message.get("content") or "")
        if role == "system":
            system_parts.append(content)
            continue
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({"role": gemini_role, "parts": [{"text": content}]})
    generation_config: dict[str, Any] = {}
    if request.temperature is not None:
        generation_config["temperature"] = request.temperature
    if request.max_tokens is not None:
        generation_config["max_output_tokens"] = request.max_tokens
    if response_format:
        generation_config["response_mime_type"] = "application/json"
    payload: dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": ""}]}]}
    if generation_config:
        payload["generation_config"] = generation_config
    if system_parts:
        payload["system_instruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    return payload


async def _upload_gemini_file(client: httpx.AsyncClient, api_key: str, job_id: str, content: bytes) -> str:
    start = await client.post(
        "https://generativelanguage.googleapis.com/upload/v1beta/files",
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(content)),
            "X-Goog-Upload-Header-Content-Type": "application/jsonl",
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": f"agentflow_{job_id}"}},
    )
    _raise_for_submission_status(start)
    upload_url = start.headers.get("x-goog-upload-url")
    if not upload_url:
        raise ProviderBatchError("Gemini file upload did not return x-goog-upload-url")
    upload = await client.post(
        upload_url,
        headers={
            "Content-Length": str(len(content)),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
            "Content-Type": "application/jsonl",
        },
        content=content,
    )
    _raise_for_submission_status(upload)
    payload = upload.json()
    raw_file_payload = payload.get("file")
    file_payload = raw_file_payload if isinstance(raw_file_payload, dict) else payload
    input_file_id = str(file_payload.get("name") or "")
    if not input_file_id:
        raise ProviderBatchError("Gemini file upload did not return a file name")
    return input_file_id


async def _fetch_xai_results(client: httpx.AsyncClient, batch_id: str, api_key: str) -> str:
    all_results: list[dict[str, Any]] = []
    pagination_token: str | None = None
    while True:
        params = {"limit": "100"}
        if pagination_token:
            params["pagination_token"] = pagination_token
        response = await client.get(
            f"https://api.x.ai/v1/batches/{batch_id}/results",
            headers={"Authorization": f"Bearer {api_key}"},
            params=params,
        )
        response.raise_for_status()
        payload = response.json()
        raw_page_results = payload.get("results")
        page_results = raw_page_results if isinstance(raw_page_results, list) else []
        all_results.extend(page_results)
        pagination_token = payload.get("pagination_token")
        if not pagination_token:
            break
    return "\n".join(json.dumps(result) for result in all_results)


def _parse_openai_compatible_jsonl(content: str, response_format: dict[str, Any] | None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for line in content.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        index = _custom_id_to_index(str(row.get("custom_id") or ""))
        error = row.get("error")
        raw_response = row.get("response")
        response = raw_response if isinstance(raw_response, dict) else {}
        raw_body = response.get("body")
        body = raw_body if isinstance(raw_body, dict) else {}
        status_code = int(response.get("status_code") or 0)
        if error or status_code >= 400:
            results.append(_failed_item_result(index, _stringify_error(error or body)))
            continue
        content_value = _extract_openai_chat_content(body)
        result = _successful_item_result(index, content_value, response_format)
        usage = body.get("usage")
        if isinstance(usage, dict):
            result["usage"] = usage
        provider_model = body.get("model")
        if isinstance(provider_model, str) and provider_model:
            result["provider_model"] = provider_model
        results.append(result)
    return results


def _parse_anthropic_jsonl(
    content: str,
    response_format: dict[str, Any] | None,
    *,
    expected_job_id: str | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for line in content.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        custom_id = str(row.get("custom_id") or "")
        index = (
            _anthropic_job_custom_id_to_index(custom_id, expected_job_id)
            if expected_job_id is not None
            else _custom_id_to_index(custom_id)
        )
        raw_result = row.get("result")
        result = raw_result if isinstance(raw_result, dict) else {}
        result_type = result.get("type")
        if result_type != "succeeded":
            results.append(_failed_item_result(index, _stringify_error(result)))
            continue
        raw_message = result.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        content_value = _extract_anthropic_message_text(message)
        item_result = _successful_item_result(index, content_value, response_format)
        usage = message.get("usage")
        if isinstance(usage, dict):
            item_result["usage"] = _normalize_anthropic_usage(usage)
            item_result["provider_usage"] = usage
        provider_model = message.get("model")
        if isinstance(provider_model, str) and provider_model:
            item_result["provider_model"] = provider_model
        results.append(item_result)
    return results


def _parse_xai_results(content: str, response_format: dict[str, Any] | None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for line in content.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        index = _custom_id_to_index(str(row.get("custom_id") or row.get("batch_request_id") or ""))
        raw_batch_result = row.get("batch_result")
        batch_result = raw_batch_result if isinstance(raw_batch_result, dict) else {}
        raw_response = batch_result.get("response")
        response = raw_response if isinstance(raw_response, dict) else {}
        raw_chat = response.get("chat_get_completion")
        chat = raw_chat if isinstance(raw_chat, dict) else None
        if not chat:
            results.append(_failed_item_result(index, _stringify_error(row.get("error_message") or row)))
            continue
        content_value = _extract_openai_chat_content(chat)
        result = _successful_item_result(index, content_value, response_format)
        usage = chat.get("usage")
        if isinstance(usage, dict):
            result["usage"] = usage
        provider_model = chat.get("model")
        if isinstance(provider_model, str) and provider_model:
            result["provider_model"] = provider_model
        results.append(result)
    return results


def _parse_gemini_jsonl(content: str, response_format: dict[str, Any] | None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for line in content.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        index = _custom_id_to_index(str(row.get("key") or row.get("custom_id") or ""))
        if row.get("error"):
            results.append(_failed_item_result(index, _stringify_error(row.get("error"))))
            continue
        raw_response = row.get("response")
        response = raw_response if isinstance(raw_response, dict) else row
        content_value = _extract_gemini_text(response)
        item_result = _successful_item_result(index, content_value, response_format)
        usage = _normalize_gemini_usage(response)
        if usage is not None:
            item_result["usage"] = usage
        provider_model = response.get("model") or response.get("modelVersion") or response.get("model_version")
        if isinstance(provider_model, str) and provider_model:
            item_result["provider_model"] = provider_model
        results.append(item_result)
    return results


def _parse_gemini_inline(
    response_payload: dict[str, Any], response_format: dict[str, Any] | None
) -> list[dict[str, Any]]:
    raw_responses = response_payload.get("inlinedResponses") or response_payload.get("inlined_responses") or []
    results: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_responses):
        if not isinstance(raw, dict):
            results.append(_failed_item_result(index, "Invalid Gemini inline response"))
            continue
        if raw.get("error"):
            results.append(_failed_item_result(index, _stringify_error(raw.get("error"))))
            continue
        raw_response = raw.get("response")
        response = raw_response if isinstance(raw_response, dict) else raw
        content_value = _extract_gemini_text(response)
        item_result = _successful_item_result(index, content_value, response_format)
        usage = _normalize_gemini_usage(response)
        if usage is not None:
            item_result["usage"] = usage
        provider_model = response.get("model") or response.get("modelVersion") or response.get("model_version")
        if isinstance(provider_model, str) and provider_model:
            item_result["provider_model"] = provider_model
        results.append(item_result)
    return results


def _failed_item_result(index: int, error: str) -> dict[str, Any]:
    return {"index": index, "success": False, "result": None, "error": error}


def _successful_item_result(index: int, content: str, response_format: dict[str, Any] | None) -> dict[str, Any]:
    try:
        result = _parse_result_content(content, response_format)
    except ProviderBatchError as exc:
        return _failed_item_result(index, str(exc))
    return {"index": index, "success": True, "result": result, "error": None}


def _normalize_anthropic_usage(usage: dict[str, Any]) -> dict[str, int]:
    input_tokens = _optional_int(usage.get("input_tokens")) or 0
    output_tokens = _optional_int(usage.get("output_tokens")) or 0
    cache_read_tokens = _optional_int(usage.get("cache_read_input_tokens")) or 0
    cache_write_tokens = _optional_int(usage.get("cache_creation_input_tokens")) or 0
    prompt_tokens = input_tokens + cache_read_tokens + cache_write_tokens
    normalized = {
        "input_tokens": prompt_tokens,
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": prompt_tokens + output_tokens,
    }
    if cache_read_tokens:
        normalized["cache_read_input_tokens"] = cache_read_tokens
    if cache_write_tokens:
        normalized["cache_creation_input_tokens"] = cache_write_tokens
    return normalized


def _extract_openai_chat_content(body: dict[str, Any]) -> str:
    raw_choices = body.get("choices")
    choices = raw_choices if isinstance(raw_choices, list) else []
    if not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    raw_message = first.get("message")
    message = raw_message if isinstance(raw_message, dict) else {}
    return str(message.get("content") or "")


def _extract_anthropic_message_text(message: dict[str, Any]) -> str:
    raw_parts = message.get("content")
    parts = raw_parts if isinstance(raw_parts, list) else []
    return "\n".join(
        str(part.get("text") or "") for part in parts if isinstance(part, dict) and part.get("type") == "text"
    )


def _extract_gemini_text(response: dict[str, Any]) -> str:
    raw_candidates = response.get("candidates")
    candidates = raw_candidates if isinstance(raw_candidates, list) else []
    if not candidates:
        return str(response.get("text") or "")
    raw_content = candidates[0].get("content") if isinstance(candidates[0], dict) else {}
    content = raw_content if isinstance(raw_content, dict) else {}
    raw_parts = content.get("parts")
    parts = raw_parts if isinstance(raw_parts, list) else []
    return "\n".join(str(part.get("text") or "") for part in parts if isinstance(part, dict) and part.get("text"))


def _normalize_gemini_usage(response: dict[str, Any]) -> dict[str, int] | None:
    raw_usage = response.get("usageMetadata") or response.get("usage_metadata")
    if not isinstance(raw_usage, dict):
        return None

    prompt_tokens = _optional_int(raw_usage.get("promptTokenCount") or raw_usage.get("prompt_token_count")) or 0
    candidate_tokens = (
        _optional_int(raw_usage.get("candidatesTokenCount") or raw_usage.get("candidates_token_count")) or 0
    )
    thinking_tokens = _optional_int(raw_usage.get("thoughtsTokenCount") or raw_usage.get("thoughts_token_count")) or 0
    total_tokens = _optional_int(raw_usage.get("totalTokenCount") or raw_usage.get("total_token_count"))
    if total_tokens is None:
        total_tokens = prompt_tokens + candidate_tokens + thinking_tokens
    output_tokens = max(0, total_tokens - prompt_tokens) if total_tokens else candidate_tokens + thinking_tokens
    cached_tokens = (
        _optional_int(raw_usage.get("cachedContentTokenCount") or raw_usage.get("cached_content_token_count")) or 0
    )

    usage = {
        "input_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }
    if cached_tokens:
        usage["cache_read_input_tokens"] = cached_tokens
    if thinking_tokens:
        usage["reasoning_tokens"] = thinking_tokens
    return usage


def _parse_result_content(content: str, response_format: dict[str, Any] | None) -> Any:
    if not response_format:
        return content
    try:
        return parse_batch_json_response(content)
    except json.JSONDecodeError as exc:
        raise ProviderBatchError(f"Provider batch returned invalid JSON: {exc}") from exc


def _result_from_item_results(
    *,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
    billable_results_complete: bool = False,
) -> ProviderBatchCompleted | ProviderBatchFailed:
    if item_results and any(result.get("success") for result in item_results):
        return ProviderBatchCompleted(
            provider_metadata=provider_metadata,
            item_results=item_results,
            billable_results_complete=billable_results_complete,
        )
    return ProviderBatchFailed(
        provider_metadata=provider_metadata,
        item_results=item_results,
        error="Provider batch failed",
        billable_results_complete=billable_results_complete,
    )


def _custom_id_to_index(custom_id: str) -> int:
    match = _CUSTOM_ID_RE.match(custom_id)
    if not match:
        raise ProviderBatchError(f"Provider batch result has invalid custom id {custom_id!r}")
    return int(match.group(1))


def _anthropic_job_custom_id(job_id: str, index: int) -> str:
    token = base64.urlsafe_b64encode(hashlib.sha256(job_id.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    custom_id = f"af_{token}_{index}"
    if len(custom_id) > 64:
        raise ProviderBatchError("Anthropic batch custom id exceeds the provider limit")
    return custom_id


def _anthropic_job_custom_id_to_index(custom_id: str, expected_job_id: str) -> int:
    expected_token = (
        base64.urlsafe_b64encode(hashlib.sha256(expected_job_id.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    )
    prefix = f"af_{expected_token}_"
    if not custom_id.startswith(prefix):
        raise ProviderBatchError(f"Anthropic batch result identity does not match AgentFlow job {expected_job_id!r}")
    raw_index = custom_id[len(prefix) :]
    if not raw_index.isascii() or not raw_index.isdigit():
        raise ProviderBatchError(f"Provider batch result has invalid custom id {custom_id!r}")
    return int(raw_index)


def _validate_anthropic_result_identity(item_results: list[dict[str, Any]], expected_count: Any) -> None:
    if type(expected_count) is not int or expected_count <= 0:
        raise ProviderBatchError("Anthropic batch recovery requires a positive checkpoint item count")
    indexes: list[int] = []
    for result in item_results:
        index = result.get("index")
        if type(index) is not int:
            raise ProviderBatchError("Anthropic batch result has no valid item identity")
        indexes.append(index)
    if sorted(indexes) != list(range(expected_count)):
        raise ProviderBatchError("Anthropic batch results do not match the checkpointed item identities")


async def _litellm_submission_request(request: Awaitable[Any]) -> Any:
    try:
        return await request
    except _LITELLM_NO_ACCEPTANCE_ERRORS as exc:
        raise ProviderBatchNotAcceptedError(str(exc)) from exc


def _raise_for_submission_status(response: httpx.Response) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in _AUTHORITATIVE_NO_ACCEPTANCE_HTTP_STATUSES:
            raise ProviderBatchNotAcceptedError(str(exc)) from exc
        raise


def _decode_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, bytes):
        return content.decode("utf-8")
    body = getattr(content, "content", None)
    if isinstance(body, bytes):
        return body.decode("utf-8")
    if isinstance(body, str):
        return body
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return text
    if callable(text):
        value = text()
        if isinstance(value, str):
            return value
    raise ProviderBatchError(f"Unsupported provider file content response: {type(content)!r}")


def _object_value(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _required_str(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ProviderBatchError(f"Provider batch metadata is missing {key!r}")


def _validated_provider_batch_id(provider: str, batch_id: str) -> str:
    opaque_id = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}"
    pattern = rf"(?:operations|batches)/{opaque_id}" if provider == "google" else opaque_id
    if re.fullmatch(pattern, batch_id) is None:
        raise ProviderBatchError(f"{provider or 'provider'} batch id has an invalid resource format")
    return batch_id


def _stringify_error(error: Any) -> str:
    if isinstance(error, str):
        return error
    return json.dumps(error, sort_keys=True, default=str)


def _captured_api_key(credential_params: Mapping[str, Any]) -> str:
    api_key = credential_params.get("api_key")
    if type(api_key) is not str or not api_key:
        raise ProviderBatchCredentialUnavailableError("Captured provider batch credentials have no api_key")
    return api_key


async def captured_provider_batch_credentials(
    *, tenant_id: str | None, provider_metadata: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Return the credential a batch was admitted and sent with, for every later call about it.

    Only the credential version recorded in the submission checkpoint may poll,
    cancel or recover the batch; a rotated or revoked credential fails loudly
    instead of reaching the provider with a different key.
    """
    submission = provider_metadata.get("submission")
    plan = submission.get("agentflow_execution_charge_plan") if isinstance(submission, Mapping) else None
    version = plan.get("credential_version_id") if isinstance(plan, Mapping) else None
    model = provider_metadata.get("model")
    if type(version) is not str or not version or type(model) is not str or not model or not tenant_id:
        raise ProviderBatchError("Provider batch submission checkpoint has no captured credential version")
    credentials = await resolve_tenant_litellm_credentials(tenant_id, model)
    if credentials.credential_version_id != version:
        raise ProviderBatchCredentialUnavailableError(
            f"Provider batch credential version {version!r} is no longer the tenant's active credential"
        )
    if provider_for_model(model) in NATIVE_BATCH_PROVIDERS:
        _captured_api_key(credentials.params)
    return credentials.params


def _anthropic_headers(api_key: str) -> dict[str, str]:
    return {
        "x-api-key": api_key,
        "anthropic-version": _ANTHROPIC_VERSION,
        "Content-Type": "application/json",
    }


__all__ = [
    "PROVIDER_BATCH_COMPLETION_WINDOW_HOURS",
    "PROVIDER_BATCH_EXECUTION_MODE",
    "ProviderBatchCancelled",
    "ProviderBatchCompleted",
    "ProviderBatchCredentialUnavailableError",
    "ProviderBatchError",
    "ProviderBatchNotAcceptedError",
    "ProviderBatchFailed",
    "ProviderBatchPending",
    "ProviderBatchPollResult",
    "ProviderBatchSubmission",
    "build_provider_batch_work_items",
    "captured_provider_batch_credentials",
    "cancel_provider_batch",
    "is_provider_batch_request",
    "poll_provider_batch",
    "resolved_provider_batch_request",
    "submit_provider_batch",
    "validate_provider_batch_model",
    "validate_provider_batch_request",
]


def _provider_batch_item_count(provider_metadata: dict[str, Any]) -> int | None:
    raw_count = provider_metadata.get("item_count")
    return raw_count if type(raw_count) is int and raw_count >= 0 else None


def _validate_provider_item_results(
    job_id: str,
    item_results: list[dict[str, Any]],
    expected_count: int | None,
    *,
    require_complete: bool = True,
) -> None:
    seen_indexes: set[int] = set()
    for result in item_results:
        if not isinstance(result, dict):
            raise ProviderBatchError(f"Provider batch {job_id} returned a malformed item result")
        index = result.get("index")
        if not isinstance(index, int) or index < 0:
            raise ProviderBatchError(f"Provider batch {job_id} returned invalid item index {index!r}")
        if type(result.get("success")) is not bool:
            raise ProviderBatchError(f"Provider batch {job_id} returned invalid success state for item {index}")
        if expected_count is not None and index >= expected_count:
            raise ProviderBatchError(
                f"Provider batch {job_id} returned item index {index} outside expected range 0-{expected_count - 1}"
            )
        if index in seen_indexes:
            raise ProviderBatchError(f"Provider batch {job_id} returned duplicate item index {index}")
        seen_indexes.add(index)

    if not require_complete or expected_count is None or len(seen_indexes) == expected_count:
        return

    missing = sorted(set(range(expected_count)) - seen_indexes)
    sample = missing[:10]
    suffix = "" if len(missing) <= len(sample) else f" and {len(missing) - len(sample)} more"
    raise ProviderBatchError(
        f"Provider batch {job_id} returned incomplete item results; missing indexes: {sample}{suffix}"
    )
