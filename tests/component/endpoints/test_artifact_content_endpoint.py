from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints import _artifact_automation, artifacts
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(artifacts.router)
    app.dependency_overrides[artifacts.get_current_user] = current_user_dependency
    return app


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _test_service() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|artifact-reader", kind="service"),
        tenant_name="tenant-a",
        name="Artifact Reader Service",
    )


def test_list_artifacts_rejects_service_principal_with_canonical_id():
    app = _build_test_app(_test_service)
    client = TestClient(app)

    with patch.object(artifacts.ArtifactService, "list_artifacts_for_user", new=AsyncMock()) as list_mock:
        response = client.get("/artifacts")

    assert response.status_code == 403
    assert response.json()["detail"] == "Artifact listing requires a user principal"
    list_mock.assert_not_awaited()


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
        updated_by_part_id=canonical_test_user_id("auth0|user_123"),
        created_at=now,
        updated_at=now,
    )


def _artifact_action_result(
    artifact: ArtifactData | None,
    *part_ids: str,
) -> tuple[ArtifactData | None, list[dict[str, str]]]:
    return artifact, [{"part_id": part_id} for part_id in part_ids]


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
        updated_by_part_id=canonical_test_user_id("auth0|user_123"),
        user_id=canonical_test_user_id("auth0|user_123"),
        expected_version=None,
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
    assert payload["updated_by_part_id"] == canonical_test_user_id("auth0|user_123")
    update_mock.assert_awaited_once_with(
        artifact_id="art_abc123",
        content={"subject": "New Subject", "body": "New Body"},
        updated_by_part_id=canonical_test_user_id("auth0|user_123"),
        user_id=canonical_test_user_id("auth0|user_123"),
        expected_version=None,
    )


def test_download_report_passes_conversation_id_to_docx_export():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    report = _artifact(
        artifact_id="art_report",
        artifact_type="report",
        content={"title": "Pipeline Report", "content": "See ![chart](attachment:file-chart)"},
    )

    with (
        patch.object(artifacts.ArtifactService, "get_artifact", new=AsyncMock(return_value=report)),
        patch.object(artifacts, "require_conversation_access", new=AsyncMock()) as access_mock,
        patch("framework.services.docx_export.markdown_to_docx", new=AsyncMock(return_value=b"docx")) as export_mock,
    ):
        response = client.get("/artifacts/art_report/download?format=docx")

    assert response.status_code == 200
    assert response.content == b"docx"
    access_mock.assert_awaited_once_with("conv_123", canonical_test_user_id("auth0|user_123"))
    export_mock.assert_awaited_once_with(
        "See ![chart](attachment:file-chart)",
        title="Pipeline Report",
        tenant="tenant-a",
        conversation_id="conv_123",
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
    assert authorized_update_mock.await_args.kwargs["updated_by_part_id"] == canonical_test_user_id("auth0|user_123")
    assert authorized_update_mock.await_args.kwargs["user_id"] == canonical_test_user_id("auth0|user_123")
    assert authorized_update_mock.await_args.kwargs["expected_version"] is None


def test_update_artifact_content_maps_expected_version_conflict_to_409():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_content_for_user",
        new=AsyncMock(
            side_effect=OptimisticLockError("Optimistic lock failed: artifact art_abc123 version is 2, expected 1")
        ),
    ) as update_mock:
        response = client.patch(
            "/artifacts/art_abc123/content",
            json={"content": {"version": 1, "subject": "Updated"}, "expectedVersion": 1},
        )

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Optimistic lock failed:")
    update_mock.assert_awaited_once_with(
        artifact_id="art_abc123",
        content={"version": 1, "subject": "Updated"},
        updated_by_part_id=canonical_test_user_id("auth0|user_123"),
        user_id=canonical_test_user_id("auth0|user_123"),
        expected_version=1,
    )


def test_update_artifact_state_uses_user_state_service():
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
            "update_artifact_state_for_user_with_action_events",
            new=AsyncMock(return_value=_artifact_action_result(updated, "ctx_action_art_state_sent_sent")),
        ) as update_mock,
        patch.object(
            artifacts, "_queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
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
        user_id=canonical_test_user_id("auth0|user_123"),
    )
    queue_goal_progress_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        user_id=canonical_test_user_id("auth0|user_123"),
        artifact_action_part_id="ctx_action_art_state_sent_sent",
    )


