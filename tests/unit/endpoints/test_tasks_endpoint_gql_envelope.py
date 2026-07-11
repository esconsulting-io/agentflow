from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import pytest

from app.endpoints import tasks
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.exceptions import ToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tasks-user"),
        email="tasks-user@example.com",
        tenant_name="tenant-a",
    )


def _credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="user-token")


class _FakeGraphQLClient:
    def __init__(self, response: Any | None = None, error: Exception | None = None) -> None:
        self.response = {} if response is None else response
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "operation_name": operation_name,
                "query": query,
                "variables": variables,
                "kwargs": kwargs,
            }
        )
        if self.error is not None:
            raise self.error
        return self.response


class _SequenceGraphQLClient:
    def __init__(self, responses: list[Any | Exception]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "operation_name": operation_name,
                "query": query,
                "variables": variables,
                "kwargs": kwargs,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


async def _install_graphql_client(
    monkeypatch: pytest.MonkeyPatch,
    client: _FakeGraphQLClient | _SequenceGraphQLClient | None,
) -> None:
    async def _get_graphql_client() -> _FakeGraphQLClient | _SequenceGraphQLClient | None:
        return client

    monkeypatch.setattr(tasks, "get_graphql_client", _get_graphql_client)


@pytest.mark.asyncio
async def test_list_tasks_returns_normalized_data_and_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    response = {
        "tasks": {
            "data": [{"uuid": "task-123"}],
            "pagination": {"offset": 2, "limit": 5, "total": 9},
        }
    }
    client = _FakeGraphQLClient(response=response)
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.list_tasks(
        completed=False,
        offset=2,
        limit=5,
        task_uuids=["task-123"],
        sort_field="dueDate",
        sort_order="desc",
        user=_user(),
        credentials=_credentials(),
    )

    assert result == {"data": [{"uuid": "task-123"}], "pagination": {"offset": 2, "limit": 5, "total": 9}}
    assert client.calls[0]["operation_name"] == "TasksQuery"
    assert client.calls[0]["variables"] == {
        "query": {
            "offset": 2,
            "limit": 5,
            "completed": False,
            "uuids": ["task-123"],
            "sorting": {"field": "dueDate", "order": "desc"},
        }
    }
    assert client.calls[0]["kwargs"]["idempotent"] is True


@pytest.mark.asyncio
async def test_list_tasks_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_list_tasks_returns_502_with_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream list failed", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to fetch tasks from GraphQL API: upstream list failed"


@pytest.mark.asyncio
async def test_list_tasks_returns_502_with_unexpected_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=RuntimeError("socket exploded token=supersecret"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to fetch tasks from GraphQL API: unexpected error"


@pytest.mark.asyncio
async def test_list_tasks_returns_graphql_errors_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"errors": [{"message": "list failed token=supersecret"}]})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task list failed: list failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_list_tasks_rejects_response_without_tasks_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"viewer": {"uuid": "user-1"}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task list response missing tasks payload"


