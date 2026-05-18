from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints import _artifact_agent_automation, _artifact_scheduled_task, artifacts
from app.middleware.auth0_middleware import Auth0User
from framework.database.base import ArtifactData
from framework.exceptions import ToolError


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


def test_update_artifact_state_returns_400_for_server_managed_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_for_user_with_previous",
            new=AsyncMock(
                side_effect=artifacts.ArtifactStatePermissionError(
                    "draft_agent_automation",
                    ["automation_id"],
                )
            ),
        ) as update_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ) as write_context_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"automation_id": "journey_123"}},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "message": "State keys are server-managed for artifact type 'draft_agent_automation': automation_id.",
        "forbidden_keys": ["automation_id"],
    }
    update_mock.assert_awaited_once_with(
        artifact_id="art_state_sent",
        state={"automation_id": "journey_123"},
        user_id="auth0|user_123",
    )
    write_context_mock.assert_not_awaited()


def test_write_action_context_propagates_unexpected_errors():
    """Programming / payload-building errors above the ``add_system_event_part``
    write must still propagate.

    ``write_artifact_action_part`` swallows DB-write failures internally
    (best-effort LLM-context bookkeeping — see
    ``test_write_artifact_action_part_swallows_db_errors`` in
    ``tests/unit/framework/test_context_writer.py``), but if the caller-side
    payload construction itself blows up, the request handler still surfaces
    a 500 rather than silently dropping the action.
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
        in_progress_status="",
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
    """An undo-transition (truthy→falsy) must also write a system event.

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
        in_progress_status="",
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
        in_progress_status="",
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
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ) as update_state_if_matches_mock,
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
    # Atomic creating=true claim, then creating=false clear on the validation failure.
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("creating") is True
    assert any(call.args[1].get("creating") is False for call in update_state_mock.await_args_list)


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
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ) as update_state_if_matches_mock,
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

    update_state_if_matches_mock.assert_awaited_once()
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("creating") is True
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