def test_update_artifact_state_does_not_fail_when_goal_progress_enqueue_fails():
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
            "update_artifact_state_for_user_with_action_events",
            new=AsyncMock(return_value=_artifact_action_result(updated, "ctx_action_art_state_sent_sent")),
        ) as update_mock,
        patch.object(
            artifacts,
            "_queue_goal_progress_after_artifact_action",
            new=AsyncMock(side_effect=SQLAlchemyError("outbox unavailable")),
        ) as queue_goal_progress_mock,
        patch.object(artifacts, "safe_increment") as safe_increment_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}},
        )

    assert response.status_code == 200
    assert response.json()["state"] == {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}
    update_mock.assert_awaited_once()
    queue_goal_progress_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        user_id=canonical_test_user_id("auth0|user_123"),
        artifact_action_part_id="ctx_action_art_state_sent_sent",
    )
    safe_increment_mock.assert_called_once_with(
        "artifact.goal_progress.enqueue_failed",
        tags=["source:state_patch"],
    )


def test_update_artifact_state_returns_400_for_server_managed_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_for_user_with_action_events",
            new=AsyncMock(
                side_effect=artifacts.ArtifactStatePermissionError(
                    "automation",
                    ["last_operation"],
                )
            ),
        ) as update_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"last_operation": "pause"}},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "message": "State keys are server-managed for artifact type 'automation': last_operation.",
        "forbidden_keys": ["last_operation"],
    }
    update_mock.assert_awaited_once_with(
        artifact_id="art_state_sent",
        state={"last_operation": "pause"},
        user_id=canonical_test_user_id("auth0|user_123"),
    )


def test_update_artifact_state_rejects_oversized_patch():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_state_for_user_with_action_events",
        new=AsyncMock(),
    ) as update_mock:
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"note": "x" * (16 * 1024)}},
        )

    assert response.status_code == 413
    update_mock.assert_not_awaited()


def test_update_artifact_state_rejects_multibyte_payload_over_byte_limit():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "update_artifact_state_for_user_with_action_events",
        new=AsyncMock(),
    ) as update_mock:
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"note": "\u20ac" * 6000}},
        )

    assert response.status_code == 413
    update_mock.assert_not_awaited()


def test_update_artifact_state_no_action_events_does_not_queue_goal_progress():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated = _artifact(
        artifact_id="art_state_sent",
        content={"subject": "Hello"},
        state={"reviewed": True},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_for_user_with_action_events",
            new=AsyncMock(return_value=_artifact_action_result(updated)),
        ),
        patch.object(
            artifacts, "_queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"reviewed": True}},
        )

    assert response.status_code == 200
    queue_goal_progress_mock.assert_not_awaited()