@pytest.mark.asyncio
async def test_list_tasks_rejects_response_without_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"tasks": {"data": []}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.list_tasks(user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task list response missing pagination"


@pytest.mark.asyncio
async def test_create_task_returns_normalized_task(monkeypatch: pytest.MonkeyPatch) -> None:
    task = {"uuid": "task-123", "name": "Follow up"}
    client = _FakeGraphQLClient(response={"newTask": {"task": task}})
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.create_task(
        tasks.CreateTaskRequest(
            name="Follow up",
            description="Send notes",
            dueAt="2026-07-08T12:00:00Z",
            priority="high",
            assignee_user_ids=["user-1"],
            record_type="account",
            record_uuid="account-1",
            meeting_uuid="meeting-1",
            is_agenda=True,
            is_follow_up=False,
        ),
        user=_user(),
        credentials=_credentials(),
    )

    assert result == {"task": task}
    assert client.calls[0]["operation_name"] == "NewTask"
    assert client.calls[0]["variables"] == {
        "input": {
            "order": 0,
            "name": "Follow up",
            "source": "syncly",
            "priority": "high",
            "description": "Send notes",
            "dueAt": "2026-07-08T12:00:00Z",
            "assignees": ["user-1"],
            "recordType": "account",
            "recordUuid": "account-1",
            "meetingUuid": "meeting-1",
            "isAgenda": True,
            "isFollowUp": False,
        }
    }


@pytest.mark.asyncio
async def test_create_task_rejects_response_without_task_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"newTask": {"ok": True}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.create_task(tasks.CreateTaskRequest(name="Follow up"), user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task payload"


@pytest.mark.asyncio
async def test_create_task_rejects_response_without_task_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"newTask": {"task": {"name": "Follow up"}}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.create_task(tasks.CreateTaskRequest(name="Follow up"), user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task uuid"


@pytest.mark.asyncio
async def test_create_task_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.create_task(tasks.CreateTaskRequest(name="Follow up"), user=_user(), credentials=None)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_create_task_returns_502_with_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream create failed", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.create_task(tasks.CreateTaskRequest(name="Follow up"), user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to create task: upstream create failed"


@pytest.mark.asyncio
async def test_get_task_returns_task_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    task = {"uuid": "task-123", "name": "Follow up"}
    client = _FakeGraphQLClient(response={"task": task})
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.get_task("task-123", user=_user(), credentials=_credentials())

    assert result == {"task": task}
    assert client.calls[0]["operation_name"] == "Task"
    assert client.calls[0]["query"] == tasks.DIRECT_GET_TASK_QUERY
    assert client.calls[0]["variables"] == {"uuid": "task-123"}
    assert client.calls[0]["kwargs"]["idempotent"] is True


@pytest.mark.asyncio
async def test_get_task_rejects_malformed_graphql_response(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response=["not-a-task-envelope"])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task lookup returned a malformed response"


@pytest.mark.asyncio
async def test_get_task_returns_graphql_errors_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"errors": [{"message": "lookup failed token=supersecret"}]})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task lookup failed: lookup failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_get_task_rejects_response_without_task_field(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"viewer": {"uuid": "user-1"}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task lookup response missing task field"


@pytest.mark.asyncio
async def test_get_task_rejects_response_with_mismatched_task_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"task": {"uuid": "task-999", "name": "Wrong task"}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task lookup response uuid mismatch"


@pytest.mark.asyncio
async def test_get_task_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_get_task_returns_502_with_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream get failed", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.get_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to fetch task: upstream get failed"


@pytest.mark.asyncio
async def test_update_task_single_mutation_returns_normalized_task(monkeypatch: pytest.MonkeyPatch) -> None:
    mutation_task = {"uuid": "task-123", "name": "Renamed"}
    task = {"uuid": "task-123", "name": "Renamed", "priority": "medium"}
    client = _SequenceGraphQLClient(responses=[{"changeTaskName": {"task": mutation_task}}, {"task": task}])
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.update_task(
        "task-123",
        tasks.UpdateTaskRequest(name="Renamed"),
        user=_user(),
        credentials=_credentials(),
    )

    assert result == {"task": task}
    assert client.calls == [
        {
            "operation_name": "ChangeTaskName",
            "query": tasks.CHANGE_TASK_NAME_MUTATION,
            "variables": {"input": {"uuid": "task-123", "name": "Renamed"}},
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": False,
            },
        },
        {
            "operation_name": "Task",
            "query": tasks.DIRECT_GET_TASK_QUERY,
            "variables": {"uuid": "task-123"},
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": True,
            },
        },
    ]


