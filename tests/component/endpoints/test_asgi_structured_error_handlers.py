from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest
from starlette.requests import Request

import app.asgi as asgi
from framework.llm.litellm_service import LLMRateLimitExceeded, TenantBudgetExceeded, UserBudgetExceeded
from framework.llm.model_registry import ReasoningBudgetTooLargeError, ReasoningNotSupportedError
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


@pytest.mark.asyncio
async def test_tenant_budget_exceeded_handler_preserves_response_body_and_retryable_flag():
    reset_at = datetime(2099, 2, 1, tzinfo=timezone.utc)
    response = await asgi.tenant_budget_exceeded_handler(
        _request(),
        TenantBudgetExceeded(
            tenant_id="tenant-a",
            current_spend=5.0,
            limit=5.0,
            period="month",
            period_resets_at=reset_at,
        ),
    )

    expected_body = {
        "error": "tenant_budget_exceeded",
        "error_source": "agentflow",
        "error_category": "tenant_budget",
        "retryable": False,
        "message": "Monthly LLM budget reached. Contact your admin or wait until 2099-02-01 for the next reset.",
        "current_spend_usd": 5.0,
        "tenant_cap_usd": 5.0,
        "period": "month",
        "period_resets_at": "2099-02-01T00:00:00Z",
    }
    assert response.status_code == 429
    assert response.body == _expected_body_bytes(expected_body)
    assert expected_body["retryable"] is False
    assert int(response.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_user_budget_exceeded_handler_preserves_response_body_and_retryable_flag():
    reset_at = datetime(2099, 2, 1, tzinfo=timezone.utc)
    response = await asgi.user_budget_exceeded_handler(
        _request(),
        UserBudgetExceeded(
            tenant_id="tenant-a",
            user_id="auth0|user-1",
            current_spend=3.0,
            limit=3.0,
            period="month",
            period_resets_at=reset_at,
        ),
    )

    expected_body = {
        "error": "user_budget_exceeded",
        "error_source": "agentflow",
        "error_category": "user_budget",
        "retryable": False,
        "message": (
            "Monthly LLM budget reached for this user. Contact your admin or wait until "
            "2099-02-01T00:00:00Z for the cap to reset."
        ),
        "tenant_id": "tenant-a",
        "user_id": "auth0|user-1",
        "current_spend_usd": 3.0,
        "user_cap_usd": 3.0,
        "period": "month",
        "period_resets_at": "2099-02-01T00:00:00Z",
    }
    assert response.status_code == 429
    assert response.body == _expected_body_bytes(expected_body)
    assert expected_body["retryable"] is False
    assert int(response.headers["retry-after"]) >= 1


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
async def test_mcp_reauth_required_handler_preserves_response_body_and_retryable_flag():
    response = await asgi.mcp_reauth_required_handler(
        _request("/api/v1/mcp/tools/run"),
        McpReauthRequiredError(
            server_id="srv_123",
            server_name="Example MCP",
            credential_scope="user",
        ),
    )

    expected_body = {
        "error": "mcp_reauth_required",
        "error_source": "agentflow",
        "error_category": "mcp_oauth",
        "retryable": False,
        "message": (
            "MCP server 'Example MCP' requires OAuth re-authorization; re-authorize the connection to continue"
        ),
        "server_id": "srv_123",
        "credential_scope": "user",
    }
    assert response.status_code == 409
    assert response.body == _expected_body_bytes(expected_body)
    assert expected_body["retryable"] is False