def test_record_artifact_action_does_not_fail_when_goal_progress_enqueue_fails():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_choice",
        artifact_type="choice_card",
        content={"title": "Pick one"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(artifacts, "_lookup_artifact", new=AsyncMock(return_value=SimpleNamespace(label="Choice"))),
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=False),
        patch.object(artifacts, "_enforce_action_event_count_cap", new=AsyncMock(return_value=True)),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value="ctx_action_art_choice_choice_selected_evt_1"),
        ) as write_action_mock,
        patch.object(artifacts, "resolve_review_marker_for_action", new=AsyncMock()) as resolve_marker_mock,
        patch.object(
            artifacts,
            "_queue_goal_progress_after_artifact_action",
            new=AsyncMock(side_effect=SQLAlchemyError("outbox unavailable")),
        ) as queue_goal_progress_mock,
        patch.object(artifacts, "safe_increment") as safe_increment_mock,
    ):
        response = client.post(
            "/artifacts/art_choice/action",
            json={
                "actionName": "choice_selected",
                "eventId": "evt_1",
                "summary": {"choice": "A"},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["part_id"] == "ctx_action_art_choice_choice_selected_evt_1"
    assert payload["triggers_follow_up"] is False
    write_action_mock.assert_awaited_once()
    resolve_marker_mock.assert_awaited_once_with(artifact, "choice_selected")
    queue_goal_progress_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        user_id=canonical_test_user_id("auth0|user_123"),
        artifact_action_part_id="ctx_action_art_choice_choice_selected_evt_1",
    )
    safe_increment_mock.assert_called_once_with(
        "artifact.goal_progress.enqueue_failed",
        tags=["source:event_action"],
    )


def test_record_artifact_action_duplicate_event_id_does_not_queue_goal_progress():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_choice",
        artifact_type="choice_card",
        content={"title": "Pick one"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(artifacts, "_lookup_artifact", new=AsyncMock(return_value=SimpleNamespace(label="Choice"))),
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=False),
        patch.object(artifacts, "_enforce_action_event_count_cap", new=AsyncMock(return_value=False)),
        patch.object(artifacts, "write_artifact_action_part", new=AsyncMock()) as write_action_mock,
        patch.object(artifacts, "resolve_review_marker_for_action", new=AsyncMock()) as resolve_marker_mock,
        patch.object(
            artifacts, "_queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
    ):
        response = client.post(
            "/artifacts/art_choice/action",
            json={
                "actionName": "choice_selected",
                "eventId": "evt_1",
                "summary": {"choice": "A"},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["part_id"] == "ctx_action_art_choice_choice_selected_evt_1"
    assert payload["triggers_follow_up"] is False
    assert "follow_up_part_id" not in payload
    write_action_mock.assert_not_awaited()
    resolve_marker_mock.assert_not_awaited()
    queue_goal_progress_mock.assert_not_awaited()


def test_record_artifact_action_duplicate_follow_up_event_id_does_not_queue_artifact_follow_up():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_choice",
        artifact_type="choice_card",
        content={"title": "Pick one"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            artifacts,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(artifacts, "get_database", new=AsyncMock(return_value=object())),
        patch.object(artifacts, "_lookup_artifact", new=AsyncMock(return_value=SimpleNamespace(label="Choice"))),
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=True),
        patch.object(artifacts, "_enforce_action_event_count_cap", new=AsyncMock(return_value=False)),
        patch.object(artifacts, "write_artifact_action_part", new=AsyncMock()) as write_action_mock,
        patch.object(artifacts, "resolve_review_marker_for_action", new=AsyncMock()) as resolve_marker_mock,
        patch.object(artifacts, "_queue_artifact_action_follow_up", new_callable=AsyncMock) as queue_follow_up_mock,
    ):
        response = client.post(
            "/artifacts/art_choice/action",
            json={
                "actionName": "choice_selected",
                "eventId": "evt_1",
                "summary": {"choice": "A"},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["part_id"] == "ctx_action_art_choice_choice_selected_evt_1"
    assert payload["triggers_follow_up"] is True
    assert payload["follow_up_part_id"] == "msg_art_art_choice_choice_selected_evt_1"
    write_action_mock.assert_not_awaited()
    resolve_marker_mock.assert_not_awaited()
    queue_follow_up_mock.assert_not_awaited()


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


def test_create_task_from_artifact_rejects_created_state_without_task_uuid():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    existing = _artifact(
        artifact_id="art_task_done_missing_uuid",
        artifact_type="draft_task",
        content={"name": "Follow up"},
        state={"created": True},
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
            "/artifacts/art_task_done_missing_uuid/create-task",
            json={"name": "Follow up"},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "task_uuid not set in created state"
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
                "record": {"id": "   ", "name": "Acme", "type": "Account"},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Task record id is required"
    execute_graphql_mock.assert_not_awaited()
    update_state_if_matches_mock.assert_not_awaited()
    update_state_mock.assert_not_awaited()


def test_create_task_from_artifact_rejects_padded_due_at():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_task_due_at",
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
            "/artifacts/art_task_due_at/create-task",
            json={"name": "Follow up", "dueAt": " 2026-05-04T15:00:00Z "},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Task dueAt cannot contain surrounding whitespace"
    execute_graphql_mock.assert_not_awaited()
    update_state_if_matches_mock.assert_not_awaited()
    update_state_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("record", "detail"),
    [
        ({"id": "acc_1", "name": "Acme"}, "Task record type is required"),
        (
            {"id": "acc_1", "name": "Acme", "type": "deal"},
            "Task record type must be one of Account, Opportunity, Contact, or Lead",
        ),
        (
            {"id": "acc_1", "name": "Acme", "type": "account"},
            "Task record type must be one of Account, Opportunity, Contact, or Lead",
        ),
        (
            {"id": "acc_1", "name": "Acme", "type": " Account "},
            "Task record type cannot contain surrounding whitespace",
        ),
    ],
)
def test_create_task_from_artifact_rejects_missing_or_invalid_record_type(record: dict[str, str], detail: str):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_task_record_type",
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
            "/artifacts/art_task_record_type/create-task",
            json={"name": "Follow up", "record": record},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == detail
    execute_graphql_mock.assert_not_awaited()
    update_state_if_matches_mock.assert_not_awaited()
    update_state_mock.assert_not_awaited()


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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(created, "ctx_action_art_task_new_created")),
        ) as record_action_state_mock,
        patch.object(
            artifacts, "_queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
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
    ):
        response = client.post(
            "/artifacts/art_task_new/create-task",
            json={
                "name": "Follow up",
                "description": "Call customer",
                "assignees": [{"userId": "user_1", "email": "owner@example.com"}],
                "record": {"id": "acc_1", "name": "Acme", "type": "Account"},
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
    record_action_state_mock.assert_awaited_once()
    created_call = record_action_state_mock.await_args.args
    assert created_call[0] == "art_task_new"
    assert created_call[1]["created"] is True
    assert created_call[1]["task_uuid"] == "task_abc123"
    assert created_call[1]["creating"] is False
    queue_goal_progress_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        user_id=canonical_test_user_id("auth0|user_123"),
        artifact_action_part_id="ctx_action_art_task_new_created",
    )


def test_update_automation_from_artifact_refreshes_backend_owned_snapshot():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"last_operation": "create"},
    )
    automation = {
        "journeyUuid": "journey-123",
        "name": "Updated check-in",
        "status": "ACTIVE",
        "metadata": {
            "automation": {
                "source": {"type": "conversation", "id": "conv_123"},
                "target": {"type": "conversation", "id": "conv_123"},
            }
        },
    }
    updated = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content=automation,
        state={"last_operation": "update", "sync_status": "synced"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            "update_automation_via_api",
            new=AsyncMock(return_value={"message": "Automation updated", "automation": automation}),
        ) as update_api_mock,
        patch.object(
            _artifact_automation,
            "update_automation_artifact",
            new=AsyncMock(return_value=updated),
        ) as update_artifact_mock,
    ):
        response = client.post(
            "/artifacts/art_auto/automation",
            json={"name": "Updated check-in"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["artifactId"] == "art_auto"
    assert payload["automation"] == automation
    update_api_mock.assert_awaited_once_with(
        {"name": "Updated check-in", "journeyUuid": "journey-123"},
        tool_name="update_automation_from_artifact",
    )
    update_artifact_mock.assert_awaited_once_with(
        artifact_id="art_auto",
        call_id=canonical_test_user_id("auth0|user_123"),
        operation="update",
        automation=automation,
    )


def test_update_automation_from_artifact_preserves_explicit_nulls():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"last_operation": "create"},
    )
    automation = {
        "journeyUuid": "journey-123",
        "name": "Hourly check-in",
        "status": "DRAFT",
    }

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            "update_automation_via_api",
            new=AsyncMock(return_value={"message": "Automation updated", "automation": automation}),
        ) as update_api_mock,
        patch.object(
            _artifact_automation,
            "update_automation_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        response = client.post(
            "/artifacts/art_auto/automation",
            json={
                "trigger": {
                    "kind": "RECURRING",
                    "schedule": "0 * * * *",
                    "timezone": "America/New_York",
                    "expiresAt": None,
                },
            },
        )

    assert response.status_code == 200
    update_api_mock.assert_awaited_once_with(
        {
            "journeyUuid": "journey-123",
            "trigger": {
                "kind": "RECURRING",
                "schedule": "0 * * * *",
                "timezone": "America/New_York",
                "expiresAt": None,
            },
        },
        tool_name="update_automation_from_artifact",
    )


