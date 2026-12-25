"""Agent attribution for the direct LLM utility endpoints.

``/llm/chat``, ``/llm/recommend``, and ``/llm/autocomplete`` serve a specific
agent's chat surface in the SPA (welcome suggestions, follow-ups,
autocomplete) but run outside an Agent.run turn, so the usage recorder has no
agent contextvar to fall back on. The optional ``agent_id`` request field is
the cross-repo contract that lets those usage rows land attributed: when
provided it must be an exact canonical UUID string and must reach the LLM call's
usage context without normalization or a hot-path existence lookup.
"""

from __future__ import annotations

import json
import types
from typing import Any
from unittest.mock import Mock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
import agentflow_core.app.endpoints.llm as llm_endpoint
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.context.tool_context import clear_context
from agentflow_core.llm.model_registry import ResponsesAPIRequiredError
from agentflow_core.llm.reasoning import ReasoningNotSupportedError
from agentflow_core.usage_attribution import resolve_usage_agent_id
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _isolate_endpoint_state(monkeypatch: pytest.MonkeyPatch):
    async def _acquire_sse_slot(**_kwargs: object):
        return Mock()

    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _acquire_sse_slot)
    clear_context()
    yield
    clear_context()


AGENT_ID = "8f9e0d1c-2b3a-4c5d-9e6f-7a8b9c0d1e2f"
UNKNOWN_AGENT_ID = "11111111-2222-4333-8444-555555555555"
UUID_V1_AGENT_ID = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
UUID_V3_AGENT_ID = "6fa459ea-ee8a-3ca4-894e-db77e160355e"
UUID_V5_AGENT_ID = "886313e1-3b8a-5372-9b90-0c9aee199e5d"
UUID_V7_AGENT_ID = "01890f26-7c64-7b6c-9f0d-5b0f8c9f7f2a"
UUID_NIL_AGENT_ID = "00000000-0000-0000-0000-000000000000"

CHAT_PAYLOAD: dict[str, Any] = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
RECOMMEND_PAYLOAD: dict[str, Any] = {"user_input": "pick one", "candidates": ["a", "b"]}
AUTOCOMPLETE_PAYLOAD: dict[str, Any] = {"partial_prompt": "how do I"}

ENDPOINT_PAYLOADS = [
    ("/llm/chat", CHAT_PAYLOAD),
    ("/llm/recommend", RECOMMEND_PAYLOAD),
    ("/llm/autocomplete", AUTOCOMPLETE_PAYLOAD),
]


