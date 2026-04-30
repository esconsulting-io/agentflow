from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.endpoints import _artifact_scheduled_task, artifacts
from app.middleware.auth0_middleware import Auth0User
from framework.database.base import ArtifactData


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(artifacts.router)
    app.dependency_overrides[artifacts.get_current_user] = current_user_dependency
    return app


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _artifact(
    *,
    artifact_id: str,
    content: dict,
    artifact_type: str = "draft_email",
    state: dict | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id="conv_123",
        artifact_type=artifact_type,
        content=content,
        state=state or {},
        created_by_part_id="call_1",
        updated_by_part_id="auth0|user_123",
        created_at=now,
        updated_at=now,
    )


def test_update_artifact_content_returns_404_when_artifact_missing():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_content_for_user",
        new=AsyncMock(return_value=None),
    ) as update_mock:
        response = client.patch(
            "/artifacts/art_missing/content",
            json={"content": {"subject": "Updated subject"}},
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact art_missing not found"
    update_mock.assert_awaited_once_with(
        artifact_id="art_missing",
        content={"subject": "Updated subject"},
        updated_by_part_id="auth0|user_123",
        user_id="auth0|user_123",
    )


def test_update_artifact_content_replaces_content_successfully():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    updated = _artifact(
        artifact_id="art_abc123",
        content={"subject": "New Subject", "body": "New Body"},
    )
    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_content_for_user",
        new=AsyncMock(return_value=updated),
    ) as update_mock:
        response = client.patch(
            "/artifacts/art_abc123/content",
            json={"content": {"subject": "New Subject", "body": "New Body"}},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "art_abc123"
    assert payload["content"] == {"subject": "New Subject", "body": "New Body"}
    assert payload["updated_by_part_id"] == "auth0|user_123"
    update_mock.assert_awaited_once_with(
        artifact_id="art_abc123",
        content={"subject": "New Subject", "body": "New Body"},
        updated_by_part_id="auth0|user_123",
        user_id="auth0|user_123",
    )


def test_update_artifact_content_enforces_auth_and_uses_authenticated_user_for_attribution():
    def _unauthorized():
        raise HTTPException(status_code=401, detail="Unauthorized")

    unauthorized_app = _build_test_app(_unauthorized)
    unauthorized_client = TestClient(unauthorized_app)

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_content_for_user",
        new=AsyncMock(),
    ) as unauthorized_update_mock:
        unauthorized_response = unauthorized_client.patch(
            "/artifacts/art_unauthorized/content",
            json={"content": {"subject": "Should not update"}},
        )

    assert unauthorized_response.status_code == 401
    unauthorized_update_mock.assert_not_awaited()

    authorized_app = _build_test_app(_test_user)
    authorized_client = TestClient(authorized_app)
    updated = _artifact(artifact_id="art_authz", content={"subject": "Updated"})

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_content_for_user",
        new=AsyncMock(return_value=updated),
    ) as authorized_update_mock:
        authorized_response = authorized_client.patch(
            "/artifacts/art_authz/content",
            json={"content": {"subject": "Updated", "updated_by_part_id": "ignored"}},
        )

    assert authorized_response.status_code == 200
    authorized_update_mock.assert_awaited_once()
    assert authorized_update_mock.await_args.kwargs["updated_by_part_id"] == "auth0|user_123"
    assert authorized_update_mock.await_args.kwargs["user_id"] == "auth0|user_123"