def test_update_automation_from_artifact_rejects_blank_name_before_lookup():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_artifact_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json={"name": " Updated check-in"},
        )

    assert response.status_code == 422
    get_artifact_mock.assert_not_awaited()


def test_update_automation_from_artifact_rejects_empty_metadata_before_lookup():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_artifact_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json={"metadata": {}},
        )

    assert response.status_code == 422
    get_artifact_mock.assert_not_awaited()


def test_update_automation_from_artifact_rejects_empty_body_before_lookup():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_artifact_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json={},
        )

    assert response.status_code == 422
    get_artifact_mock.assert_not_awaited()


@pytest.mark.parametrize("payload", [{"metadata": None}, {"trigger": None}, {"agentRequest": None}])
def test_update_automation_from_artifact_rejects_null_object_sections_before_lookup(payload):
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_artifact_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json=payload,
        )

    assert response.status_code == 422
    get_artifact_mock.assert_not_awaited()


def test_update_automation_from_artifact_rejects_invalid_one_time_run_at_before_backend_call():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        _artifact_automation,
        "update_automation_via_api",
        new=AsyncMock(),
    ) as update_api_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json={"trigger": {"kind": "ONE_TIME", "runAt": "tomorrow"}},
        )

    assert response.status_code == 422
    update_api_mock.assert_not_awaited()