class _RecordingLLMService:
    """Captures ``create_chat_completion`` kwargs; returns content every
    endpoint can parse (recommend requires the JSON decision shape)."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._error = error
        self.stream_closed = False

    async def _stream_chunks(self):
        try:
            for content in ("Hello", " world"):
                yield types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=content), finish_reason=None)]
                )
            yield types.SimpleNamespace(
                choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=None), finish_reason="stop")]
            )
        finally:
            self.stream_closed = True

    async def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        if kwargs.get("stream"):
            return self._stream_chunks()
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content='{"index": 0, "reason": "fits"}'))],
            usage=None,
        )


def _stub_tenant_model_resolution(monkeypatch) -> None:
    async def resolve_model(_tenant, model, **_kwargs):
        return types.SimpleNamespace(model=model or "openai/gpt-5.4")

    async def _resolve_helper_model(*_args, **_kwargs):
        return types.SimpleNamespace(model="openai/gpt-5.4-mini")

    tenant_service = types.SimpleNamespace(resolve_helper_model=_resolve_helper_model, resolve_model=resolve_model)
    monkeypatch.setattr(llm_endpoint, "get_tenant_llm_service", lambda: tenant_service)


@pytest.fixture
def llm_service(monkeypatch) -> _RecordingLLMService:
    service = _RecordingLLMService()
    snapshot = dict(ServiceRegistry._services)
    ServiceRegistry.register("llm_service", service)

    _stub_tenant_model_resolution(monkeypatch)
    yield service
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(snapshot)


@pytest.fixture
def failing_llm_service(monkeypatch) -> _RecordingLLMService:
    service = _RecordingLLMService(error=TimeoutError("provider timed out"))
    snapshot = dict(ServiceRegistry._services)
    ServiceRegistry.register("llm_service", service)

    _stub_tenant_model_resolution(monkeypatch)
    yield service
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(snapshot)


def _client() -> AsyncClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(llm_endpoint.router)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|attribution-user"),
        email="attribution@example.com",
        tenant_name="test-tenant",
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    # /llm/chat authenticates via get_current_principal (it also serves
    # machine-token backends); the sibling endpoints stay user-only.
    app.dependency_overrides[get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize(("path", "payload"), ENDPOINT_PAYLOADS)
@pytest.mark.parametrize("agent_id", [AGENT_ID, UNKNOWN_AGENT_ID])
async def test_agent_id_reaches_usage_context(
    path: str,
    payload: dict[str, Any],
    agent_id: str,
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post(path, json={**payload, "agent_id": agent_id})

    assert response.status_code == 200
    assert len(llm_service.calls) == 1
    ctx = llm_service.calls[0]["context"]
    # The usage recorder resolves agent_id from this exact context object.
    assert resolve_usage_agent_id(ctx) == agent_id


@pytest.mark.parametrize(
    "agent_id",
    [UUID_V1_AGENT_ID, UUID_V3_AGENT_ID, AGENT_ID, UUID_V5_AGENT_ID, UUID_V7_AGENT_ID, UUID_NIL_AGENT_ID],
)
async def test_agent_id_accepts_any_canonical_uuid_version(
    agent_id: str,
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post("/llm/chat", json={**CHAT_PAYLOAD, "agent_id": agent_id})

    assert response.status_code == 200
    assert len(llm_service.calls) == 1
    assert resolve_usage_agent_id(llm_service.calls[0]["context"]) == agent_id


@pytest.mark.parametrize(("path", "payload"), ENDPOINT_PAYLOADS)
@pytest.mark.parametrize(
    "agent_id",
    [f" {AGENT_ID}", f"{AGENT_ID} ", "MainAgent", AGENT_ID.upper(), AGENT_ID.replace("-", ""), 123],
)
async def test_malformed_agent_id_shape_is_rejected_with_422(
    path: str,
    payload: dict[str, Any],
    agent_id: object,
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post(path, json={**payload, "agent_id": agent_id})

    assert response.status_code == 422
    assert llm_service.calls == []


@pytest.mark.parametrize(("path", "payload"), ENDPOINT_PAYLOADS)
@pytest.mark.parametrize("agent_id", ["", " "])
async def test_empty_or_whitespace_agent_id_returns_422(
    path: str,
    payload: dict[str, Any],
    agent_id: str,
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post(path, json={**payload, "agent_id": agent_id})

    assert response.status_code == 422
    assert "detail" in response.json()
    assert llm_service.calls == []


async def test_mixed_case_agent_id_is_rejected_without_normalization(llm_service: _RecordingLLMService):
    mixed_case_agent_id = AGENT_ID.replace("2b3a", "2B3a")

    async with _client() as client:
        response = await client.post("/llm/chat", json={**CHAT_PAYLOAD, "agent_id": mixed_case_agent_id})

    assert response.status_code == 422
    assert llm_service.calls == []


@pytest.mark.parametrize(("path", "payload"), ENDPOINT_PAYLOADS)
async def test_agent_id_is_optional(
    path: str,
    payload: dict[str, Any],
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post(path, json=payload)

    assert response.status_code == 200
    assert len(llm_service.calls) == 1
    ctx = llm_service.calls[0]["context"]
    assert resolve_usage_agent_id(ctx) is None


async def test_chat_rejects_a_model_without_a_catalog_output_limit(
    llm_service: _RecordingLLMService,
    monkeypatch,
):
    """/llm/chat answers 422 naming the model when its output limit cannot be resolved, before any dispatch."""

    async def _resolve_helper_model(*_args, **_kwargs):
        return types.SimpleNamespace(model="openai/uncatalogued-model")

    monkeypatch.setattr(
        llm_endpoint,
        "get_tenant_llm_service",
        lambda: types.SimpleNamespace(resolve_helper_model=_resolve_helper_model),
    )

    async with _client() as client:
        response = await client.post("/llm/chat", json={**CHAT_PAYLOAD, "helper": "welcome_intro"})

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "Model 'openai/uncatalogued-model' is not in the model catalog, so it has no maximum output tokens"
    )
    assert llm_service.calls == []


async def test_chat_source_emits_welcome_intro_observability(
    llm_service: _RecordingLLMService,
    monkeypatch,
):
    increment_calls: list[tuple[str, list[str] | None]] = []
    histogram_calls: list[tuple[str, float, list[str] | None]] = []
    info_logs: list[tuple[str, str | None, dict[str, Any] | None]] = []

    monkeypatch.setattr(
        llm_endpoint,
        "safe_increment",
        lambda metric, tags=None: increment_calls.append((metric, tags)),
    )
    monkeypatch.setattr(
        llm_endpoint,
        "safe_histogram",
        lambda metric, value, tags=None: histogram_calls.append((metric, value, tags)),
    )
    monkeypatch.setattr(
        llm_endpoint.logger,
        "info",
        lambda message, event=None, data=None: info_logs.append((message, event, data)),
    )

    async with _client() as client:
        response = await client.post(
            "/llm/chat",
            json={
                **CHAT_PAYLOAD,
                "helper": "welcome_intro",
                "agent_id": AGENT_ID,
            },
        )

    assert response.status_code == 200
    expected_tags = ["source:welcome_intro", "model:openai/gpt-5.4-mini", "stream:false", "outcome:success"]
    assert increment_calls == [("llm.chat.completed", expected_tags)]
    assert [call[0] for call in histogram_calls] == [
        "llm.chat.duration_ms",
        "llm.chat.handler_total_ms",
    ]
    assert [call[2] for call in histogram_calls] == [expected_tags, expected_tags]
    assert len(info_logs) == 1
    message, event, data = info_logs[0]
    assert message == "LLM chat request completed"
    assert event == "llm.chat.completed"
    assert data is not None
    assert data["source"] == "welcome_intro"
    assert data["model"] == "openai/gpt-5.4-mini"
    assert data["agent_id"] == AGENT_ID
    assert data["tenant_id"] == "test-tenant"
    assert data["stream"] is False
    assert data["outcome"] == "success"


async def test_chat_failure_emits_welcome_intro_observability(
    failing_llm_service: _RecordingLLMService,
    monkeypatch,
):
    increment_calls: list[tuple[str, list[str] | None]] = []
    histogram_calls: list[tuple[str, float, list[str] | None]] = []
    info_logs: list[tuple[str, str | None, dict[str, Any] | None]] = []

    monkeypatch.setattr(
        llm_endpoint,
        "safe_increment",
        lambda metric, tags=None: increment_calls.append((metric, tags)),
    )
    monkeypatch.setattr(
        llm_endpoint,
        "safe_histogram",
        lambda metric, value, tags=None: histogram_calls.append((metric, value, tags)),
    )
    monkeypatch.setattr(
        llm_endpoint.logger,
        "info",
        lambda message, event=None, data=None: info_logs.append((message, event, data)),
    )

    async with _client() as client:
        response = await client.post(
            "/llm/chat",
            json={
                **CHAT_PAYLOAD,
                "helper": "welcome_intro",
                "agent_id": AGENT_ID,
            },
        )

    assert response.status_code == 500
    expected_tags = ["source:welcome_intro", "model:openai/gpt-5.4-mini", "stream:false", "outcome:failure"]
    assert increment_calls == [("llm.chat.completed", expected_tags)]
    assert [call[0] for call in histogram_calls] == [
        "llm.chat.duration_ms",
        "llm.chat.handler_total_ms",
    ]
    assert [call[2] for call in histogram_calls] == [expected_tags, expected_tags]
    assert len(info_logs) == 1
    message, event, data = info_logs[0]
    assert message == "LLM chat request completed"
    assert event == "llm.chat.completed"
    assert data is not None
    assert data["source"] == "welcome_intro"
    assert data["model"] == "openai/gpt-5.4-mini"
    assert data["agent_id"] == AGENT_ID
    assert data["tenant_id"] == "test-tenant"
    assert data["stream"] is False
    assert data["outcome"] == "failure"
    assert data["error_type"] == "TimeoutError"


@pytest.mark.parametrize(("path", "payload"), ENDPOINT_PAYLOADS)
async def test_unknown_contract_fields_are_rejected_with_422(
    path: str,
    payload: dict[str, Any],
    llm_service: _RecordingLLMService,
):
    async with _client() as client:
        response = await client.post(path, json={**payload, "agent_id_contract_version": "future"})

    assert response.status_code == 422
    assert llm_service.calls == []


@pytest.mark.parametrize(
    ("path", "payload", "message", "event_name"),
    [
        ("/llm/chat", CHAT_PAYLOAD, "LLM chat request failed", "llm.chat.request_failed"),
        (
            "/llm/chat",
            {"messages": [{"role": "user", "content": "hi"}], "stream": True},
            "LLM chat stream setup failed",
            "llm.chat.stream_setup_failed",
        ),
        ("/llm/recommend", RECOMMEND_PAYLOAD, "LLM recommendation request failed", "llm.recommendation.request_failed"),
        (
            "/llm/autocomplete",
            AUTOCOMPLETE_PAYLOAD,
            "LLM autocomplete request failed",
            "llm.autocomplete.request_failed",
        ),
    ],
)
async def test_llm_failures_include_agent_id_in_error_detail(
    path: str,
    payload: dict[str, Any],
    message: str,
    event_name: str,
    failing_llm_service: _RecordingLLMService,
    monkeypatch,
):
    warnings: list[tuple[str, dict[str, Any] | None]] = []

    def _warning(log_message: str, *, event: str, data: dict[str, Any] | None = None) -> None:
        assert event == event_name
        warnings.append((log_message, data))

    monkeypatch.setattr(llm_endpoint.logger, "warning", _warning)

    async with _client() as client:
        response = await client.post(path, json={**payload, "agent_id": AGENT_ID})

    assert response.status_code == 500
    model = "openai/gpt-5.4-mini" if path == "/llm/autocomplete" else "openai/gpt-5.4"
    expected_detail = {
        "message": "We couldn't complete your request. Please try again.",
        "error_type": "TimeoutError",
        "error_source": "agentflow",
        "error_category": "internal_error",
        "retryable": True,
        "model": model,
        "agent_id": AGENT_ID,
    }
    if "/" in model:
        expected_detail["provider"] = "openai"
    assert response.json()["detail"] == expected_detail
    assert len(failing_llm_service.calls) == 1
    assert resolve_usage_agent_id(failing_llm_service.calls[0]["context"]) == AGENT_ID
    assert warnings == [
        (
            message,
            {"agent_id": AGENT_ID, "error": "provider timed out", "error_type": "TimeoutError"},
        )
    ]


async def test_streaming_setup_failure_logs_before_sse_generator(
    failing_llm_service: _RecordingLLMService,
    monkeypatch,
):
    warnings: list[tuple[str, dict[str, Any] | None]] = []

    def _warning(log_message: str, *, event: str, data: dict[str, Any] | None = None) -> None:
        assert event == "llm.chat.stream_setup_failed"
        warnings.append((log_message, data))

    monkeypatch.setattr(llm_endpoint.logger, "warning", _warning)

    async with _client() as client:
        response = await client.post(
            "/llm/chat",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "agent_id": AGENT_ID,
            },
        )

    assert response.status_code == 500
    assert response.json()["detail"] == {
        "message": "We couldn't complete your request. Please try again.",
        "error_type": "TimeoutError",
        "error_source": "agentflow",
        "error_category": "internal_error",
        "retryable": True,
        "model": "openai/gpt-5.4",
        "provider": "openai",
        "agent_id": AGENT_ID,
    }
    assert len(failing_llm_service.calls) == 1
    assert failing_llm_service.calls[0]["stream"] is True
    assert resolve_usage_agent_id(failing_llm_service.calls[0]["context"]) == AGENT_ID
    assert warnings == [
        (
            "LLM chat stream setup failed",
            {"agent_id": AGENT_ID, "error": "provider timed out", "error_type": "TimeoutError"},
        )
    ]


async def test_streaming_provider_failure_emits_public_classification(llm_service: _RecordingLLMService):
    async def _failing_stream():
        yield types.SimpleNamespace(
            choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="partial"), finish_reason=None)]
        )
        raise TimeoutError("provider timed out")

    llm_service._stream_chunks = _failing_stream
    async with (
        _client() as client,
        client.stream(
            "POST",
            "/llm/chat",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True, "agent_id": AGENT_ID},
        ) as response,
    ):
        body = (await response.aread()).decode()

    assert response.status_code == 200
    events = [json.loads(line.removeprefix("data: ")) for line in body.splitlines() if line.startswith("data: ")]
    error_event = next(event for event in events if event["type"] == "error")
    assert error_event["content"] == {
        "code": "internal_error",
        "message": "We couldn't complete your request. Please try again.",
        "error_type": "TimeoutError",
        "error_message": "We couldn't complete your request. Please try again.",
        "error_source": "agentflow",
        "error_category": "internal_error",
        "retryable": True,
        "model": "openai/gpt-5.4",
        "provider": "openai",
        "request_id": error_event["call_id"],
    }


@pytest.mark.parametrize(
    "error",
    [
        ReasoningNotSupportedError("model does not expose an effort selector"),
        ResponsesAPIRequiredError("xai/grok-4.20-multi-agent-0309"),
    ],
)
async def test_chat_capability_errors_are_client_errors_not_generic_500(
    error: Exception,
    monkeypatch,
):
    service = _RecordingLLMService(error=error)
    snapshot = dict(ServiceRegistry._services)
    ServiceRegistry.register("llm_service", service)

    _stub_tenant_model_resolution(monkeypatch)
    app_client = _client()
    try:
        async with app_client as client:
            response = await client.post(
                "/llm/chat",
                json={**CHAT_PAYLOAD, "agent_id": AGENT_ID, "include_reasoning": False},
            )
    finally:
        ServiceRegistry._services.clear()
        ServiceRegistry._services.update(snapshot)

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "error_code": "model_capability_error",
        "message": str(error),
        "agent_id": AGENT_ID,
    }
    assert len(service.calls) == 1


async def test_streaming_chat_consumes_async_provider_stream(llm_service: _RecordingLLMService):
    async with (
        _client() as client,
        client.stream(
            "POST",
            "/llm/chat",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "agent_id": AGENT_ID,
            },
        ) as response,
    ):
        body = (await response.aread()).decode()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "retry: 5000" in body
    assert "Hello" in body
    assert " world" in body
    assert "stop" in body
    assert len(llm_service.calls) == 1
    assert llm_service.calls[0]["stream"] is True
    assert resolve_usage_agent_id(llm_service.calls[0]["context"]) == AGENT_ID
    assert llm_service.stream_closed is True
