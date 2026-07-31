from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints import (
    _artifact_action_helpers,
    _artifact_automation,
    _artifact_meeting_invite,
    _artifact_tool_actions,
    artifacts,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts import follow_up
from framework.artifacts.tool_action_execution import (
    ArtifactToolActionClaim,
    ArtifactToolActionCompletion,
    ArtifactToolActionConflictError,
)
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tools.goals.artifact_response import wait_for_artifact_response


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


def _choice_artifact_spec() -> SimpleNamespace:
    return SimpleNamespace(
        name="choice_card",
        label="Choice",
        requires_review=False,
        review_resolves_on=(),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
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
            new=AsyncMock(
                return_value=(
                    *_artifact_action_result(updated, "ctx_action_art_state_sent_sent"),
                    SimpleNamespace(id="cm_review_1", state="resolved"),
                )
            ),
        ) as update_mock,
        patch.object(
            _artifact_action_helpers, "queue_goal_progress_after_artifact_action", new_callable=AsyncMock
        ) as queue_goal_progress_mock,
    ):
        response = client.patch(
            "/artifacts/art_state_sent/state",
            json={"state": {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}},
        )

    assert response.status_code == 200
    assert response.json()["state"] == {"sent": True, "sent_at": "2026-03-29T12:00:00Z"}
    assert response.json()["resolved_review_marker_id"] == "cm_review_1"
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


