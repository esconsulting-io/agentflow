from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm
from app.middleware.auth0_middleware import Auth0User

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(llm.router)
    app.dependency_overrides[llm.get_current_user] = _test_user
    return app


def _mock_chat_result(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def test_recommend_threads_tenant_id_to_llm_service():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result('{"index": 1, "reason": "best fit"}'))
    )

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "_resolve_request_model", new=AsyncMock(return_value="openai/gpt-5.4-mini")),
    ):
        response = client.post(
            "/llm/recommend",
            json={
                "user_input": "I need concise follow-up wording",
                "candidates": ["Long verbose option", "Short clear option"],
                "model": "openai/gpt-5.4-mini",
            },
        )

    assert response.status_code == 200
    llm_service.create_chat_completion.assert_awaited_once()
    kwargs = llm_service.create_chat_completion.await_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"


def test_autocomplete_threads_tenant_id_to_llm_service():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result("for your consideration"))
    )

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "_resolve_request_model", new=AsyncMock(return_value="openai/gpt-5.4-nano")),
    ):
        response = client.post(
            "/llm/autocomplete",
            json={
                "partial_prompt": "Please review the attached proposal and",
                "model": "openai/gpt-5.4-nano",
                "max_tokens": 20,
            },
        )

    assert response.status_code == 200
    llm_service.create_chat_completion.assert_awaited_once()
    kwargs = llm_service.create_chat_completion.await_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"