def test_create_agent_automation_from_artifact_persists_automation_state_and_omits_empty_tools():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_new",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as clear_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(side_effect=[(draft, {}), (draft, {})]),
        ) as update_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                side_effect=[
                    {"journeys": []},
                    {
                        "createJourneyWithGraph": {
                            "uuid": "journey_auto_123",
                            "name": "Daily summary",
                            "status": "DRAFT",
                            "activeVersion": 0,
                            "metadata": {"source_artifact_id": "art_auto_new"},
                        }
                    },
                    {
                        "upsertEntryTrigger": {
                            "uuid": "trigger_auto_123",
                            "key": "agent-automation-schedule",
                            "type": "SCHEDULE",
                            "active": True,
                            "nextExecutionAt": None,
                        }
                    },
                    {
                        "publishJourney": {
                            "uuid": "journey_auto_123",
                            "name": "Daily summary",
                            "status": "ACTIVE",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_new"},
                        }
                    },
                    {
                        "entryTriggers": [
                            {
                                "uuid": "trigger_auto_123",
                                "key": "agent-automation-schedule",
                                "type": "SCHEDULE",
                                "active": True,
                                "nextExecutionAt": "2026-03-09T13:00:00Z",
                            }
                        ]
                    },
                ]
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto_new/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
                "runImmediately": True,
                "selectedTools": [],
                "knowledgeBases": ["kb_sales"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["journey_uuid"] == "journey_auto_123"
    assert execute_graphql_mock.await_count == 5
    create_call = execute_graphql_mock.await_args_list[1]
    create_input = create_call.args[2]["input"]
    node_config = create_input["nodes"][0]["config"]
    assert "selected_tools" not in node_config
    assert create_input == {
        "name": "Daily summary",
        "objectType": "schedule",
        "workflowType": "AGENTIC_PLAYBOOK",
        "metadata": {
            "automation_source": "agentflow_artifact",
            "source_conversation_id": "conv_123",
            "source_artifact_id": "art_auto_new",
            "bootstrapNodeKey": "agent_chat",
            "bootstrapNodeType": "agentflow_chat",
            "workflowType": "AGENTIC_PLAYBOOK",
            "graphMode": "single_hidden_node",
        },
        "nodes": [
            {
                "key": "agent_chat",
                "nodeType": "agentflow_chat",
                "name": "Agent Request",
                "description": "Runs the agent request",
                "icon": "forum",
                "config": {
                    "prompt_template": "Summarize my day.",
                    "voice": "default",
                    "style": "default",
                    "title_template": "Daily summary",
                    "type": "agentic_playbook",
                    "user_id": "auth0|user_123",
                    "source_ref": {
                        "automationSource": "agentflow_artifact",
                        "playbookName": "Daily summary",
                        "sourceConversationId": "conv_123",
                        "sourceArtifactId": "art_auto_new",
                        "workflowType": "AGENTIC_PLAYBOOK",
                    },
                    "knowledge_bases": ["kb_sales"],
                },
            }
        ],
        "edges": [],
    }
    trigger_input = execute_graphql_mock.await_args_list[2].args[2]["input"]
    publish_variables = execute_graphql_mock.await_args_list[3].args[2]
    assert publish_variables == {
        "uuid": "journey_auto_123",
        "throwOnTriggerSyncError": True,
    }
    assert trigger_input == {
        "journeyUuid": "journey_auto_123",
        "key": "agent-automation-schedule",
        "name": "Schedule",
        "type": "SCHEDULE",
        "active": True,
        "triggerConfig": {
            "runImmediately": True,
            "userId": "auth0|user_123",
            "sourceRef": {
                "automationSource": "agentflow_artifact",
                "playbookName": "Daily summary",
                "sourceConversationId": "conv_123",
                "sourceArtifactId": "art_auto_new",
                "workflowType": "AGENTIC_PLAYBOOK",
                "playbookUuid": "journey_auto_123",
            },
        },
        "deduplication": "always",
        "schedule": "0 8 * * 1-5",
        "timezone": "America/New_York",
    }
    assert update_state_mock.await_count == 2
    assert update_state_mock.await_args_list[0].args[0] == "art_auto_new"
    assert update_state_mock.await_args_list[0].args[1]["automation_creating"] is True
    assert update_state_mock.await_args_list[1].args == (
        "art_auto_new",
        {
            "automation_id": "journey_auto_123",
            "status": "active",
            "automation_created": True,
            "automation_creating": False,
            "automation_creating_at": None,
            "automation_create_failed_at": None,
            "deleted": False,
            "active": True,
            "trigger_id": "trigger_auto_123",
            "next_run_at": "2026-03-09T13:00:00Z",
            "route": "/agentic-playbooks/journey_auto_123",
            "backend_status": "ACTIVE",
            "active_version": 1,
        },
    )
    clear_state_mock.assert_not_awaited()


def test_create_agent_automation_rejects_wrong_artifact_type():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_wrong_auto",
        artifact_type="draft_scheduled_task",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(
            "/artifacts/art_wrong_auto/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 400
    assert "draft_agent_automation" in response.json()["detail"]


def test_create_agent_automation_requires_conversation_access():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_forbidden",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden")),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto_forbidden/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 403


def test_create_agent_automation_surfaces_backend_validation_error_without_state_update():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_invalid",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as clear_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as mark_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(side_effect=ToolError("Invalid timezone 'Mars/Base'", tool_name="graphql_client")),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto_invalid/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "Mars/Base",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Invalid timezone 'Mars/Base'"
    mark_state_mock.assert_awaited_once()
    assert mark_state_mock.await_args.args[1]["automation_creating"] is True
    clear_state_mock.assert_awaited_once()
    assert clear_state_mock.await_args.args[1]["automation_creating"] is False


def test_create_agent_automation_cleans_up_journey_when_publish_trigger_sync_fails():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_publish_fail",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as clear_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as update_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                side_effect=[
                    {"journeys": []},
                    {
                        "createJourneyWithGraph": {
                            "uuid": "journey_auto_publish_fail",
                            "name": "Daily summary",
                            "status": "DRAFT",
                            "activeVersion": 0,
                            "metadata": {"source_artifact_id": "art_auto_publish_fail"},
                        }
                    },
                    {
                        "upsertEntryTrigger": {
                            "uuid": "trigger_auto_publish_fail",
                            "key": "agent-automation-schedule",
                            "type": "SCHEDULE",
                            "active": True,
                            "nextExecutionAt": None,
                        }
                    },
                    ToolError("Redis unavailable", tool_name="graphql_client"),
                    {
                        "journey": {
                            "uuid": "journey_auto_publish_fail",
                            "name": "Daily summary",
                            "objectType": "schedule",
                            "workflowType": "AGENTIC_PLAYBOOK",
                            "status": "ACTIVE",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_publish_fail"},
                        }
                    },
                    {
                        "archiveJourney": {
                            "uuid": "journey_auto_publish_fail",
                            "name": "Daily summary",
                            "status": "ARCHIVED",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_publish_fail"},
                        }
                    },
                ]
            ),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_publish_fail/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
                "runImmediately": True,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Redis unavailable"
    update_state_mock.assert_awaited_once()
    assert update_state_mock.await_args.args[1]["automation_creating"] is True
    assert execute_graphql_mock.await_args_list[3].args[2] == {
        "uuid": "journey_auto_publish_fail",
        "throwOnTriggerSyncError": True,
    }
    assert execute_graphql_mock.await_args_list[5].args[0] == "ArchiveJourney"
    clear_state_mock.assert_awaited_once()
    assert clear_state_mock.await_args.args[1]["automation_creating"] is False