def test_update_artifact_state_uses_atomic_previous_state_for_action_context():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated = _artifact(
        artifact_id="art_state_sent",
        content={"subject": "Hello"},
        state={"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_for_user_with_previous",
            new=AsyncMock(return_value=(updated, {"sent": False})),
        ) as update_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ) as write_context_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}},
        )

    assert response.status_code == 200
    assert response.json()["state"] == {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}
    update_mock.assert_awaited_once_with(
        artifact_id="art_state_sent",
        state={"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
        user_id="auth0|user_123",
    )
    write_context_mock.assert_awaited_once_with(updated, {"sent": False}, updated.state)


def test_write_action_context_propagates_persistence_errors():
    """W3.1b: ``_write_action_context_if_transitioned`` must not swallow DB errors.

    Previously a ``RuntimeError`` / ``OSError`` from the context-writer was
    logged as a warning and discarded, leaving the UI and agent state out of
    sync without any signal. The contract is now: raise and let the request
    handler surface a 500.
    """
    import asyncio

    import pytest

    from framework.artifacts import Artifact as ArtifactEntry

    updated = _artifact(
        artifact_id="art_state_fail",
        content={"subject": "Hello"},
        state={"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
    )

    spec = ArtifactEntry(
        id="draft_email",
        name="draft_email",
        description="Email draft",
        label="Email draft",
        icon="mail",
        body="",
        default_status="draft",
        streaming_status="",
        actions={"sent": "sent_at"},
        supports_streaming=True,
        display_mode="panel",
        summarizer_name="email_summarizer",
    )

    with (
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=spec),
        ),
        patch.object(
            artifacts,
            "get_database",
            new=AsyncMock(return_value=object()),
        ),
        patch.object(
            artifacts,
            "get_summarizer",
            return_value=lambda _content: {"subject": "Hello"},
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        pytest.raises(RuntimeError, match="db down"),
    ):
        asyncio.run(
            artifacts._write_action_context_if_transitioned(
                updated,
                {"sent": False},
                updated.state,
            )
        )


def test_write_action_context_fires_on_truthy_to_falsy_transition():
    """An undo-transition (truthy→falsy) must also write a system_context part.

    Example: user marks a draft as sent, then unsends it. The agent needs
    to see both flips so its model of ``state.sent`` stays accurate.
    """
    import asyncio

    from framework.artifacts import Artifact as ArtifactEntry

    updated = _artifact(
        artifact_id="art_state_unsent",
        content={"subject": "Hello"},
        state={"sent": False, "sent_at": None},
    )

    spec = ArtifactEntry(
        id="draft_email",
        name="draft_email",
        description="Email draft",
        label="Email draft",
        icon="mail",
        body="",
        default_status="draft",
        streaming_status="",
        actions={"sent": "sent_at"},
        supports_streaming=True,
        display_mode="panel",
        summarizer_name="email_summarizer",
    )

    with (
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=spec),
        ),
        patch.object(
            artifacts,
            "get_database",
            new=AsyncMock(return_value=object()),
        ),
        patch.object(
            artifacts,
            "get_summarizer",
            return_value=lambda _content: {"subject": "Hello"},
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(),
        ) as write_mock,
    ):
        asyncio.run(
            artifacts._write_action_context_if_transitioned(
                updated,
                {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
                updated.state,
            )
        )

    write_mock.assert_awaited_once()
    call_kwargs = write_mock.await_args.kwargs
    assert call_kwargs["action_name"] == "sent"
    assert '"value": false' in call_kwargs["summary"]
    assert call_kwargs["timestamp"] is None  # new_state has sent_at=None → no at="" attr


def test_write_action_context_skips_no_change():
    """When nothing flipped, no write fires — guards against noise in the
    context timeline when a PATCH updates unrelated state fields.
    """
    import asyncio

    from framework.artifacts import Artifact as ArtifactEntry

    updated = _artifact(
        artifact_id="art_state_noop",
        content={"subject": "Hello"},
        state={"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
    )

    spec = ArtifactEntry(
        id="draft_email",
        name="draft_email",
        description="Email draft",
        label="Email draft",
        icon="mail",
        body="",
        default_status="draft",
        streaming_status="",
        actions={"sent": "sent_at"},
        supports_streaming=True,
        display_mode="panel",
        summarizer_name="email_summarizer",
    )

    with (
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=spec),
        ),
        patch.object(
            artifacts,
            "get_database",
            new=AsyncMock(return_value=object()),
        ),
        patch.object(
            artifacts,
            "get_summarizer",
            return_value=lambda _content: {"subject": "Hello"},
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(),
        ) as write_mock,
    ):
        asyncio.run(
            artifacts._write_action_context_if_transitioned(
                updated,
                {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
                updated.state,
            )
        )

    write_mock.assert_not_awaited()


def test_create_task_from_artifact_is_one_shot_when_already_created():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_task_done",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={"created": True, "task_uuid": "task_123"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_task_done/create-task",
            json={"name": "Follow up"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Task has already been created from this draft"
    assert payload["task_uuid"] == "task_123"
    execute_graphql_mock.assert_not_awaited()


def test_create_task_from_artifact_returns_in_progress_when_creating():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    in_progress = _artifact(
        artifact_id="art_task_creating",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={"creating": True, "creating_at": datetime.now(timezone.utc).isoformat()},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=in_progress),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_task_creating/create-task",
            json={"name": "Follow up"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Task creation is already in progress for this draft"
    execute_graphql_mock.assert_not_awaited()


def test_create_task_from_artifact_rejects_blank_record_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_task_record",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as update_state_mock,
        patch.object(
            artifacts,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_task_record/create-task",
            json={
                "name": "Follow up",
                "record": {"id": "   ", "name": "Acme", "type": "account"},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Task record id is required"
    execute_graphql_mock.assert_not_awaited()
    assert update_state_mock.await_count >= 2  # creating=true then creating=false


def test_create_task_from_artifact_sets_creating_and_created_states():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_task_new",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={},
    )
    created = _artifact(
        artifact_id="art_task_new",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={"created": True, "task_uuid": "task_abc123", "creating": False},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as update_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(created, {})),
        ) as update_state_with_previous_mock,
        patch.object(
            artifacts,
            "execute_graphql",
            new=AsyncMock(
                return_value={
                    "newTask": {
                        "task": {
                            "uuid": "task_abc123",
                            "name": "Follow up",
                            "dueAt": None,
                        }
                    }
                }
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_task_new/create-task",
            json={
                "name": "Follow up",
                "description": "Call customer",
                "assignees": [{"userId": "user_1", "email": "owner@example.com"}],
                "record": {"id": "acc_1", "name": "Acme", "type": "account"},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["task_uuid"] == "task_abc123"
    execute_graphql_mock.assert_awaited_once()
    graphql_input = execute_graphql_mock.await_args.args[2]["input"]
    assert graphql_input == {
        "name": "Follow up",
        "source": "syncly",
        "order": 0,
        "description": "Call customer",
        "assignees": ["user_1"],
        "recordType": "Account",
        "recordUuid": "acc_1",
    }

    state_updates = [call.args[1] for call in update_state_mock.await_args_list]
    assert any(update.get("creating") is True for update in state_updates)
    update_state_with_previous_mock.assert_awaited_once()
    created_call = update_state_with_previous_mock.await_args.args
    assert created_call[0] == "art_task_new"
    assert created_call[1]["created"] is True
    assert created_call[1]["task_uuid"] == "task_abc123"
    assert created_call[1]["creating"] is False


def test_upsert_scheduled_task_from_artifact_persists_scheduled_state():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_sched_new",
        artifact_type="draft_scheduled_task",
        content={"name": "Follow up", "instructions": "Check pipeline health."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_scheduled_task,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as update_state_mock,
        patch.object(
            _artifact_scheduled_task,
            "execute_graphql",
            new=AsyncMock(
                return_value={
                    "upsertAgentScheduledTask": {
                        "uuid": "sched_abc123",
                        "name": "Follow up",
                        "instructions": "Check pipeline health.",
                        "scheduleKind": "RECURRING",
                        "schedule": "0 9 * * 1-5",
                        "timezone": "America/New_York",
                        "active": True,
                        "lastRunAt": None,
                        "nextRunAt": "2026-03-09T13:00:00Z",
                        "lastError": None,
                        "updatedAt": "2026-03-07T12:00:00Z",
                    }
                }
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_sched_new/scheduled-task",
            json={
                "name": "Follow up",
                "instructions": "Check pipeline health.",
                "scheduleKind": "RECURRING",
                "schedule": "0 9 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["scheduled_task_uuid"] == "sched_abc123"
    execute_graphql_mock.assert_awaited_once()
    graphql_input = execute_graphql_mock.await_args.args[2]["input"]
    assert graphql_input == {
        "conversationId": "conv_123",
        "name": "Follow up",
        "instructions": "Check pipeline health.",
        "scheduleKind": "RECURRING",
        "schedule": "0 9 * * 1-5",
        "timezone": "America/New_York",
    }
    update_state_mock.assert_awaited_once_with(
        "art_sched_new",
        {
            "scheduled": True,
            "deleted": False,
            "scheduled_task_uuid": "sched_abc123",
            "active": True,
            "last_run_at": None,
            "next_run_at": "2026-03-09T13:00:00Z",
            "last_error": None,
            "schedule_kind": "RECURRING",
            "scheduled_task_updated_at": "2026-03-07T12:00:00Z",
        },
    )


def test_toggle_scheduled_task_from_artifact_updates_active_state():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_sched_toggle",
        artifact_type="draft_scheduled_task",
        content={"name": "Follow up", "instructions": "Check pipeline health."},
        state={"scheduled_task_uuid": "sched_toggle_123", "active": True},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_scheduled_task,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as update_state_mock,
        patch.object(
            _artifact_scheduled_task,
            "execute_graphql",
            new=AsyncMock(
                return_value={
                    "toggleAgentScheduledTaskActive": {
                        "uuid": "sched_toggle_123",
                        "name": "Follow up",
                        "instructions": "Check pipeline health.",
                        "scheduleKind": "RECURRING",
                        "schedule": "0 9 * * 1-5",
                        "timezone": "America/New_York",
                        "active": False,
                        "lastRunAt": None,
                        "nextRunAt": "2026-03-09T13:00:00Z",
                        "lastError": None,
                        "updatedAt": "2026-03-07T12:05:00Z",
                    }
                }
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_sched_toggle/scheduled-task/active",
            json={"active": False},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["active"] is False
    execute_graphql_mock.assert_awaited_once_with(
        "ToggleAgentScheduledTaskActive",
        _artifact_scheduled_task.TOGGLE_AGENT_SCHEDULED_TASK_ACTIVE_MUTATION,
        {"uuid": "sched_toggle_123", "active": False},
        tool_name="toggle_scheduled_task_from_artifact",
    )
    update_state_mock.assert_awaited_once()
    assert update_state_mock.await_args.args[1]["active"] is False


def test_delete_scheduled_task_from_artifact_marks_artifact_deleted():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_sched_delete",
        artifact_type="draft_scheduled_task",
        content={"name": "Follow up", "instructions": "Check pipeline health."},
        state={"scheduled_task_uuid": "sched_delete_123", "active": True},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_scheduled_task,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as update_state_mock,
        patch.object(
            _artifact_scheduled_task,
            "execute_graphql",
            new=AsyncMock(return_value={"deleteAgentScheduledTask": True}),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.delete("/artifacts/art_sched_delete/scheduled-task")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    execute_graphql_mock.assert_awaited_once_with(
        "DeleteAgentScheduledTask",
        _artifact_scheduled_task.DELETE_AGENT_SCHEDULED_TASK_MUTATION,
        {"uuid": "sched_delete_123"},
        tool_name="delete_scheduled_task_from_artifact",
    )
    update_state_mock.assert_awaited_once_with(
        "art_sched_delete",
        {
            "scheduled": False,
            "deleted": True,
            "active": False,
            "scheduled_task_uuid": None,
            "last_run_at": None,
            "next_run_at": None,
            "last_error": None,
        },
    )


def _tasks_table_spec():
    """Build an Artifact spec for ``tasks_table`` for use in endpoint tests.

    Mirrors the production registration in ``artifacts/tasks_table/ARTIFACT.py``:
    action names live in ``event_actions`` (resolved via ``get_event_actions``),
    not in the state-diff ``actions`` dict. Tests using this helper must also
    patch ``artifacts.get_event_actions`` so the endpoint's allowlist check
    exercises the production code path.
    """
    from framework.artifacts import Artifact as ArtifactEntry

    return ArtifactEntry(
        id="tasks_table",
        name="tasks_table",
        description="A live view of existing tasks the user can edit inline.",
        label="Tasks",
        icon="checklist",
        body="",
        default_status="Draft",
        streaming_status="Loading",
        actions={},
        supports_streaming=False,
        display_mode="panel",
        summarizer_name="tasks_table",
    )


_TASKS_TABLE_EVENT_ACTIONS = frozenset({"task_created", "task_updated", "task_deleted"})


def test_record_artifact_action_returns_404_when_artifact_missing():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(
            "/artifacts/art_missing/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_1",
                "summary": {"task_uuid": "t1"},
            },
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact art_missing not found"


def test_record_artifact_action_rejects_malformed_action_name():
    """Pydantic pattern rejects uppercase / whitespace / special chars before the handler runs."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_any/action",
        json={"actionName": "Task Updated", "eventId": "evt_1", "summary": {}},
    )

    assert response.status_code == 422
    # Pydantic echoes the offending field path in the error.
    assert any("action_name" in str(err) or "actionName" in str(err) for err in response.json()["detail"])


def test_record_artifact_action_rejects_empty_event_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_any/action",
        json={"actionName": "task_updated", "eventId": "", "summary": {}},
    )

    assert response.status_code == 422
    assert any("event_id" in str(err) or "eventId" in str(err) for err in response.json()["detail"])


def test_record_artifact_action_rejects_overlong_event_id():
    """Guards ``conversation_parts.id`` (VARCHAR 255) against unbounded client input."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_any/action",
        json={
            "actionName": "task_updated",
            "eventId": "a" * 200,
            "summary": {},
        },
    )

    assert response.status_code == 422


def test_record_artifact_action_rejects_malformed_at_timestamp():
    """``at`` is interpolated into XML attr — reject characters that would break it."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_any/action",
        json={
            "actionName": "task_updated",
            "eventId": "evt_1",
            "summary": {},
            "at": 'not a timestamp" />',
        },
    )

    assert response.status_code == 422


def test_record_artifact_action_rejects_undeclared_action():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={"taskUuids": ["t1"]},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts,
            "get_database",
            new=AsyncMock(return_value=object()),
        ),
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_tasks_table_spec()),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=_TASKS_TABLE_EVENT_ACTIONS,
        ),
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_unknown",
                "eventId": "evt_1",
                "summary": {"task_uuid": "t1"},
            },
        )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "task_unknown" in detail
    assert "tasks_table" in detail


def test_record_artifact_action_writes_per_event_system_context_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={"taskUuids": ["t1", "t2"]},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ) as acl_mock,
        patch.object(
            artifacts,
            "get_database",
            new=AsyncMock(return_value=object()),
        ),
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_tasks_table_spec()),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=_TASKS_TABLE_EVENT_ACTIONS,
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value="ctx_action_art_tt_1_task_updated_evt_42"),
        ) as write_mock,
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_42",
                "summary": {
                    "task_uuid": "t1",
                    "task_name": "Follow up",
                    "fields_changed": ["priority"],
                },
                "at": "2026-04-24T12:00:00Z",
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "part_id": "ctx_action_art_tt_1_task_updated_evt_42",
    }
    acl_mock.assert_awaited_once_with("conv_123", "auth0|user_123")
    write_mock.assert_awaited_once()
    kwargs = write_mock.await_args.kwargs
    assert kwargs["artifact_id"] == "art_tt_1"
    assert kwargs["artifact_type"] == "tasks_table"
    assert kwargs["action_name"] == "task_updated"
    assert kwargs["unique_suffix"] == "evt_42"
    assert kwargs["timestamp"] == "2026-04-24T12:00:00Z"
    assert kwargs["label"] == "Tasks"
    # Summary is JSON-serialized so the agent sees it verbatim.
    import json as _json

    assert _json.loads(kwargs["summary"]) == {
        "task_uuid": "t1",
        "task_name": "Follow up",
        "fields_changed": ["priority"],
    }


def test_record_artifact_action_requires_authentication():
    def _unauthorized():
        raise HTTPException(status_code=401, detail="Unauthorized")

    app = _build_test_app(_unauthorized)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_mock:
        response = client.post(
            "/artifacts/art_any/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_1",
                "summary": {"task_uuid": "t1"},
            },
        )

    assert response.status_code == 401
    get_mock.assert_not_awaited()


def test_record_artifact_action_returns_404_for_internal_artifact_types():
    """Internal artifact types must not leak through the endpoint."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    internal_artifact = _artifact(
        artifact_id="art_internal_1",
        artifact_type="internal_scratch",
        content={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=internal_artifact),
        ),
        patch.object(
            artifacts.ArtifactService,
            "is_internal_artifact_type",
            return_value=True,
        ),
    ):
        response = client.post(
            "/artifacts/art_internal_1/action",
            json={"actionName": "task_updated", "eventId": "evt_1", "summary": {}},
        )

    assert response.status_code == 404


def test_record_artifact_action_returns_500_when_spec_not_registered():
    """If the artifact exists but its type isn't in the tenant catalog, the
    endpoint surfaces a 500 (server-side inconsistency) rather than silently
    writing an un-routable system_context part."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(artifacts, "_lookup_artifact", new=AsyncMock(return_value=None)),
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={"actionName": "task_updated", "eventId": "evt_1", "summary": {}},
        )

    assert response.status_code == 500
    assert "not registered" in response.json()["detail"]


def test_record_artifact_action_rejects_oversize_summary():
    """Authenticated users cannot blow up every subsequent turn's replay."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={},
    )

    huge = "x" * (17 * 1024)
    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_tasks_table_spec()),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=_TASKS_TABLE_EVENT_ACTIONS,
        ),
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_1",
                "summary": {"blob": huge},
            },
        )

    assert response.status_code == 413


def test_record_artifact_action_size_limit_counts_utf8_bytes_not_chars():
    """Multi-byte chars (CJK/emoji) must not bypass the byte-cap by paying 1 char per code point.

    Each ``あ`` is 3 bytes UTF-8; 6_000 of them → 18_000 bytes (> 16 KB) but
    only 6_000 chars (< 16 KB), so a char-based check would let it through.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={},
    )

    multibyte_blob = "あ" * 6_000  # 6_000 chars, 18_000 bytes UTF-8
    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_tasks_table_spec()),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=_TASKS_TABLE_EVENT_ACTIONS,
        ),
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_1",
                "summary": {"blob": multibyte_blob},
            },
        )

    assert response.status_code == 413


def test_record_artifact_action_accepts_event_only_action_names():
    """``event_actions`` registered via the decorator allowlist action names
    that are intentionally absent from the state-diff ``actions`` dict."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_tt_1",
        artifact_type="tasks_table",
        content={},
    )
    # Spec with NO state-diff actions — the event-only path must still accept
    # the action name via ``get_event_actions``.
    from framework.artifacts import Artifact as ArtifactEntry

    spec_empty_actions = ArtifactEntry(
        id="tasks_table",
        name="tasks_table",
        description="A live view",
        label="Tasks",
        icon="checklist",
        body="",
        default_status="Loaded",
        streaming_status="Loading",
        actions={},
        supports_streaming=False,
        display_mode="panel",
        summarizer_name="tasks_table",
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=existing),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=spec_empty_actions),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=frozenset({"task_created", "task_updated", "task_deleted"}),
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value="ctx_action_art_tt_1_task_updated_evt_99"),
        ) as write_mock,
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_99",
                "summary": {"task_uuid": "t1"},
            },
        )

    assert response.status_code == 200
    write_mock.assert_awaited_once()
