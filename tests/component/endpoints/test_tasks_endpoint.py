from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import tasks
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(tasks.router)
    return app


async def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
    )


class _FakeGraphQLClient:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response = response or {
            "tasks": {
                "data": [{"uuid": "task-a", "name": "Follow up"}],
                "pagination": {"offset": 5, "limit": 200, "total": 1},
            }
        }

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "operation_name": operation_name,
                "query": query,
                "variables": variables,
                "kwargs": kwargs,
            }
        )
        return self.response


def test_list_tasks_forwards_uuid_filter_sorting_limit_and_auth(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[tasks.get_current_user] = _test_user
    client = TestClient(app)
    graphql_client = _FakeGraphQLClient()

    async def fake_get_graphql_client():
        return graphql_client

    monkeypatch.setattr(tasks, "get_graphql_client", fake_get_graphql_client)

    response = client.get(
        "/tasks/",
        params=[
            ("completed", "false"),
            ("offset", "5"),
            ("limit", "200"),
            ("task_uuids", "task-a"),
            ("task_uuids", "task-b"),
            ("sort_field", "priority"),
            ("sort_order", "desc"),
        ],
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "data": [{"uuid": "task-a", "name": "Follow up"}],
        "pagination": {"offset": 5, "limit": 200, "total": 1},
    }
    assert graphql_client.calls == [
        {
            "operation_name": "TasksQuery",
            "query": tasks.LIST_TASKS_QUERY,
            "variables": {
                "query": {
                    "offset": 5,
                    "limit": 200,
                    "completed": False,
                    "uuids": ["task-a", "task-b"],
                    "sorting": {"field": "priority", "order": "desc"},
                }
            },
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": True,
            },
        }
    ]


def test_list_tasks_uses_smaller_default_limit(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[tasks.get_current_user] = _test_user
    client = TestClient(app)
    graphql_client = _FakeGraphQLClient()

    async def fake_get_graphql_client():
        return graphql_client

    monkeypatch.setattr(tasks, "get_graphql_client", fake_get_graphql_client)

    response = client.get(
        "/tasks/",
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 200
    assert graphql_client.calls[0]["variables"] == {
        "query": {
            "offset": 0,
            "limit": tasks.DEFAULT_TASK_LIMIT,
        }
    }


def test_list_tasks_rejects_limit_above_api_cap(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[tasks.get_current_user] = _test_user
    client = TestClient(app)
    graphql_client = _FakeGraphQLClient()

    async def fake_get_graphql_client():
        return graphql_client

    monkeypatch.setattr(tasks, "get_graphql_client", fake_get_graphql_client)

    response = client.get(
        "/tasks/",
        params={"limit": "201"},
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 422
    assert graphql_client.calls == []


def test_delete_task_uses_non_idempotent_graphql_retry_profile(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[tasks.get_current_user] = _test_user
    client = TestClient(app)
    graphql_client = _FakeGraphQLClient({"deleteTask": {"task": {"uuid": "task-a"}}})

    async def fake_get_graphql_client():
        return graphql_client

    monkeypatch.setattr(tasks, "get_graphql_client", fake_get_graphql_client)

    response = client.delete(
        "/tasks/task-a",
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"success": True, "uuid": "task-a"}
    assert graphql_client.calls == [
        {
            "operation_name": "DeleteTask",
            "query": tasks.DELETE_TASK_MUTATION,
            "variables": {"input": {"uuid": "task-a"}},
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": False,
            },
        }
    ]


def test_get_task_returns_404_when_graphql_task_is_null(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[tasks.get_current_user] = _test_user
    client = TestClient(app)
    graphql_client = _FakeGraphQLClient({"task": None})

    async def fake_get_graphql_client():
        return graphql_client

    monkeypatch.setattr(tasks, "get_graphql_client", fake_get_graphql_client)

    response = client.get(
        "/tasks/task-missing",
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"