def test_create_agent_automation_returns_in_progress_when_creation_flag_is_fresh():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_in_flight",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={
            "automation_creating": True,
            "automation_creating_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(),
        ) as transient_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_in_flight/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Automation creation is already in progress for this draft"
    transient_state_mock.assert_not_awaited()
    execute_graphql_mock.assert_not_awaited()


def test_create_agent_automation_returns_in_progress_when_atomic_mark_sees_fresh_claim():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_atomic_in_flight",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={},
    )
    existing_claim_at = datetime.now(timezone.utc).isoformat()

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(
                return_value=(
                    draft,
                    {
                        "automation_creating": True,
                        "automation_creating_at": existing_claim_at,
                        "automation_create_failed_at": "2026-03-01T00:00:00+00:00",
                    },
                )
            ),
        ) as mark_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ) as restore_claim_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(),
        ) as clear_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_atomic_in_flight/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Automation creation is already in progress for this draft"
    mark_state_mock.assert_awaited_once()
    restore_claim_mock.assert_awaited_once()
    restore_args = restore_claim_mock.await_args.args
    assert restore_args[0] == "art_auto_atomic_in_flight"
    assert restore_args[1] == {
        "automation_creating": True,
        "automation_creating_at": existing_claim_at,
        "automation_create_failed_at": "2026-03-01T00:00:00+00:00",
    }
    assert restore_args[2]["automation_creating"] is True
    assert isinstance(restore_args[2]["automation_creating_at"], str)
    assert restore_args[2]["automation_creating_at"] != existing_claim_at
    clear_state_mock.assert_not_awaited()
    execute_graphql_mock.assert_not_awaited()


def test_create_agent_automation_discards_stale_draft_playbook_before_retrying_create():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_stale_draft",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={
            "automation_creating": True,
            "automation_creating_at": "2026-01-01T00:00:00+00:00",
        },
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(),
        ) as clear_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(side_effect=[(draft, draft.state), (draft, {})]),
        ) as update_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                side_effect=[
                    {
                        "journeys": [
                            {
                                "uuid": "journey_stale_draft",
                                "name": "Daily summary",
                                "objectType": "schedule",
                                "workflowType": "AGENTIC_PLAYBOOK",
                                "status": "DRAFT",
                                "activeVersion": 0,
                                "metadata": {"source_artifact_id": "art_auto_stale_draft"},
                            }
                        ]
                    },
                    {"entryTriggers": []},
                    {"deleteJourney": True},
                    {
                        "createJourneyWithGraph": {
                            "uuid": "journey_retry",
                            "name": "Daily summary",
                            "status": "DRAFT",
                            "activeVersion": 0,
                            "metadata": {"source_artifact_id": "art_auto_stale_draft"},
                        }
                    },
                    {
                        "upsertEntryTrigger": {
                            "uuid": "trigger_retry",
                            "key": "agent-automation-schedule",
                            "type": "SCHEDULE",
                            "active": True,
                            "nextExecutionAt": None,
                        }
                    },
                    {
                        "publishJourney": {
                            "uuid": "journey_retry",
                            "name": "Daily summary",
                            "status": "ACTIVE",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_stale_draft"},
                        }
                    },
                    {
                        "entryTriggers": [
                            {
                                "uuid": "trigger_retry",
                                "key": "agent-automation-schedule",
                                "type": "SCHEDULE",
                                "active": True,
                                "nextExecutionAt": "2026-03-09T13:00:00Z",
                            }
                        ]
                    },
                ]
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto_stale_draft/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["journey_uuid"] == "journey_retry"
    assert execute_graphql_mock.await_args_list[2].args[0] == "DeleteJourney"
    assert execute_graphql_mock.await_args_list[3].args[0] == "CreateJourneyWithGraph"
    assert update_state_mock.await_count == 2
    clear_state_mock.assert_not_awaited()