def test_update_automation_from_artifact_rejects_naive_one_time_run_at_before_backend_call():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        _artifact_automation,
        "update_automation_via_api",
        new=AsyncMock(),
    ) as update_api_mock:
        response = client.post(
            "/artifacts/art_auto/automation",
            json={"trigger": {"kind": "ONE_TIME", "runAt": "2026-06-08T15:00:00"}},
        )

    assert response.status_code == 422
    update_api_mock.assert_not_awaited()


def test_run_automation_now_from_artifact_passes_trigger_key_to_backend():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_auto_run",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"last_operation": "create"},
    )
    automation = {
        "journeyUuid": "journey-123",
        "name": "Hourly check-in",
        "status": "ACTIVE",
    }
    updated = _artifact(
        artifact_id="art_auto_run",
        artifact_type="automation",
        content=automation,
        state={"last_operation": "run_now", "sync_status": "synced"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            "run_automation_now_via_api",
            new=AsyncMock(return_value={"message": "Automation run queued", "automation": automation}),
        ) as run_api_mock,
        patch.object(
            _artifact_automation,
            "update_automation_artifact",
            new=AsyncMock(return_value=updated),
        ) as update_artifact_mock,
    ):
        response = client.post(
            "/artifacts/art_auto_run/automation/run-now",
            json={"triggerKey": "automation-trigger"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["artifactId"] == "art_auto_run"
    run_api_mock.assert_awaited_once_with(
        "journey-123",
        trigger_key="automation-trigger",
        tool_name="run_automation_now_from_artifact",
    )
    update_artifact_mock.assert_awaited_once_with(
        artifact_id="art_auto_run",
        call_id=canonical_test_user_id("auth0|user_123"),
        operation="run_now",
        automation=automation,
    )


def test_run_automation_now_from_artifact_rejects_blank_trigger_key_before_lookup():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(),
    ) as get_artifact_mock:
        response = client.post(
            "/artifacts/art_auto_run/automation/run-now",
            json={"triggerKey": " "},
        )

    assert response.status_code == 422
    get_artifact_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("method_name", "path", "api_name", "operation", "tool_name"),
    (
        (
            "post",
            "/artifacts/art_auto/automation/launch",
            "launch_automation_via_api",
            "launch",
            "launch_automation_from_artifact",
        ),
        (
            "post",
            "/artifacts/art_auto/automation/pause",
            "pause_automation_via_api",
            "pause",
            "pause_automation_from_artifact",
        ),
        (
            "post",
            "/artifacts/art_auto/automation/resume",
            "resume_automation_via_api",
            "resume",
            "resume_automation_from_artifact",
        ),
        (
            "delete",
            "/artifacts/art_auto/automation",
            "delete_automation_via_api",
            "delete",
            "delete_automation_from_artifact",
        ),
    ),
)
def test_automation_lifecycle_routes_refresh_backend_owned_snapshot(
    method_name: str,
    path: str,
    api_name: str,
    operation: str,
    tool_name: str,
):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"last_operation": "create"},
    )
    automation = {
        "journeyUuid": "journey-123",
        "name": "Hourly check-in",
        "status": "ACTIVE",
    }
    updated = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content=automation,
        state={"last_operation": operation, "sync_status": "synced"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            api_name,
            new=AsyncMock(return_value={"message": f"{operation} ok", "automation": automation}),
        ) as api_mock,
        patch.object(
            _artifact_automation,
            "update_automation_artifact",
            new=AsyncMock(return_value=updated),
        ) as update_artifact_mock,
    ):
        response = getattr(client, method_name)(path)

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["artifactId"] == "art_auto"
    assert payload["automation"] == automation
    api_mock.assert_awaited_once_with("journey-123", tool_name=tool_name)
    update_artifact_mock.assert_awaited_once_with(
        artifact_id="art_auto",
        call_id=canonical_test_user_id("auth0|user_123"),
        operation=operation,
        automation=automation,
    )


