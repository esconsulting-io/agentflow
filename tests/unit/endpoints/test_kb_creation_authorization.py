from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints.knowledge_bases import create_from_files, create_from_url
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import set_current_tenant
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]

# Owner decision (#1254, supersedes #1269): KB creation is OPEN to all
# authenticated users. Admin and non-admin principals alike must clear the
# route and reach config validation with no side effects fired beforehand.
_POST_AUTH_VALIDATION_DETAIL = "post-auth validation reached"


def _principal(*, is_admin: bool) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-creator"),
        email="creator@example.com",
        tenant_name="test-tenant",
        token_scopes=("agentflow:admin",) if is_admin else (),
    )


async def _post_as(principal: AuthenticatedPrincipal, path: str, **request_kwargs: object):
    async def _current_user() -> AuthenticatedPrincipal:
        set_current_tenant(principal.tenant_name)
        return principal

    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, **request_kwargs)
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous
        set_current_tenant(None)


@pytest.mark.protected_behavior("security-0244")
@pytest.mark.parametrize("is_admin", [False, True])
async def test_file_creation_authorizes_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    is_admin: bool,
) -> None:
    validate_config = AsyncMock(side_effect=HTTPException(status_code=400, detail=_POST_AUTH_VALIDATION_DETAIL))
    save_uploaded_files = AsyncMock()
    create_kb_instance = Mock()
    insert_file_creation_row = AsyncMock()
    submit_file_creation_job = AsyncMock()

    monkeypatch.setattr(create_from_files, "validate_kb_config", validate_config)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(create_from_files, "create_kb_instance", create_kb_instance)
    monkeypatch.setattr(create_from_files, "insert_file_creation_row", insert_file_creation_row)
    monkeypatch.setattr(create_from_files, "submit_file_creation_job", submit_file_creation_job)

    response = await _post_as(
        _principal(is_admin=is_admin),
        "/api/v1/knowledge-bases",
        files={"files": ("source.txt", b"source content", "text/plain")},
        data={"name": "authorized-files-kb"},
    )

    # Open creation: both admin and non-admin reach post-auth validation.
    assert response.status_code == 400
    assert response.json()["detail"] == _POST_AUTH_VALIDATION_DETAIL
    validate_config.assert_awaited_once()

    save_uploaded_files.assert_not_awaited()
    create_kb_instance.assert_not_called()
    insert_file_creation_row.assert_not_awaited()
    submit_file_creation_job.assert_not_awaited()


@pytest.mark.protected_behavior("security-0245")
@pytest.mark.parametrize("is_admin", [False, True])
async def test_url_creation_authorizes_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    is_admin: bool,
) -> None:
    check_url_safety = AsyncMock(return_value="https://docs.example.test")
    validate_config = AsyncMock(side_effect=HTTPException(status_code=400, detail=_POST_AUTH_VALIDATION_DETAIL))
    create_kb_instance = Mock()

    monkeypatch.setattr(create_from_url, "assert_url_fetch_allowed", check_url_safety)
    monkeypatch.setattr(create_from_url, "validate_kb_config", validate_config)
    monkeypatch.setattr(create_from_url, "create_kb_instance", create_kb_instance)
    submit_website_creation_job = AsyncMock()
    monkeypatch.setattr(create_from_url, "submit_website_creation_job", submit_website_creation_job)

    response = await _post_as(
        _principal(is_admin=is_admin),
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "authorized-url-kb",
            "website_url": "https://docs.example.test",
        },
    )

    # Open creation: both admin and non-admin reach post-auth validation.
    assert response.status_code == 400
    assert response.json()["detail"] == _POST_AUTH_VALIDATION_DETAIL
    check_url_safety.assert_awaited_once_with("https://docs.example.test")
    validate_config.assert_awaited_once()

    create_kb_instance.assert_not_called()
    submit_website_creation_job.assert_not_awaited()