def test_create_agent_automation_archives_active_playbook_without_owned_trigger_before_retrying_create():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_active_missing_trigger",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={
            "automation_creating": True,
            "automation_creating_at": "2026-01-01T00:00:00+00:00",
        },
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(),
        ) as clear_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(side_effect=[(draft, draft.state), (draft, {})]),
        ) as update_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                side_effect=[
                    {
                        "journeys": [
                            {
                                "uuid": "journey_missing_trigger",
                                "name": "Daily summary",
                                "objectType": "schedule",
                                "workflowType": "AGENTIC_PLAYBOOK",
                                "status": "ACTIVE",
                                "activeVersion": 1,
                                "metadata": {"source_artifact_id": "art_auto_active_missing_trigger"},
                            }
                        ]
                    },
                    {
                        "entryTriggers": [
                            {
                                "uuid": "trigger_unowned",
                                "key": "manual-schedule",
                                "type": "SCHEDULE",
                                "active": True,
                                "nextExecutionAt": "2026-03-09T13:00:00Z",
                            }
                        ]
                    },
                    {
                        "archiveJourney": {
                            "uuid": "journey_missing_trigger",
                            "name": "Daily summary",
                            "status": "ARCHIVED",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_active_missing_trigger"},
                        }
                    },
                    {
                        "createJourneyWithGraph": {
                            "uuid": "journey_retry",
                            "name": "Daily summary",
                            "status": "DRAFT",
                            "activeVersion": 0,
                            "metadata": {"source_artifact_id": "art_auto_active_missing_trigger"},
                        }
                    },
                    {
                        "upsertEntryTrigger": {
                            "uuid": "trigger_retry",
                            "key": "agent-automation-schedule",
                            "type": "SCHEDULE",
                            "active": True,
                            "nextExecutionAt": None,
                        }
                    },
                    {
                        "publishJourney": {
                            "uuid": "journey_retry",
                            "name": "Daily summary",
                            "status": "ACTIVE",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_active_missing_trigger"},
                        }
                    },
                    {
                        "entryTriggers": [
                            {
                                "uuid": "trigger_retry",
                                "key": "agent-automation-schedule",
                                "type": "SCHEDULE",
                                "active": True,
                                "nextExecutionAt": "2026-03-09T13:00:00Z",
                            }
                        ]
                    },
                ]
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto_active_missing_trigger/agent-automation",
            json={
                "name": "Daily summary",
                "instructions": "Summarize my day.",
                "schedule": "0 8 * * 1-5",
                "timezone": "America/New_York",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["journey_uuid"] == "journey_retry"
    assert execute_graphql_mock.await_args_list[2].args[0] == "ArchiveJourney"
    assert execute_graphql_mock.await_args_list[3].args[0] == "CreateJourneyWithGraph"
    assert update_state_mock.await_count == 2
    clear_state_mock.assert_not_awaited()


def test_toggle_agent_automation_does_not_fall_back_to_unowned_schedule_trigger():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_missing_owned_trigger",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={"automation_id": "journey_auto_123", "active": True},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                return_value={
                    "entryTriggers": [
                        {
                            "uuid": "other_schedule_trigger",
                            "key": "someone-elses-schedule",
                            "type": "SCHEDULE",
                            "active": True,
                            "nextExecutionAt": "2026-03-09T13:00:00Z",
                        }
                    ]
                }
            ),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_missing_owned_trigger/agent-automation/active",
            json={"active": False},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Automation schedule was not found"
    execute_graphql_mock.assert_awaited_once()


def test_agent_automation_blank_automation_id_is_missing():
    assert _artifact_agent_automation._clean_state_id("  ") is None


def test_toggle_agent_automation_rejects_invalid_artifact_state_without_backend_call():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_invalid_state",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={"journey_uuid": "journey_auto_123", "trigger_uuid": "trigger_auto_123"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(),
        ) as execute_graphql_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_invalid_state/agent-automation/active",
            json={"active": False},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Artifact art_auto_invalid_state has invalid automation state"
    execute_graphql_mock.assert_not_awaited()


