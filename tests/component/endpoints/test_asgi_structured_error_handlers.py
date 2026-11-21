from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest
from starlette.requests import Request

import app.asgi as asgi
from framework.llm.litellm_service import (
    BudgetLimitReached,
    LLMRateLimitExceeded,
    RunBudgetReached,
    UserBudgetLimitReached,
)
from framework.llm.reasoning import (
    ReasoningBudgetTooLargeError,
    ReasoningNotSupportedError,
)
from framework.mcp.token_refresh import McpReauthRequiredError
from framework.services.tenant_llm_service import TenantModelPolicyError

pytestmark = [pytest.mark.component]


def _request(path: str = "/api/v1/agents/MainAgent/chat") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )


def _expected_body_bytes(body: dict[str, object]) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


@pytest.fixture(autouse=True)
def _legacy_extra_error_body(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "false")
    asgi._structured_errors_enabled.cache_clear()
    try:
        yield
    finally:
        asgi._structured_errors_enabled.cache_clear()


@pytest.mark.parametrize(
    "exc, code, category, message",
    [
        (
            BudgetLimitReached(period_resets_at=datetime(2099, 2, 1, tzinfo=timezone.utc)),
            "budget_limit_reached",
            "tenant_budget",
            "Monthly LLM budget reached. Try again after 2099-02-01T00:00:00Z.",
        ),
        (
            UserBudgetLimitReached(period_resets_at=datetime(2099, 2, 1, tzinfo=timezone.utc)),
            "user_budget_limit_reached",
            "user_budget",
            "Your monthly LLM budget has been reached. Try again after 2099-02-01T00:00:00Z.",
        ),
    ],
)
async def test_monthly_budget_refusals_map_to_distinct_429_categories(exc, code, category, message):
    handler = asgi.app.exception_handlers[type(exc)]
    response = await handler(_request(), exc)

    assert response.status_code == 429
    assert response.body == _expected_body_bytes(
        {
            "error": code,
            "error_source": "agentflow",
            "error_category": category,
            "retryable": False,
            "message": message,
            "period_resets_at": "2099-02-01T00:00:00Z",
        }
    )
    assert int(response.headers["retry-after"]) >= 1


async def test_run_budget_refusal_maps_to_429_run_budget():
    response = await asgi.app.exception_handlers[RunBudgetReached](_request(), RunBudgetReached())

    assert response.status_code == 429
    assert response.body == _expected_body_bytes(
        {
            "error": "run_budget_reached",
            "error_source": "agentflow",
            "error_category": "run_budget",
            "retryable": False,
            "message": str(RunBudgetReached()),
        }
    )
    assert "retry-after" not in response.headers


@pytest.mark.asyncio
async def test_llm_rate_limit_handler_preserves_response_body_retry_after_and_retryable_flag():
    response = await asgi.llm_rate_limit_exceeded_handler(
        _request(),
        LLMRateLimitExceeded(
            scope="tenant",
            tenant_id="tenant-a",
            user_id=None,
            limit=60,
            retry_after_seconds=17,
        ),
    )

    expected_body = {
        "error": "llm_rate_limit_exceeded",
        "error_source": "agentflow",
        "error_category": "agent_rate_limit",
        "retryable": True,
        "message": "LLM request rate limit reached. Retry in 17 seconds.",
        "scope": "tenant",
        "tenant_id": "tenant-a",
        "user_id": None,
        "limit_per_minute": 60,
        "retry_after_seconds": 17,
    }
    assert response.status_code == 429
    assert response.body == _expected_body_bytes(expected_body)
    assert expected_body["retryable"] is True
    assert response.headers["retry-after"] == "17"


@pytest.mark.asyncio
async def test_tenant_model_policy_handler_preserves_response_body_and_retryable_flag():
    response = await asgi.tenant_model_policy_error_handler(
        _request(),
        TenantModelPolicyError("Unsupported model 'openai/example'."),
    )

    expected_body = {
        "error": "tenant_model_policy_violation",
        "error_source": "agentflow",
        "error_category": "model_policy",
        "retryable": False,
        "message": "Unsupported model 'openai/example'.",
    }
    assert response.status_code == 403
    assert response.body == _expected_body_bytes(expected_body)
    assert expected_body["retryable"] is False


@pytest.mark.asyncio
async def test_reasoning_not_supported_handler_returns_structured_422_with_resolver_message():
    response = await asgi.reasoning_not_supported_handler(
        _request("/api/v1/llm/chat"),
        ReasoningNotSupportedError("Model 'openai/gpt-4.1' cannot prove support for explicit reasoning controls"),
    )

    expected_body = {
        "error": "reasoning_not_supported",
        "error_source": "agentflow",
        "error_category": "model_policy",
        "retryable": False,
        "message": "Model 'openai/gpt-4.1' cannot prove support for explicit reasoning controls",
    }
    assert response.status_code == 422
    assert response.body == _expected_body_bytes(expected_body)


@pytest.mark.asyncio
async def test_reasoning_budget_fit_handler_returns_structured_nonretryable_validation():
    response = await asgi.reasoning_budget_too_large_handler(
        _request("/api/v1/llm/chat"),
        ReasoningBudgetTooLargeError("max_tokens=4096 must exceed reasoning budget 4096"),
    )
    assert response.status_code == 422
    assert json.loads(response.body) == {
        "error": "validation_error",
        "error_source": "agentflow",
        "error_category": "validation_error",
        "retryable": False,
        "message": (
            "The reasoning budget leaves no room for the model's answer. "
            "Increase max tokens or lower the reasoning budget."
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_errors", ["true", "false"])
async def test_mcp_reauth_required_handler_renders_api_error_body(
    monkeypatch: pytest.MonkeyPatch, structured_errors: str
):
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", structured_errors)
    asgi._structured_errors_enabled.cache_clear()

    response = await asgi.mcp_reauth_required_handler(
        _request("/api/v1/mcp/tools/run"),
        McpReauthRequiredError(
            server_id="srv_123",
            server_name="Example MCP",
            credential_scope="user",
        ),
    )

    assert response.status_code == 409
    assert json.loads(response.body) == {
        "code": "mcp_reauth_required",
        "message": (
            "MCP server 'Example MCP' requires OAuth re-authorization; re-authorize the connection to continue"
        ),
        "details": {"mcp_server_id": "srv_123", "credential_scope": "user"},
    }
