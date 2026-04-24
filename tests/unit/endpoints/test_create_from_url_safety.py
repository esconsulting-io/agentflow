from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.asgi import app
from app.endpoints.knowledge_bases import create_from_url as create_from_url_module
from framework.database.connection import set_current_tenant
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.middleware.auth0_middleware import Auth0User, get_current_user

pytestmark = pytest.mark.unit


@pytest.fixture
def client() -> TestClient:
    async def _current_user() -> Auth0User:
        set_current_tenant("test")
        return Auth0User(auth0_user_id="auth0|test", email="test@example.com", tenant_name="test")

    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    try:
        yield TestClient(app)
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous
        set_current_tenant(None)


def test_create_from_url_rejects_private_network_targets_before_database(client: TestClient) -> None:
    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
        data={
            "name": "private-url",
            "description": "should be rejected before KB config validation",
            "website_url": "http://169.254.169.254/latest/meta-data",
        },
    )

    assert response.status_code == 400
    assert "non-public" in response.text


def test_create_from_url_cleans_up_when_seed_redirect_is_rejected_after_save(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted_kb_ids = []

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000001"
        name = "unsafe-redirect"

        async def save_to_database(self) -> None:
            return None

        async def initialize(self) -> None:
            raise UnsafeUrlError("URL host resolves to a non-public address")

    async def _allow_url(url: str) -> str:
        return url

    async def _validate_config(**_kwargs) -> None:
        return None

    async def _delete_failed_kb_record(kb_id: str, *, kb_name: str | None, tenant_name: str | None) -> None:
        deleted_kb_ids.append((kb_id, kb_name, tenant_name))

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", lambda **_kwargs: _FakeKb())
    monkeypatch.setattr(create_from_url_module, "_delete_failed_kb_record", _delete_failed_kb_record)

    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
        data={
            "name": "unsafe-redirect",
            "website_url": "https://example.test",
        },
    )

    assert response.status_code == 400
    assert "non-public" in response.text
    assert deleted_kb_ids == [("00000000-0000-0000-0000-000000000001", "unsafe-redirect", "test")]