def test_toggle_and_delete_agent_automation_from_artifact():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_auto_existing",
        artifact_type="draft_agent_automation",
        content={"name": "Daily summary", "instructions": "Summarize my day."},
        state={"automation_id": "journey_auto_123", "active": True, "active_version": 1},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            _artifact_agent_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(draft, {})),
        ) as update_state_mock,
        patch.object(
            _artifact_agent_automation,
            "execute_graphql",
            new=AsyncMock(
                side_effect=[
                    {
                        "entryTriggers": [
                            {
                                "uuid": "trigger_auto_123",
                                "key": "agent-automation-schedule",
                                "type": "SCHEDULE",
                                "active": True,
                                "nextExecutionAt": "2026-03-09T13:00:00Z",
                            }
                        ]
                    },
                    {
                        "toggleTriggerActive": {
                            "uuid": "trigger_auto_123",
                            "key": "agent-automation-schedule",
                            "type": "SCHEDULE",
                            "active": False,
                            "nextExecutionAt": None,
                        }
                    },
                    {
                        "journey": {
                            "uuid": "journey_auto_123",
                            "name": "Daily summary",
                            "objectType": "schedule",
                            "workflowType": "AGENTIC_PLAYBOOK",
                            "status": "ACTIVE",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_existing"},
                        }
                    },
                    {
                        "archiveJourney": {
                            "uuid": "journey_auto_123",
                            "name": "Daily summary",
                            "status": "ARCHIVED",
                            "activeVersion": 1,
                            "metadata": {"source_artifact_id": "art_auto_existing"},
                        }
                    },
                ]
            ),
        ) as execute_graphql_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        toggle_response = client.post(
            "/artifacts/art_auto_existing/agent-automation/active",
            json={"active": False},
        )
        delete_response = client.delete("/artifacts/art_auto_existing/agent-automation")

    assert toggle_response.status_code == 200
    assert toggle_response.json()["active"] is False
    assert delete_response.status_code == 200
    assert delete_response.json()["success"] is True
    assert execute_graphql_mock.await_count == 4
    assert execute_graphql_mock.await_args_list[1].args[2] == {
        "triggerId": "trigger_auto_123",
        "active": False,
    }
    assert execute_graphql_mock.await_args_list[3].args[2] == {"uuid": "journey_auto_123"}
    update_state_calls = [call.args for call in update_state_mock.await_args_list]
    assert update_state_calls[0][1]["active"] is False
    assert update_state_calls[0][1]["status"] == "paused"
    assert update_state_calls[0][1]["backend_status"] == "ACTIVE"
    assert update_state_calls[0][1]["active_version"] == 1
    assert update_state_calls[1][1] == {
        "automation_id": None,
        "status": "deleted",
        "automation_created": False,
        "automation_creating": False,
        "automation_creating_at": None,
        "automation_create_failed_at": None,
        "deleted": True,
        "active": False,
        "trigger_id": None,
        "next_run_at": None,
        "route": None,
        "backend_status": None,
        "active_version": None,
    }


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
        in_progress_status="Loading",
        actions={},
        supports_streaming=False,
        display_mode="panel",
        summarizer_name="tasks_table",
    )


_TASKS_TABLE_EVENT_ACTIONS = frozenset({"task_created", "task_updated", "task_deleted"})


class _TaskUpdatedSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_uuid: str = Field(min_length=1)
    task_name: str | None = None
    fields_changed: list[str] = Field(default_factory=list)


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


def test_record_artifact_action_writes_per_event_system_event_part():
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
        "triggers_follow_up": False,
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


