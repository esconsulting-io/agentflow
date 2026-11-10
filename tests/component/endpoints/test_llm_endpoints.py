from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.llm.helper_models import AgentFlowLLMHelper
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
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


def _tenant_model_service(model: str = "openai/gpt-5.4-mini"):
    return SimpleNamespace(
        resolve_model=AsyncMock(return_value=SimpleNamespace(model=model)),
        resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model=model)),
    )


def test_recommend_threads_tenant_id_to_llm_service():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result('{"index": 1, "reason": "best fit"}'))
    )
    tenant_service = _tenant_model_service()

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "get_tenant_llm_service", return_value=tenant_service),
    ):
        response = client.post(
            "/llm/recommend",
            json={
                "user_input": "I need concise follow-up wording",
                "candidates": ["Long verbose option", "Short clear option"],
            },
        )

    assert response.status_code == 200
    tenant_service.resolve_model.assert_awaited_once_with(
        "tenant-a",
        None,
        task="candidate recommendation",
        principal=_test_user(),
        allow_fallback=True,
        require_tools=False,
        require_json_object=False,
        require_json_schema=False,
    )
    llm_service.create_chat_completion.assert_awaited_once()
    kwargs = llm_service.create_chat_completion.await_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"


def test_recommend_sends_agent_lab_answer_quality_context_to_judge():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result('{"index": 1, "reason": "actually answers"}'))
    )
    tenant_service = _tenant_model_service()

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "get_tenant_llm_service", return_value=tenant_service),
    ):
        response = client.post(
            "/llm/recommend",
            json={
                "user_input": "What World Cup games are on today?",
                "candidates": [
                    "I can't verify today's World Cup schedule from here right now. "
                    "If you want, I can help you find the right source or format a quick check list.",
                    "Today's World Cup matches in Eastern time are:\n"
                    "- Brazil vs. Japan -- 1:00 PM ET in Houston (Yahoo Sports)\n"
                    "- Germany vs. Paraguay -- 4:30 PM ET in Foxborough (Yahoo Sports)\n"
                    "- Netherlands vs. Morocco -- 8:00 PM ET (ESPN)",
                ],
                "system_prompt": "Custom neutral judge.",
            },
        )

    assert response.status_code == 200
    assert response.json()["index"] == 1
    assert response.json()["reason"] == "actually answers"
    llm_service.create_chat_completion.assert_awaited_once()
    kwargs = llm_service.create_chat_completion.await_args.kwargs
    assert kwargs["messages"][0]["content"] == "Custom neutral judge."
    user_message = kwargs["messages"][1]["content"]
    assert "independent Agent Lab candidates" in user_message
    assert "Use the full candidate text" in user_message
    assert "Speed, brevity, trace size, candidate order, and verbosity only as tie-breakers" in user_message
    assert "Candidate 0:" in user_message
    assert "I can't verify today's World Cup schedule" in user_message
    assert "Candidate 1:" in user_message
    assert "Brazil vs. Japan" in user_message
    assert "Disqualified candidate" not in user_message


def test_recommend_schema_allows_llm_to_choose_any_candidate_index():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result('{"index": 2, "reason": "best"}'))
    )
    tenant_service = _tenant_model_service()

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "get_tenant_llm_service", return_value=tenant_service),
    ):
        response = client.post(
            "/llm/recommend",
            json={
                "user_input": "Pick the best answer.",
                "candidates": ["Candidate A", "Candidate B", "Candidate C"],
            },
        )

    assert response.status_code == 200
    assert response.json()["index"] == 2
    llm_service.create_chat_completion.assert_awaited_once()
    index_schema = llm_service.create_chat_completion.await_args.kwargs["response_format"]["json_schema"]["schema"][
        "properties"
    ]["index"]
    assert index_schema["minimum"] == 0
    assert index_schema["maximum"] == 2
    assert "enum" not in index_schema


def test_recommend_rejects_out_of_range_llm_index():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result('{"index": 2, "reason": "not valid"}'))
    )
    tenant_service = _tenant_model_service()

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "get_tenant_llm_service", return_value=tenant_service),
    ):
        response = client.post(
            "/llm/recommend",
            json={
                "user_input": "Pick the best answer.",
                "candidates": ["Candidate A", "Candidate B"],
            },
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "LLM returned an out-of-range index"
    llm_service.create_chat_completion.assert_awaited_once()


def test_autocomplete_threads_tenant_id_to_llm_service():
    app = _build_app()
    client = TestClient(app)

    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(return_value=_mock_chat_result("for your consideration"))
    )
    tenant_service = SimpleNamespace(
        resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-nano"))
    )

    with (
        patch.object(llm.ServiceRegistry, "get", return_value=llm_service),
        patch.object(llm, "get_tenant_llm_service", return_value=tenant_service),
    ):
        response = client.post(
            "/llm/autocomplete",
            json={
                "partial_prompt": "Please review the attached proposal and",
                "max_tokens": 20,
            },
        )

    assert response.status_code == 200
    llm_service.create_chat_completion.assert_awaited_once()
    kwargs = llm_service.create_chat_completion.await_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"
    tenant_service.resolve_helper_model.assert_awaited_once_with(
        "tenant-a",
        AgentFlowLLMHelper.AUTOCOMPLETE,
        principal=_test_user(),
    )
