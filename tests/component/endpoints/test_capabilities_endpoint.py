from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import capabilities
from app.middleware.auth0_middleware import Auth0User
from framework.models.executable import Event

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _build_test_app():
    app = FastAPI()
    app.include_router(capabilities.router)
    app.dependency_overrides[capabilities.get_current_user] = _test_user
    return app


class _RetrievalAgent:
    _db_agent_id = "agent_123"

    def __init__(self) -> None:
        self.retrieve_kwargs: dict[str, Any] | None = None
        self.config = SimpleNamespace(enable_retrieval=True)

    def retrieve(self, **kwargs: Any):
        self.retrieve_kwargs = kwargs

        async def _events():
            yield Event.delta(call_id=kwargs["call_id"], content={"result": {"matches": 2}})

        return _events()


def test_retrieval_capability_endpoint_passes_search_options():
    app = _build_test_app()
    client = TestClient(app)
    agent = _RetrievalAgent()

    with (
        patch.object(capabilities, "get_agent_by_id", new=AsyncMock(return_value=agent)),
        patch.object(capabilities, "_load_capability_history", new=AsyncMock(return_value=[])),
    ):
        response = client.post(
            "/agent/agent_123/capability/retrieve",
            json={
                "query": "refund policy",
                "call_id": "retrieve_123",
                "knowledge_bases": ["kb_123"],
                "limit": 7,
                "search_type": "hybrid",
            },
        )

    assert response.status_code == 200
    assert response.json() == {"result": {"matches": 2}}
    assert agent.retrieve_kwargs == {
        "query": "refund policy",
        "knowledge_bases": ["kb_123"],
        "limit": 7,
        "search_type": "hybrid",
        "conversation_history": [],
        "call_id": "retrieve_123",
        "parent_call_id": None,
        "root_call_id": None,
    }