def test_record_artifact_action_returns_200_when_system_event_write_fails():
    """``write_artifact_action_part`` swallows ``add_system_event_part``
    failures internally so a DB hiccup on the best-effort LLM-context
    event doesn't turn a successful user-action into a 500.

    Patches the underlying ``ConversationService.add_system_event_part``
    to raise — the real ``write_artifact_action_part`` runs and absorbs
    the error, the endpoint still returns 200 with the deterministic
    ``part_id``.
    """
    from framework.artifacts import Artifact as ArtifactEntry
    from framework.services.conversation_service import ConversationService

    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_email_resilient",
        artifact_type="draft_email",
        content={"subject": "Hi"},
    )

    async def _raise(**_kwargs):
        raise RuntimeError("db down")

    draft_email_spec = ArtifactEntry(
        id="draft_email",
        name="draft_email",
        description="Email draft",
        label="Email",
        icon="mail",
        body="",
        default_status="draft",
        in_progress_status="",
        actions={"sent": "sent_at"},
        supports_streaming=True,
        display_mode="panel",
        summarizer_name="email_summarizer",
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
            new=AsyncMock(return_value=draft_email_spec),
        ),
        patch.object(
            artifacts,
            "get_event_actions",
            return_value=frozenset(),
        ),
        patch.object(
            ConversationService,
            "add_system_event_part",
            new=_raise,
        ),
    ):
        response = client.post(
            "/artifacts/art_email_resilient/action",
            json={
                "actionName": "sent",
                "eventId": "evt_1",
                "summary": {"to": "alice@example.com"},
                "at": "2026-04-24T12:00:00Z",
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    # part_id is content-addressed so it's returned even when the underlying
    # write fails — callers (e.g. follow-up queueing) keep a stable handle.
    assert body["part_id"] == "ctx_action_art_email_resilient_sent_evt_1"


def test_record_artifact_action_rejects_invalid_declared_event_summary():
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
        patch.object(
            artifacts,
            "get_event_schema",
            return_value=_TaskUpdatedSummary,
        ),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value="should_not_write"),
        ) as write_mock,
    ):
        response = client.post(
            "/artifacts/art_tt_1/action",
            json={
                "actionName": "task_updated",
                "eventId": "evt_42",
                "summary": {"task_name": "Missing uuid"},
            },
        )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "declared schema" in detail["message"]
    assert any("task_uuid" in str(error) for error in detail["errors"])
    write_mock.assert_not_awaited()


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
    writing an un-routable system event."""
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
        in_progress_status="Loading",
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


def test_schedule_meeting_from_artifact_returns_404_when_artifact_missing():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(
            "/artifacts/art_missing/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact art_missing not found"


def test_schedule_meeting_from_artifact_rejects_non_meeting_invite_artifact():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    wrong_type = _artifact(
        artifact_id="art_wrong_type",
        artifact_type="draft_email",
        content={"subject": "Hi"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=wrong_type),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(
            "/artifacts/art_wrong_type/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 400
    assert "draft_meeting_invite" in response.json()["detail"]


def test_schedule_meeting_from_artifact_rejects_blank_name():
    """Empty / whitespace-only meeting names must 400 before ``create_meeting`` runs.

    Mirrors the sibling ``create_task_from_artifact`` rejection — without
    this guard the SPA could accidentally create blank-titled calendar
    invites if a user clears the name field before clicking schedule.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_blank",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(),
        ) as create_meeting_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_blank/schedule-meeting",
            json={
                "name": "   ",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Meeting name is required"
    create_meeting_mock.assert_not_awaited()


def test_schedule_meeting_from_artifact_is_idempotent_when_already_scheduled():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    already_scheduled = _artifact(
        artifact_id="art_meeting_done",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_existing",
            "meeting_link": "https://meet.example.com/existing",
        },
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=already_scheduled),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(),
        ) as create_meeting_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_done/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Meeting has already been scheduled from this draft"
    assert payload["meeting_uuid"] == "meeting_existing"
    assert payload["meeting_link"] == "https://meet.example.com/existing"
    create_meeting_mock.assert_not_awaited()