def test_automation_lifecycle_route_returns_404_when_artifact_missing():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        artifacts.ArtifactService,
        "get_artifact",
        new=AsyncMock(return_value=None),
    ):
        response = client.post("/artifacts/art_missing/automation/launch")

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact art_missing not found"


def test_automation_lifecycle_route_checks_access_before_type_validation():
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
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden")),
        ),
        patch.object(
            _artifact_automation,
            "launch_automation_via_api",
            new=AsyncMock(),
        ) as launch_api_mock,
    ):
        response = client.post("/artifacts/art_wrong_type/automation/launch")

    assert response.status_code == 403
    assert response.json()["detail"] == "Forbidden"
    launch_api_mock.assert_not_awaited()


def test_automation_lifecycle_route_rejects_wrong_type_after_access_allowed():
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
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            "launch_automation_via_api",
            new=AsyncMock(),
        ) as launch_api_mock,
    ):
        response = client.post("/artifacts/art_wrong_type/automation/launch")

    assert response.status_code == 400
    assert response.json()["detail"] == "Artifact art_wrong_type is not an automation artifact"
    launch_api_mock.assert_not_awaited()


def test_automation_lifecycle_route_returns_action_error_on_backend_failure():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    artifact = _artifact(
        artifact_id="art_auto",
        artifact_type="automation",
        content={"journeyUuid": "journey-123", "name": "Hourly check-in"},
        state={"last_operation": "create"},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        patch.object(
            _artifact_automation,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            _artifact_automation,
            "pause_automation_via_api",
            new=AsyncMock(side_effect=ToolError("Backend unavailable", tool_name="pause_automation_from_artifact")),
        ),
        patch.object(
            _artifact_automation,
            "update_automation_artifact",
            new=AsyncMock(),
        ) as update_artifact_mock,
    ):
        response = client.post("/artifacts/art_auto/automation/pause")

    assert response.status_code == 200
    assert response.json() == {
        "success": False,
        "message": None,
        "error": "Backend unavailable",
        "artifactId": "art_auto",
        "automation": None,
    }
    update_artifact_mock.assert_not_awaited()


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


