from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.endpoints import artifacts
from framework.database.base import ArtifactData
from framework.middleware.auth0_middleware import Auth0User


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


def _artifact(*, artifact_id: str, content: dict) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        artifact_id=artifact_id,
        conversation_id="conv_123",
        artifact_type="draft_email",
        content=content,
        state={},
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
    assert payload["artifact_id"] == "art_abc123"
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
