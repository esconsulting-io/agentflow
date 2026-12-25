from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import slack_user_links
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.slack.user_links import SlackUserLinkConflictError
from tests.fixtures.principals import authenticated_principal_fixture


def _app(principal):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(slack_user_links.router, prefix="/api/v1")

    async def current_principal():
        return principal

    app.dependency_overrides[get_current_principal] = current_principal
    return app


def _human():
    return authenticated_principal_fixture(user_id="auth0|alice", tenant_name="tenant-a")


def _link():
    now = datetime(2026, 8, 3, tzinfo=timezone.utc)
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        slack_team_id="T123",
        slack_user_id="U123",
        created_at=now,
        updated_at=now,
        is_active=True,
    )


def test_machine_principal_cannot_access_self_linking() -> None:
    principal = authenticated_principal_fixture(
        user_id="svc|slack-linker",
        principal_type="machine",
        tenant_name="tenant-a",
    )
    with TestClient(_app(principal)) as client:
        response = client.get("/api/v1/slack/user-link")
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "Slack user linking requires an authenticated human principal."


def test_start_rejects_caller_supplied_principal_and_slack_user_targets() -> None:
    with TestClient(_app(_human())) as client:
        response = client.post(
            "/api/v1/slack/user-link/oauth/start",
            json={
                "slack_team_id": "T123",
                "redirect_uri": "https://app.example.com/callback",
                "principal_id": "attacker-selected",
                "slack_user_id": "U999",
            },
        )
    assert response.status_code == 422


def test_current_status_is_scoped_to_authenticated_canonical_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = _human()

    class FakeService:
        async def list_current(self, **kwargs):
            assert kwargs == {
                "tenant_id": "tenant-a",
                "principal_id": principal.user_id,
            }
            return [_link()]

    monkeypatch.setattr(slack_user_links, "get_slack_user_link_service", lambda: FakeService())
    with TestClient(_app(principal)) as client:
        response = client.get("/api/v1/slack/user-link")

    assert response.status_code == 200
    assert response.json()["links"] == [
        {
            "slack_team_id": "T123",
            "slack_user_id": "U123",
            "linked_at": "2026-08-03T00:00:00Z",
            "updated_at": "2026-08-03T00:00:00Z",
        }
    ]


def test_complete_maps_link_conflict_without_accepting_a_target_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeService:
        async def complete(self, **kwargs):
            assert "principal_id" in kwargs
            assert "slack_user_id" not in kwargs
            raise SlackUserLinkConflictError("already linked")

    monkeypatch.setattr(slack_user_links, "get_slack_user_link_service", lambda: FakeService())
    with TestClient(_app(_human())) as client:
        response = client.post(
            "/api/v1/slack/user-link/oauth/complete",
            json={"code": "code", "state": "state", "redirect_uri": "https://app.example.com/callback"},
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "already linked"


def test_unlink_can_only_address_current_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = _human()
    audit_calls = []

    class FakeService:
        async def unlink_current(self, **kwargs):
            assert kwargs == {
                "tenant_id": "tenant-a",
                "principal_id": principal.user_id,
                "slack_team_id": "T123",
            }
            return _link()

    async def audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(slack_user_links, "get_slack_user_link_service", lambda: FakeService())
    monkeypatch.setattr(slack_user_links, "record_audit_event", audit)
    with TestClient(_app(principal)) as client:
        response = client.delete("/api/v1/slack/user-link/T123")

    assert response.status_code == 200
    assert response.json() == {"slack_team_id": "T123", "unlinked": True}
    assert audit_calls[0]["actor_user_id"] == principal.user_id
    assert audit_calls[0]["actor_principal_kind"] == "human"


def test_openapi_contract_has_no_caller_selected_identity_fields() -> None:
    schema = _app(_human()).openapi()
    start_ref = schema["paths"]["/api/v1/slack/user-link/oauth/start"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    complete_ref = schema["paths"]["/api/v1/slack/user-link/oauth/complete"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    for ref in (start_ref, complete_ref):
        properties = schema["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]
        assert "principal_id" not in properties
        assert "user_id" not in properties
        assert "slack_user_id" not in properties