def test_schedule_meeting_from_artifact_calls_create_meeting_and_persists_state():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_new",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_new",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_abc123",
            "meeting_link": "https://meet.example.com/xyz",
        },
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(
                return_value={
                    "meeting": {
                        "uuid": "meeting_abc123",
                        "name": "Sync",
                        "meeting_link": "https://meet.example.com/xyz",
                    },
                }
            ),
        ) as create_meeting_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ) as update_state_if_matches_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(scheduled, {})),
        ) as update_state_with_previous_mock,
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ) as write_action_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_new/schedule-meeting",
            json={
                "name": "Sync edited",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
                "timezone": "America/New_York",
                "description": "Quarterly check-in",
                "attendeeEmails": ["a@example.com", "b@example.com"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["meeting_uuid"] == "meeting_abc123"
    assert payload["meeting_link"] == "https://meet.example.com/xyz"

    create_meeting_mock.assert_awaited_once_with(
        name="Sync edited",
        startDateTime="2026-05-04T15:00:00Z",
        endDateTime="2026-05-04T15:30:00Z",
        timezone="America/New_York",
        description="Quarterly check-in",
        attendeeEmails=["a@example.com", "b@example.com"],
        attachments=None,
    )

    # The ``scheduling=True`` claim is an atomic compare-and-set so two
    # concurrent clicks cannot both observe ``scheduled=False`` and each fire
    # a calendar invite even across worker processes (the per-artifact
    # ``asyncio.Lock`` only guards a single process).
    update_state_if_matches_mock.assert_awaited_once()
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("scheduling") is True

    update_state_with_previous_mock.assert_awaited_once()
    state_args = update_state_with_previous_mock.await_args.args
    assert state_args[0] == "art_meeting_new"
    state_delta = state_args[1]
    assert state_delta["scheduled"] is True
    assert state_delta["scheduling"] is False
    assert state_delta["meeting_uuid"] == "meeting_abc123"
    assert state_delta["meeting_link"] == "https://meet.example.com/xyz"
    assert "scheduled_at" in state_delta

    # ``state.scheduled`` flipping false→true is what the SPA's
    # ``MeetingSchedulerTag.vue`` watcher uses to render the post-schedule
    # view; the action-context write is what teaches the agent the user
    # confirmed the invite. Both must fire.
    write_action_mock.assert_awaited_once()


def test_schedule_meeting_passes_artifact_attachments_to_create_meeting():
    """``artifact.content.attachments`` (materialized to ``file_id`` by the
    streaming middleware) must flow through to ``create_meeting`` so the
    GraphQL ``NewMeetingInput.attachments`` field is populated.

    The endpoint reads from the artifact (server-authoritative), not the
    request body, so a SPA that echoes the field or omits it cannot bypass
    the middleware's access-checked materialization.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    attachments_payload = [
        {"file_id": "file_abc", "name": "Q1 Plan.pdf"},
        {"file_id": "file_def", "name": "Roadmap.docx"},
    ]
    draft = _artifact(
        artifact_id="art_meeting_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync", "attachments": attachments_payload},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync", "attachments": attachments_payload},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_attach_1",
            "meeting_link": "https://meet.example.com/abc",
        },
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(
                return_value={
                    "meeting": {
                        "uuid": "meeting_attach_1",
                        "name": "Sync",
                        "meeting_link": "https://meet.example.com/abc",
                    },
                }
            ),
        ) as create_meeting_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(scheduled, {})),
        ),
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_attach/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200, response.json()
    create_meeting_mock.assert_awaited_once()
    kwargs = create_meeting_mock.await_args.kwargs
    assert kwargs["attachments"] == attachments_payload


def test_schedule_meeting_handles_missing_attachments_on_artifact():
    """An artifact without ``content.attachments`` keeps the original
    ``attachments=None`` passthrough — behavior is unchanged for drafts
    that the agent emitted before attachment support landed.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_no_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_no_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_no_attach_1",
            "meeting_link": None,
        },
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(
                return_value={
                    "meeting": {"uuid": "meeting_no_attach_1", "name": "Sync"},
                }
            ),
        ) as create_meeting_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(scheduled, {})),
        ),
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_no_attach/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200, response.json()
    create_meeting_mock.assert_awaited_once()
    assert create_meeting_mock.await_args.kwargs["attachments"] is None


def test_schedule_meeting_ignores_non_list_attachments_on_artifact():
    """Malformed ``content.attachments`` (e.g. a dict or string) collapses
    to ``None`` rather than 500-ing the request. Belt-and-suspenders for
    drafts that bypass the middleware materializer.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_bad_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync", "attachments": "not-a-list"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_bad_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync", "attachments": "not-a-list"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_bad_attach_1",
            "meeting_link": None,
        },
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(return_value={"meeting": {"uuid": "meeting_bad_attach_1", "name": "Sync"}}),
        ) as create_meeting_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(scheduled, {})),
        ),
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_bad_attach/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200, response.json()
    create_meeting_mock.assert_awaited_once()
    assert create_meeting_mock.await_args.kwargs["attachments"] is None


def test_schedule_meeting_request_accepts_attachments_in_body():
    """The Pydantic model accepts ``attachments`` from the SPA payload so
    it's not silently dropped by validation. The server still reads from
    ``artifact.content`` as the authoritative source, but the field on
    the request must not 4xx — the SPA echoes it for symmetry with the
    artifact content shape.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_body_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_body_attach",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_body_attach_1",
            "meeting_link": None,
        },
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(return_value={"meeting": {"uuid": "meeting_body_attach_1", "name": "Sync"}}),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(return_value=(scheduled, {})),
        ),
        patch.object(
            artifacts,
            "_write_action_context_if_transitioned",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_body_attach/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
                "attachments": [{"file_id": "file_body", "name": "Body.pdf"}],
            },
        )

    assert response.status_code == 200, response.json()