async def test_supervised_email_draft_wait_send_resumes_goal_progress():
    now = datetime(2026, 7, 26, 12, 0, 0)
    initial = GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_123",
            objective="Send the customer a launch update",
            status="in_progress",
            version=3,
            extra_metadata={"autonomy": "supervised"},
            created_by_user_id=canonical_test_user_id("auth0|user_123"),
            created_at=now,
            updated_at=now,
        )
    )
    draft = _artifact(
        artifact_id="art_email_1",
        content={"to": "customer@example.com", "subject": "Launch update", "body": "We are live."},
    )
    waiting_snapshot: GoalSnapshot | None = None

    async def record_checkpoint(_goal_id, checkpoint):
        nonlocal waiting_snapshot
        assert checkpoint.outcome == "ask_user"
        assert checkpoint.attention_marker_kind == "needs_review"
        waiting_snapshot = initial.model_copy(
            update={
                "goal": initial.goal.model_copy(
                    update={
                        "status": "waiting",
                        "version": 4,
                        "extra_metadata": checkpoint.metadata,
                    }
                )
            }
        )
        return waiting_snapshot

    with (
        patch("tools.goals.artifact_response.GoalService.get_active_goal", new=AsyncMock(return_value=initial)),
        patch(
            "tools.goals.artifact_response.GoalService.record_checkpoint", new=AsyncMock(side_effect=record_checkpoint)
        ),
        patch("tools.goals.artifact_response.ArtifactService.get_artifact", new=AsyncMock(return_value=draft)),
    ):
        wait_result = await wait_for_artifact_response(
            artifact_id=draft.id,
            summary="Review the email draft and send it or reply with edits.",
            runtime=build_tool_runtime_context(
                call_id="call_wait_email",
                conversation_id="conv_123",
                user_id=canonical_test_user_id("auth0|user_123"),
            ),
        )

    assert wait_result["status"] == "waiting"
    assert wait_result["artifact_ids"] == ["art_email_1"]
    assert waiting_snapshot is not None
    assert waiting_snapshot.goal.status == "waiting"

    updated = _artifact(
        artifact_id="art_email_1",
        content=draft.content,
        state={"sent": True, "sent_at": "2026-07-26T12:05:00Z"},
    )
    run_goal_progress = AsyncMock(return_value=initial)

    async def enqueue_and_run(*, conversation_id, user_id, artifact_action_part_id):
        assert user_id == canonical_test_user_id("auth0|user_123")
        await follow_up.trigger_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            artifact_action_part_id=artifact_action_part_id,
        )

    app = _build_test_app(_test_user)
    with (
        patch.object(
            artifacts.ArtifactService,
            "update_artifact_state_for_user_with_action_events",
            new=AsyncMock(
                return_value=(
                    *_artifact_action_result(updated, "ctx_action_art_email_1_sent"),
                    SimpleNamespace(id="cm_review_1", state="resolved"),
                )
            ),
        ),
        patch.object(
            _artifact_action_helpers,
            "queue_goal_progress_after_artifact_action",
            new=AsyncMock(side_effect=enqueue_and_run),
        ) as queue_goal_progress,
        patch.object(follow_up.GoalService, "get_active_goal", new=AsyncMock(return_value=waiting_snapshot)),
        patch.object(follow_up, "run_goal_progress_follow_up", run_goal_progress),
    ):
        response = TestClient(app).patch(
            "/artifacts/art_email_1/state",
            json={"state": {"sent": True, "sent_at": "2026-07-26T12:05:00Z"}},
        )

    assert response.status_code == 200
    assert response.json()["resolved_review_marker_id"] == "cm_review_1"
    queue_goal_progress.assert_awaited_once()
    run_goal_progress.assert_awaited_once_with(
        waiting_snapshot,
        reason_key="artifact_action:ctx_action_art_email_1_sent",
        allow_waiting_start=True,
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
            new=AsyncMock(return_value=(*_artifact_action_result(updated, "ctx_action_art_state_sent_sent"), None)),
        ) as update_mock,
        patch.object(
            _artifact_action_helpers,
            "queue_goal_progress_after_artifact_action",
            new=AsyncMock(side_effect=SQLAlchemyError("outbox unavailable")),
        ) as queue_goal_progress_mock,
        patch.object(_artifact_action_helpers, "safe_increment") as safe_increment_mock,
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
            new=AsyncMock(return_value=(*_artifact_action_result(updated), None)),
        ),
        patch.object(
            _artifact_action_helpers, "queue_goal_progress_after_artifact_action", new_callable=AsyncMock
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
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_choice_artifact_spec()),
        ) as lookup_artifact_mock,
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=False),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value=("ctx_action_art_choice_choice_selected_evt_1", True)),
        ) as write_action_mock,
        patch.object(
            _artifact_action_helpers,
            "queue_goal_progress_after_artifact_action",
            new=AsyncMock(side_effect=SQLAlchemyError("outbox unavailable")),
        ) as queue_goal_progress_mock,
        patch.object(_artifact_action_helpers, "safe_increment") as safe_increment_mock,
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
    assert lookup_artifact_mock.await_args.args[1] == "choice_card"
    assert lookup_artifact_mock.await_args.kwargs == {
        "include_unavailable": True,
        "include_deleted_renderer": True,
    }
    projection = write_action_mock.await_args.kwargs["review_marker_projection"]
    assert projection.artifact_type == "choice_card"
    assert projection.catalog_updated_at == datetime(2026, 1, 1, tzinfo=timezone.utc)
    payload = response.json()
    assert payload["part_id"] == "ctx_action_art_choice_choice_selected_evt_1"
    assert payload["triggers_follow_up"] is False
    write_action_mock.assert_awaited_once()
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
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_choice_artifact_spec()),
        ),
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=False),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value=("ctx_action_art_choice_choice_selected_evt_1", False)),
        ) as write_action_mock,
        patch.object(
            _artifact_action_helpers, "queue_goal_progress_after_artifact_action", new_callable=AsyncMock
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
    write_action_mock.assert_awaited_once()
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
        patch.object(
            artifacts,
            "_lookup_artifact",
            new=AsyncMock(return_value=_choice_artifact_spec()),
        ),
        patch.object(artifacts, "get_event_actions", return_value=frozenset({"choice_selected"})),
        patch.object(artifacts, "get_event_action_triggers_follow_up", return_value=True),
        patch.object(
            artifacts,
            "write_artifact_action_part",
            new=AsyncMock(return_value=("ctx_action_art_choice_choice_selected_evt_1", False)),
        ) as write_action_mock,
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
    write_action_mock.assert_awaited_once()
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
            _artifact_action_helpers, "queue_goal_progress_after_artifact_action", new_callable=AsyncMock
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


def _meeting_content(**overrides):
    return {
        "name": "Sync",
        "startDateTime": "2026-05-04T15:00:00Z",
        "endDateTime": "2026-05-04T15:30:00Z",
        "timezone": None,
        "attendeeEmails": None,
        "description": None,
        "attachments": None,
        **overrides,
    }


def _meeting_request(**overrides):
    return {"expectedContent": _meeting_content(**overrides)}


def _patch_meeting_access():
    return patch.object(
        _artifact_tool_actions,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    )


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
            json=_meeting_request(),
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact art_missing not found"


def test_schedule_meeting_from_artifact_rejects_flat_legacy_body():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_meeting/schedule-meeting",
        json=_meeting_content(),
    )

    assert response.status_code == 422
    assert "expectedContent" in response.text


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
        _patch_meeting_access(),
    ):
        response = client.post(
            "/artifacts/art_wrong_type/schedule-meeting",
            json=_meeting_request(),
        )

    assert response.status_code == 400
    assert "draft_meeting_invite" in response.json()["detail"]


