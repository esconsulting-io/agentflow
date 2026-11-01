from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints import (
    _artifact_action_helpers,
    artifacts,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts import follow_up
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError
from framework.goals.models import GoalRunData, GoalSnapshot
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


def _choice_artifact_spec() -> SimpleNamespace:
    return SimpleNamespace(
        name="choice_card",
        label="Choice",
        requires_review=False,
        is_active=True,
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


async def test_artifact_action_resumes_waiting_goal_progress():
    now = datetime(2026, 7, 26, 12, 0, 0)
    waiting_snapshot = GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_123",
            objective="Send the customer a launch update",
            status="waiting",
            version=4,
            extra_metadata={"waiting_on_artifact": {"artifact_id": "art_email_1"}},
            created_by_user_id=canonical_test_user_id("auth0|user_123"),
            created_at=now,
            updated_at=now,
        )
    )

    updated = _artifact(
        artifact_id="art_email_1",
        content={"to": "customer@example.com", "subject": "Launch update", "body": "We are live."},
        state={"sent": True, "sent_at": "2026-07-26T12:05:00Z"},
    )
    run_goal_progress = AsyncMock(return_value=waiting_snapshot)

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
        fallback_knowledge_base_scope=None,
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
        "include_archived": True,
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


def test_tenant_artifact_read_requires_admin_and_preserves_missing_conversation():
    principal = _test_user()
    app = _build_test_app(lambda: principal)
    client = TestClient(app)
    artifact = _artifact(artifact_id="art_review", content={"subject": "Review me"})
    with (
        patch.object(artifacts, "require_conversation_access", new=AsyncMock(side_effect=HTTPException(404))) as access,
        patch.object(
            artifacts.ConversationService, "get_conversation", new=AsyncMock(return_value=object())
        ) as get_chat,
        patch.object(
            artifacts.ArtifactService, "get_artifacts_by_conversation", new=AsyncMock(return_value=[artifact])
        ) as read,
    ):
        assert client.get("/artifacts/conversation/conv_123?scope=tenant").status_code == 403
        read.assert_not_awaited()
        principal = principal.model_copy(update={"token_scopes": ["agentflow:admin"]})
        response = client.get("/artifacts/conversation/conv_123?scope=tenant")
        assert response.status_code == 200
        assert response.json()[0]["id"] == "art_review"
        access.assert_not_awaited()
        assert client.get("/artifacts/conversation/conv_123").status_code == 404
        get_chat.return_value = None
        assert client.get("/artifacts/conversation/missing?scope=tenant").status_code == 404
        assert read.await_count == 1