@pytest.mark.asyncio
async def test_update_task_single_mutation_prefers_declared_response_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_task = {"uuid": "task-123", "name": "Renamed"}
    unrelated_task = {"uuid": "task-999", "name": "Wrong task"}
    client = _SequenceGraphQLClient(
        responses=[
            {
                "unrelatedMutation": {"task": unrelated_task},
                "changeTaskName": {"task": expected_task},
            },
            {"task": expected_task},
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.update_task(
        "task-123",
        tasks.UpdateTaskRequest(name="Renamed"),
        user=_user(),
        credentials=_credentials(),
    )

    assert result == {"task": expected_task}
    assert client.calls[0]["operation_name"] == "ChangeTaskName"


@pytest.mark.asyncio
async def test_update_task_rejects_unrelated_task_payload_without_declared_response_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(responses=[{"unrelatedMutation": {"task": {"uuid": "task-999"}}}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task payload"


@pytest.mark.asyncio
async def test_update_task_rejects_empty_single_mutation_response(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _SequenceGraphQLClient(responses=[{}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task payload"


@pytest.mark.asyncio
async def test_update_task_rejects_single_mutation_response_without_task_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(responses=[{"changeTaskName": {"ok": True}}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task payload"


@pytest.mark.asyncio
async def test_update_task_rejects_single_mutation_response_with_mismatched_task_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(responses=[{"changeTaskName": {"task": {"uuid": "task-999"}}}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response uuid mismatch"
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_update_task_returns_graphql_errors_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _SequenceGraphQLClient(responses=[{"errors": [{"message": "priority failed token=supersecret"}]}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation failed: priority failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_update_task_formats_graphql_error_without_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _SequenceGraphQLClient(responses=[{"errors": [{"code": "BAD_USER_INPUT"}]}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation failed: {'code': 'BAD_USER_INPUT'}"


@pytest.mark.asyncio
async def test_update_task_formats_scalar_graphql_error_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _SequenceGraphQLClient(responses=[{"errors": "priority failed token=supersecret"}])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation failed: priority failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_update_task_formats_tuple_graphql_errors_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _SequenceGraphQLClient(
        responses=[{"errors": ({"message": "first failed token=supersecret"}, "second failed")}]
    )
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation failed: first failed token=[REDACTED]; second failed"


@pytest.mark.asyncio
async def test_update_task_rejects_empty_update_body(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"shouldNotRun": True})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(),
            user=_user(),
            credentials=_credentials(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "No fields provided to update"
    assert client.calls == []


@pytest.mark.asyncio
async def test_update_task_multiple_mutations_returns_final_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name_task = {"uuid": "task-123", "name": "Renamed"}
    priority_task = {"uuid": "task-123", "priority": "high"}
    current_task = {"uuid": "task-123", "name": "Renamed", "priority": "high"}
    client = _SequenceGraphQLClient(
        responses=[
            {"changeTaskName": {"task": name_task}},
            {"changeTaskPriority": {"task": priority_task}},
            {"task": current_task},
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.update_task(
        "task-123",
        tasks.UpdateTaskRequest(name="Renamed", priority="high"),
        user=_user(),
        credentials=_credentials(),
    )

    assert result == {"task": current_task}
    assert [call["operation_name"] for call in client.calls] == ["ChangeTaskName", "ChangeTaskPriority", "Task"]
    assert [call["variables"] for call in client.calls] == [
        {"input": {"uuid": "task-123", "name": "Renamed"}},
        {"input": {"uuid": "task-123", "priority": "high"}},
        {"uuid": "task-123"},
    ]


@pytest.mark.asyncio
async def test_update_task_returns_404_when_final_task_lookup_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(
        responses=[
            {"changeTaskName": {"task": {"uuid": "task-123", "name": "Renamed"}}},
            {"task": None},
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Task not found; applied_fields=name"


@pytest.mark.asyncio
async def test_update_task_reports_applied_fields_when_final_task_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(
        responses=[
            {"changeTaskName": {"task": {"uuid": "task-123", "name": "Renamed"}}},
            ToolError("lookup failed token=supersecret", tool_name="graphql_client"),
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to fetch updated task: lookup failed token=[REDACTED]; applied_fields=name"


@pytest.mark.asyncio
async def test_update_task_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_update_task_stops_before_later_mutations_when_one_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(responses=[ToolError("name failed token=supersecret", tool_name="graphql_client")])
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed", priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to update task: name failed token=[REDACTED]"
    assert [call["operation_name"] for call in client.calls] == ["ChangeTaskName"]


@pytest.mark.asyncio
async def test_update_task_redacts_partial_failure_tool_error_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(
        responses=[
            {"changeTaskName": {"task": {"uuid": "task-123", "name": "Renamed"}}},
            ToolError("priority failed token=supersecret", tool_name="graphql_client"),
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed", priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to update task: priority failed token=[REDACTED]; applied_fields=name"


@pytest.mark.asyncio
async def test_update_task_reraises_direct_partial_failure_http_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SequenceGraphQLClient(
        responses=[
            {"changeTaskName": {"task": {"uuid": "task-123", "name": "Renamed"}}},
            HTTPException(status_code=409, detail="priority conflict"),
        ]
    )
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed", priority="high"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "priority conflict; applied_fields=name"


@pytest.mark.asyncio
async def test_update_task_returns_502_with_redacted_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream update failed token=supersecret", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.update_task(
            "task-123",
            tasks.UpdateTaskRequest(name="Renamed"),
            user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to update task: upstream update failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_toggle_task_returns_normalized_task_and_forwards_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = {"uuid": "task-123", "completed": True}
    client = _FakeGraphQLClient(response={"toggleTask": {"task": task}})
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.toggle_task("task-123", user=_user(), credentials=_credentials())

    assert result == {"task": task}
    assert client.calls == [
        {
            "operation_name": "ToggleTask",
            "query": tasks.TOGGLE_TASK_MUTATION,
            "variables": {"input": {"uuid": "task-123"}},
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": False,
            },
        }
    ]


@pytest.mark.asyncio
async def test_toggle_task_rejects_response_without_task_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"toggleTask": {"ok": True}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.toggle_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response missing task payload"


@pytest.mark.asyncio
async def test_toggle_task_rejects_response_with_mismatched_task_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"toggleTask": {"task": {"uuid": "task-999"}}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.toggle_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation response uuid mismatch"


@pytest.mark.asyncio
async def test_toggle_task_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.toggle_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_toggle_task_returns_502_with_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream toggle failed", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.toggle_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to toggle task: upstream toggle failed"


@pytest.mark.asyncio
async def test_delete_task_returns_success_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = {"deleteTask": {"task": {"uuid": "task-123"}}}
    client = _FakeGraphQLClient(response=response)
    await _install_graphql_client(monkeypatch, client)

    result = await tasks.delete_task("task-123", user=_user(), credentials=_credentials())

    assert result == {"success": True, "uuid": "task-123"}
    assert client.calls == [
        {
            "operation_name": "DeleteTask",
            "query": tasks.DELETE_TASK_MUTATION,
            "variables": {"input": {"uuid": "task-123"}},
            "kwargs": {
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": False,
            },
        }
    ]


@pytest.mark.asyncio
async def test_delete_task_rejects_response_without_deleted_task_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeGraphQLClient(response={"deleteTask": {"ok": True}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task deletion response missing deleted task payload"


@pytest.mark.asyncio
async def test_delete_task_rejects_response_without_deleted_task_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeGraphQLClient(response={"deleteTask": {"task": {"name": "Deleted"}}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task deletion response missing task uuid"


@pytest.mark.asyncio
async def test_delete_task_rejects_response_with_mismatched_deleted_task_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeGraphQLClient(response={"deleteTask": {"task": {"uuid": "task-999"}}})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task deletion response uuid mismatch"


@pytest.mark.asyncio
async def test_delete_task_returns_graphql_errors_with_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(response={"errors": [{"message": "delete failed token=supersecret"}]})
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Task mutation failed: delete failed token=[REDACTED]"


@pytest.mark.asyncio
async def test_delete_task_returns_503_when_graphql_client_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _install_graphql_client(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "GraphQL client not available"


@pytest.mark.asyncio
async def test_delete_task_returns_502_with_tool_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeGraphQLClient(error=ToolError("upstream delete failed", tool_name="graphql_client"))
    await _install_graphql_client(monkeypatch, client)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.delete_task("task-123", user=_user(), credentials=None)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Failed to delete task: upstream delete failed"