def test_schedule_meeting_from_artifact_seeds_tool_context_for_create_meeting_under_web_request():
    """Regression for the same ContextVar split PR #560 fixed.

    ``execute_graphql`` (called by ``create_meeting``) reads
    ``framework.context.tool_context.current_tenant_id``. The auth
    middleware only sets ``framework.database.connection._current_tenant``,
    so a web-request handler that forgets to seed the tool-context vars
    would silently lose the tenant before the calendar mutation fires.

    This test simulates the production split: clear the tool-context
    tenant, set only the database-connection tenant, then assert the
    handler reseeds ``current_tenant_id`` from ``Auth0User.tenant_name``
    before ``create_meeting`` is invoked.
    """
    from framework.context.tool_context import (
        clear_context,
        current_tenant_id as _tool_tenant_var,
    )
    from framework.database.connection import set_current_tenant

    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_ctx",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_ctx",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={
            "scheduled": True,
            "meeting_uuid": "meeting_ctx_1",
            "meeting_link": None,
        },
    )

    captured: dict[str, str | None] = {}

    async def _capture_tenant(**kwargs):
        captured["tenant_id"] = _tool_tenant_var.get()
        return {"meeting": {"uuid": "meeting_ctx_1", "name": kwargs.get("name")}}

    clear_context()
    db_tenant_token = set_current_tenant("tenant-a")
    try:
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
            patch(
                "tools.meetings.meetings_tools.create_meeting",
                new=AsyncMock(side_effect=_capture_tenant),
            ) as create_meeting_mock,
            patch.object(
                artifacts.ArtifactService,
                "update_artifact_state",
                new=AsyncMock(return_value=draft),
            ),
            patch.object(
                artifacts.ArtifactService,
                "update_artifact_state_if_matches",
                new=AsyncMock(return_value=(draft, {}, True)),
            ),
            patch.object(
                artifacts.ArtifactService,
                "update_artifact_state_with_previous",
                new=AsyncMock(return_value=(scheduled, {})),
            ),
            patch.object(
                artifacts,
                "_write_action_context_if_transitioned",
                new=AsyncMock(),
            ),
        ):
            response = client.post(
                "/artifacts/art_meeting_ctx/schedule-meeting",
                json={
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00Z",
                    "endDateTime": "2026-05-04T15:30:00Z",
                },
            )
    finally:
        from framework.database.connection import _current_tenant

        _current_tenant.reset(db_tenant_token)
        clear_context()

    assert response.status_code == 200, response.json()
    create_meeting_mock.assert_awaited_once()
    assert captured["tenant_id"] == "tenant-a", (
        "Endpoint must seed framework.context.tool_context.current_tenant_id "
        "before invoking create_meeting; web-request middleware only sets the "
        "database-connection ContextVar."
    )


def test_schedule_meeting_from_artifact_returns_error_on_missing_meeting_uuid():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_bad",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(return_value={"meeting": {"uuid": "   "}}),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as update_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ) as update_state_if_matches_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_with_previous",
            new=AsyncMock(),
        ) as update_state_with_previous_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_bad/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert "missing meeting UUID" in payload["error"]
    # ``scheduled``-state write is gated on a valid meeting UUID; without one
    # the action context (and the SPA's post-schedule view) must NOT flip.
    update_state_with_previous_mock.assert_not_awaited()
    # The mid-flight ``scheduling`` flag must be cleared so a retry with a
    # fresh ``create_meeting`` response isn't blocked by a stale flag.
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("scheduling") is True
    state_updates = [call.args[1] for call in update_state_mock.await_args_list]
    assert any(update.get("scheduling") is False for update in state_updates)


def test_schedule_meeting_from_artifact_returns_in_progress_when_scheduling():
    """Mid-flight ``scheduling`` flag short-circuits a concurrent click.

    Mirrors ``test_create_task_from_artifact_returns_in_progress_when_creating``
    — even with the per-artifact lock, the persisted ``scheduling`` flag is
    the cross-process guard against duplicate calendar invites if a second
    request lands on a different worker after the first set the flag.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    in_progress = _artifact(
        artifact_id="art_meeting_in_flight",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={"scheduling": True, "scheduling_at": datetime.now(timezone.utc).isoformat()},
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
        patch(
            "tools.meetings.meetings_tools.create_meeting",
            new=AsyncMock(),
        ) as create_meeting_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_in_flight/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "Meeting scheduling is already in progress for this draft"
    create_meeting_mock.assert_not_awaited()