def test_schedule_meeting_from_artifact_rejects_blank_name():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/artifacts/art_meeting_blank/schedule-meeting",
        json=_meeting_request(name="   "),
    )

    assert response.status_code == 422
    assert "non-empty exact string" in response.text


def test_schedule_meeting_from_artifact_is_exactly_idempotent_when_already_scheduled():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    already_scheduled = _artifact(
        artifact_id="art_meeting_done",
        artifact_type="draft_meeting_invite",
        content=_meeting_content(),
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
        _patch_meeting_access(),
        patch.object(
            _artifact_meeting_invite,
            "claim_artifact_tool_action",
            new=AsyncMock(
                return_value=ArtifactToolActionClaim(
                    artifact=already_scheduled,
                    already_completed=True,
                )
            ),
        ),
        patch.object(
            _artifact_tool_actions,
            "execute_artifact_tool_mutation",
            new=AsyncMock(),
        ) as execute_mock,
    ):
        response = client.post(
            "/artifacts/art_meeting_done/schedule-meeting",
            json=_meeting_request(),
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["alreadyScheduled"] is True
    assert payload["meetingUuid"] == "meeting_existing"
    assert payload["meetingLink"] == "https://meet.example.com/existing"
    assert payload["artifact"]["state"]["scheduled"] is True
    execute_mock.assert_not_awaited()


def test_schedule_meeting_from_artifact_executes_declared_tool_and_returns_canonical_state():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    content = _meeting_content(
        name="Sync edited",
        timezone="America/New_York",
        description="Quarterly check-in",
        attendeeEmails=["a@example.com", "b@example.com"],
        attachments=[{"file_id": "file_abc", "name": "Q1 Plan.pdf"}],
    )
    draft = _artifact(
        artifact_id="art_meeting_new",
        artifact_type="draft_meeting_invite",
        content=content,
    )
    scheduled = _artifact(
        artifact_id=draft.id,
        artifact_type=draft.artifact_type,
        content=content,
        state={
            "scheduled": True,
            "scheduled_at": "2026-05-04T14:55:00+00:00",
            "meeting_uuid": "meeting_abc123",
            "meeting_link": "https://meet.example.com/xyz",
            "scheduling": False,
        },
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        _patch_meeting_access(),
        patch.object(
            _artifact_meeting_invite,
            "claim_artifact_tool_action",
            new=AsyncMock(
                return_value=ArtifactToolActionClaim(
                    artifact=draft,
                    already_completed=False,
                )
            ),
        ),
        patch.object(
            _artifact_tool_actions,
            "execute_artifact_tool_mutation",
            new=AsyncMock(
                return_value={
                    "meeting": {
                        "uuid": "meeting_abc123",
                        "meeting_link": "https://meet.example.com/xyz",
                    }
                }
            ),
        ) as execute_mock,
        patch.object(
            _artifact_meeting_invite,
            "complete_artifact_tool_action",
            new=AsyncMock(return_value=ArtifactToolActionCompletion(artifact=scheduled, action_events=())),
        ) as complete_mock,
        patch.object(
            _artifact_meeting_invite,
            "set_request_tool_context",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_new/schedule-meeting",
            json={"expectedContent": content},
        )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["meetingUuid"] == "meeting_abc123"
    assert payload["artifact"]["state"]["scheduled_at"] == "2026-05-04T14:55:00+00:00"
    execute_mock.assert_awaited_once()
    assert execute_mock.await_args.kwargs["tool_name"] == "create_meeting"
    assert execute_mock.await_args.kwargs["arguments"] == {
        "name": "Sync edited",
        "start_date_time": "2026-05-04T15:00:00Z",
        "end_date_time": "2026-05-04T15:30:00Z",
        "timezone": "America/New_York",
        "description": "Quarterly check-in",
        "attendee_emails": ["a@example.com", "b@example.com"],
        "attachments": [{"file_id": "file_abc", "name": "Q1 Plan.pdf"}],
    }
    complete_mock.assert_awaited_once()
    assert complete_mock.await_args.kwargs["result_state"] == {
        "meeting_uuid": "meeting_abc123",
        "meeting_link": "https://meet.example.com/xyz",
    }


def test_schedule_meeting_marks_invalid_post_write_result_outcome_unknown():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    content = _meeting_content()
    draft = _artifact(
        artifact_id="art_meeting_bad",
        artifact_type="draft_meeting_invite",
        content=content,
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        _patch_meeting_access(),
        patch.object(
            _artifact_meeting_invite,
            "claim_artifact_tool_action",
            new=AsyncMock(
                return_value=ArtifactToolActionClaim(
                    artifact=draft,
                    already_completed=False,
                )
            ),
        ),
        patch.object(
            _artifact_tool_actions,
            "execute_artifact_tool_mutation",
            new=AsyncMock(return_value={"meeting": {"uuid": "   "}}),
        ),
        patch.object(
            _artifact_tool_actions,
            "mark_artifact_tool_action_outcome_unknown",
            new=AsyncMock(),
        ) as mark_unknown,
        patch.object(
            _artifact_meeting_invite,
            "set_request_tool_context",
            new=AsyncMock(),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_bad/schedule-meeting",
            json={"expectedContent": content},
        )

    assert response.status_code == 502
    assert "meeting.uuid" in response.json()["detail"]
    mark_unknown.assert_awaited_once()


def test_schedule_meeting_returns_conflict_while_action_is_in_progress():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    content = _meeting_content()
    draft = _artifact(
        artifact_id="art_meeting_in_flight",
        artifact_type="draft_meeting_invite",
        content=content,
        state={"scheduling": True},
    )

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        _patch_meeting_access(),
        patch.object(
            _artifact_meeting_invite,
            "claim_artifact_tool_action",
            new=AsyncMock(side_effect=ArtifactToolActionConflictError("This artifact action is already in progress.")),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_in_flight/schedule-meeting",
            json={"expectedContent": content},
        )

    assert response.status_code == 409
    assert "already in progress" in response.json()["detail"]


def test_schedule_meeting_seeds_tool_context_before_declared_execution():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    content = _meeting_content()
    draft = _artifact(
        artifact_id="art_meeting_ctx",
        artifact_type="draft_meeting_invite",
        content=content,
    )
    scheduled = _artifact(
        artifact_id=draft.id,
        artifact_type=draft.artifact_type,
        content=content,
        state={"scheduled": True, "meeting_uuid": "meeting_ctx_1"},
    )
    context_ready = False

    async def _set_context(**_kwargs):
        nonlocal context_ready
        context_ready = True

    async def _execute(**_kwargs):
        assert context_ready is True
        return {"meeting": {"uuid": "meeting_ctx_1"}}

    with (
        patch.object(
            artifacts.ArtifactService,
            "get_artifact",
            new=AsyncMock(return_value=draft),
        ),
        _patch_meeting_access(),
        patch.object(
            _artifact_meeting_invite,
            "claim_artifact_tool_action",
            new=AsyncMock(
                return_value=ArtifactToolActionClaim(
                    artifact=draft,
                    already_completed=False,
                )
            ),
        ),
        patch.object(
            _artifact_meeting_invite,
            "set_request_tool_context",
            new=AsyncMock(side_effect=_set_context),
        ),
        patch.object(
            _artifact_tool_actions,
            "execute_artifact_tool_mutation",
            new=AsyncMock(side_effect=_execute),
        ),
        patch.object(
            _artifact_meeting_invite,
            "complete_artifact_tool_action",
            new=AsyncMock(return_value=ArtifactToolActionCompletion(artifact=scheduled, action_events=())),
        ),
    ):
        response = client.post(
            "/artifacts/art_meeting_ctx/schedule-meeting",
            json={"expectedContent": content},
        )

    assert response.status_code == 200, response.json()
