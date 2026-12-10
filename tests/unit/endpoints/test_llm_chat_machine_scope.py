"""Endpoint-scope enforcement for machine callers of /llm/chat.

``get_current_principal`` verifies machine tokens and captures scopes, but peer
LLM-burning routes still gate on ``user_or_machine_scope`` (or the older helpers) so
narrowly scoped M2M clients cannot spend tenant LLM budget. /llm/chat must do
the same.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, Request
import pytest

from app.api_errors import ApiError
from app.endpoints import llm
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, MACHINE_LLM_KEY_RESOLVE_SCOPE
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]


def _model_resolver(model: str) -> SimpleNamespace:
    """The tenant LLM service's model resolution, answering ``model`` for any request."""
    return SimpleNamespace(resolve_model=AsyncMock(return_value=SimpleNamespace(model=model)))


def _request(*, top_p: float | None = None) -> llm.LLMChatRequest:
    return llm.LLMChatRequest(messages=[{"role": "user", "content": "hello"}], stream=False, top_p=top_p)


def _http_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/llm/chat", "headers": []})


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|llm-chat-user"),
        email="llm-chat@example.com",
        tenant_name="tenant-a",
        principal_type="user",
    )


def _machine(*, scopes: list[str]) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|llm-chat-machine"),
        tenant_name="tenant-a",
        principal_type="machine",
        token_scopes=scopes,
    )


async def _invoke(principal: AuthenticatedPrincipal):
    service = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
                usage=None,
                model="openai/gpt-5.4-mini",
            )
        )
    )
    with (
        patch.object(llm.ServiceRegistry, "get", Mock(return_value=service)),
        patch.object(llm, "get_tenant_llm_service", new=lambda: _model_resolver("openai/gpt-5.4-mini")),
        patch.object(llm, "_emit_llm_chat_completion_observability", Mock()),
    ):
        return await llm.llm_chat(_request(), _http_request(), current_user=principal), service


async def test_llm_chat_allows_user_principal_without_machine_scope():
    response, service = await _invoke(_user())

    assert response.status_code == 200
    service.create_chat_completion.assert_awaited_once()


async def test_llm_chat_forwards_authenticated_principal_to_model_resolution():
    principal = _user()
    service = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
                usage=None,
                model="openai/gpt-5.4-mini",
            )
        )
    )
    resolve_model = AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini"))
    with (
        patch.object(llm.ServiceRegistry, "get", Mock(return_value=service)),
        patch.object(llm, "get_tenant_llm_service", new=lambda: SimpleNamespace(resolve_model=resolve_model)),
        patch.object(llm, "_emit_llm_chat_completion_observability", Mock()),
    ):
        response = await llm.llm_chat(_request(), _http_request(), current_user=principal)

    assert response.status_code == 200
    assert resolve_model.await_args.kwargs["principal"] is principal
    assert service.create_chat_completion.await_args.kwargs["_resolved_model"] is resolve_model.return_value


async def test_llm_chat_allows_machine_with_agent_chat_scope():
    response, service = await _invoke(_machine(scopes=[MACHINE_AGENT_CHAT_SCOPE]))

    assert response.status_code == 200
    service.create_chat_completion.assert_awaited_once()


async def test_llm_chat_rejects_top_p_after_effective_model_resolution():
    principal = _user()
    service = SimpleNamespace(create_chat_completion=AsyncMock())
    with (
        patch.object(llm.ServiceRegistry, "get", Mock(return_value=service)),
        patch.object(llm, "get_tenant_llm_service", new=lambda: _model_resolver("openai/gpt-5.4-mini")),
        pytest.raises(HTTPException) as exc_info,
    ):
        await llm.llm_chat(_request(top_p=0.8), _http_request(), current_user=principal)

    assert exc_info.value.status_code == 422
    assert "gpt-5.4-mini" in exc_info.value.detail
    service.create_chat_completion.assert_not_awaited()


async def _route_gate(principal: AuthenticatedPrincipal):
    """Run /llm/chat's declared ``authorize`` gate (the handler's principal dependency) on ``principal``."""
    gate = inspect.signature(llm.llm_chat).parameters["current_user"].default.dependency
    return await gate(current=principal)


async def test_llm_chat_gate_allows_users_and_scoped_machines():
    user = _user()
    machine = _machine(scopes=[MACHINE_AGENT_CHAT_SCOPE])
    assert await _route_gate(user) is user
    assert await _route_gate(machine) is machine


async def test_llm_chat_rejects_machine_with_unrelated_scope():
    with pytest.raises(ApiError) as exc_info:
        await _route_gate(_machine(scopes=[MACHINE_LLM_KEY_RESOLVE_SCOPE]))

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "permission_denied"
    assert exc_info.value.message == "Machine token is missing required scope for LLM chat execution."


async def test_llm_chat_rejects_machine_without_scopes():
    with pytest.raises(ApiError) as exc_info:
        await _route_gate(_machine(scopes=[]))

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Machine token is missing required scope for LLM chat execution."
