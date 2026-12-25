from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest
from starlette.requests import Request

import agentflow_core.app.asgi as asgi
from agentflow_core.budget.errors import BudgetLimitReached, RunBudgetReached, UserBudgetLimitReached
from agentflow_core.llm.litellm_service import LLMRateLimitExceeded
from agentflow_core.llm.reasoning import (
    ReasoningBudgetTooLargeError,
    ReasoningNotSupportedError,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.mcp.errors import McpReauthRequiredError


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


def _assert_error_response(response, expected: dict) -> None:
    body = json.loads(response.body)
    assert body["code"] == expected["error"]
    assert body["detail"] == expected["message"]
    assert body["request_id"]
    assert {key: body[key] for key in expected} == expected
    if "retry-after" in response.headers:
        assert body["retry_after_seconds"] == int(response.headers["retry-after"])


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
    _assert_error_response(
        response,
        {
            "error": code,
            "error_source": "agentflow",
            "error_category": category,
            "retryable": False,
            "message": message,
            "period_resets_at": "2099-02-01T00:00:00Z",
        },
    )
    assert int(response.headers["retry-after"]) >= 1


async def test_run_budget_refusal_maps_to_429_run_budget():
    response = await asgi.app.exception_handlers[RunBudgetReached](_request(), RunBudgetReached())

    assert response.status_code == 429
    _assert_error_response(
        response,
        {
            "error": "run_budget_reached",
            "error_source": "agentflow",
            "error_category": "run_budget",
            "retryable": False,
            "message": str(RunBudgetReached()),
        },
    )
    assert "retry-after" not in response.headers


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
    _assert_error_response(response, expected_body)
    assert expected_body["retryable"] is True
    assert response.headers["retry-after"] == "17"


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
    _assert_error_response(response, expected_body)
    assert expected_body["retryable"] is False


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
    _assert_error_response(response, expected_body)


async def test_reasoning_budget_fit_handler_returns_structured_nonretryable_validation():
    response = await asgi.reasoning_budget_too_large_handler(
        _request("/api/v1/llm/chat"),
        ReasoningBudgetTooLargeError("max_tokens=4096 must exceed reasoning budget 4096"),
    )
    assert response.status_code == 422
    _assert_error_response(
        response,
        {
            "error": "validation_error",
            "error_source": "agentflow",
            "error_category": "validation_error",
            "retryable": False,
            "message": (
                "The reasoning budget leaves no room for the model's answer. "
                "Increase max tokens or lower the reasoning budget."
            ),
        },
    )


async def test_mcp_reauth_required_handler_renders_api_error_body():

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
        "request_id": response.headers["X-Request-ID"],
        "code": "mcp_reauth_required",
        "message": (
            "MCP server 'Example MCP' requires OAuth re-authorization; re-authorize the connection to continue"
        ),
        "details": {"mcp_server_id": "srv_123", "credential_scope": "user"},
        "detail": {
            "code": "mcp_reauth_required",
            "error_code": "mcp_reauth_required",
            "message": (
                "MCP server 'Example MCP' requires OAuth re-authorization; re-authorize the connection to continue"
            ),
            "mcp_server_id": "srv_123",
            "credential_scope": "user",
        },
    }
    assert response.headers["X-AgentFlow-Error-Code"] == "mcp_reauth_required"