def test_schedule_meeting_from_artifact_rejects_scheduled_state_without_meeting_uuid():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    already_scheduled = _artifact(
        artifact_id="art_meeting_done_missing_uuid",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={"scheduled": True},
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
            "/artifacts/art_meeting_done_missing_uuid/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
            },
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "meeting_uuid not set in scheduled state"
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(
                return_value=_artifact_action_result(
                    scheduled,
                    "ctx_action_art_meeting_new_scheduled",
                )
            ),
        ) as record_action_state_mock,
        patch.object(
            artifacts, "_queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_new/schedule-meeting",
            json={
                "name": "Sync edited",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
                "timezone": "America/New_York",
                "description": "Quarterly check-in",
                "attendees": ["a@example.com", "b@example.com"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["meeting_uuid"] == "meeting_abc123"
    assert payload["meeting_link"] == "https://meet.example.com/xyz"

    create_meeting_mock.assert_awaited_once_with(
        name="Sync edited",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        timezone="America/New_York",
        description="Quarterly check-in",
        attendee_emails=["a@example.com", "b@example.com"],
        attachments=None,
    )

    # The ``scheduling=True`` claim is an atomic compare-and-set so two
    # concurrent clicks cannot both observe ``scheduled=False`` and each fire
    # a calendar invite even across worker processes (the per-artifact
    # ``asyncio.Lock`` only guards a single process).
    update_state_if_matches_mock.assert_awaited_once()
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("scheduling") is True

    record_action_state_mock.assert_awaited_once()
    state_args = record_action_state_mock.await_args.args
    assert state_args[0] == "art_meeting_new"
    state_delta = state_args[1]
    assert state_delta["scheduled"] is True
    assert state_delta["scheduling"] is False
    assert state_delta["meeting_uuid"] == "meeting_abc123"
    assert state_delta["meeting_link"] == "https://meet.example.com/xyz"
    assert "scheduled_at" in state_delta
    queue_goal_progress_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        user_id=canonical_test_user_id("auth0|user_123"),
        artifact_action_part_id="ctx_action_art_meeting_new_scheduled",
    )

    # ``state.scheduled`` flipping false→true is what the SPA's
    # ``MeetingSchedulerTag.vue`` watcher uses to render the post-schedule
    # view; the atomic context service call teaches the agent the user
    # confirmed the invite in the same persistence operation.


def test_schedule_meeting_accepts_canonical_attendee_emails_field():
    """``attendeeEmails`` is the endpoint's canonical JSON field.

    The artifact endpoint should accept that payload from the SPA instead of
    treating it as an unknown key and scheduling a meeting with no invitees.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_attendee_emails",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={},
    )
    scheduled = _artifact(
        artifact_id="art_meeting_attendee_emails",
        artifact_type="draft_meeting_invite",
        content={"name": "Sync"},
        state={"scheduled": True, "meeting_uuid": "meeting_attendees_1"},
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
            new=AsyncMock(return_value={"meeting": {"uuid": "meeting_attendees_1", "name": "Sync"}}),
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(scheduled)),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_attendee_emails/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
                "attendeeEmails": ["a@example.com", "b@example.com"],
            },
        )

    assert response.status_code == 200, response.json()
    create_meeting_mock.assert_awaited_once()
    assert create_meeting_mock.await_args.kwargs["attendee_emails"] == ["a@example.com", "b@example.com"]


def test_schedule_meeting_rejects_ambiguous_attendee_fields():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_meeting_ambiguous_attendees/schedule-meeting",
        json={
            "name": "Sync",
            "startDateTime": "2026-05-04T15:00:00Z",
            "endDateTime": "2026-05-04T15:30:00Z",
            "attendees": ["legacy@example.com"],
            "attendeeEmails": ["canonical@example.com"],
        },
    )

    assert response.status_code == 422
    assert "Use either attendeeEmails or attendees" in response.text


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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(scheduled)),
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(scheduled)),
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(scheduled)),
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(return_value=_artifact_action_result(scheduled)),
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
    handler reseeds ``current_tenant_id`` from ``AuthenticatedPrincipal.tenant_name``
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
                "update_artifact_state_and_record_action_events_with_events",
                new=AsyncMock(return_value=_artifact_action_result(scheduled)),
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
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(),
        ) as record_action_state_mock,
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
    record_action_state_mock.assert_not_awaited()
    # The mid-flight ``scheduling`` flag must be cleared so a retry with a
    # fresh ``create_meeting`` response isn't blocked by a stale flag.
    claim_delta = update_state_if_matches_mock.await_args.args[1]
    assert claim_delta.get("scheduling") is True
    state_updates = [call.args[1] for call in update_state_mock.await_args_list]
    assert any(update.get("scheduling") is False for update in state_updates)


def test_schedule_meeting_returns_action_error_on_tool_validation_failure():
    """User-fixable tool validation errors should not become endpoint 500s."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    draft = _artifact(
        artifact_id="art_meeting_tool_error",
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
            new=AsyncMock(
                side_effect=ToolError(
                    "attendee_emails[] contains an invalid email address: nope",
                    tool_name="create_meeting",
                )
            ),
        ) as create_meeting_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=draft),
        ) as update_state_mock,
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_if_matches",
            new=AsyncMock(return_value=(draft, {}, True)),
        ),
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_and_record_action_events_with_events",
            new=AsyncMock(),
        ) as record_action_state_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_tool_error/schedule-meeting",
            json={
                "name": "Sync",
                "startDateTime": "2026-05-04T15:00:00Z",
                "endDateTime": "2026-05-04T15:30:00Z",
                "attendeeEmails": ["nope"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"] == "attendee_emails[] contains an invalid email address: nope"
    create_meeting_mock.assert_awaited_once()
    record_action_state_mock.assert_not_awaited()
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
