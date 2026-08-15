from unittest.mock import AsyncMock, Mock

from fastapi import BackgroundTasks, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints.knowledge_bases import create_from_files, create_from_url
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import set_current_tenant
from framework.knowledge import creation
from framework.utils import async_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]

_ADMIN_DETAIL = "Tenant admin permission required to create a knowledge base."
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


@pytest.mark.parametrize("operations_enabled", [False, True])
@pytest.mark.parametrize("is_admin", [False, True])
async def test_file_creation_authorizes_before_mode_selection_and_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    operations_enabled: bool,
    is_admin: bool,
) -> None:
    mode_selector = Mock(return_value=operations_enabled)
    validate_config = AsyncMock(side_effect=HTTPException(status_code=400, detail=_POST_AUTH_VALIDATION_DETAIL))
    save_uploaded_files = AsyncMock()
    prepare_durable_source_manifests = Mock()
    create_kb_instance = Mock()
    process_and_index_kb = AsyncMock()
    register_kb_in_registry = AsyncMock()
    assign_kb_to_main_agent = AsyncMock()
    schedule_background_work = Mock()

    monkeypatch.setattr(creation, "creation_operations_enabled", mode_selector)
    monkeypatch.setattr(create_from_files, "validate_kb_config", validate_config)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(
        create_from_files,
        "_prepare_durable_source_manifests",
        prepare_durable_source_manifests,
    )
    monkeypatch.setattr(create_from_files, "create_kb_instance", create_kb_instance)
    monkeypatch.setattr(create_from_files, "process_and_index_kb", process_and_index_kb)
    monkeypatch.setattr(create_from_files, "register_kb_in_registry", register_kb_in_registry)
    monkeypatch.setattr(create_from_files, "assign_kb_to_main_agent", assign_kb_to_main_agent)
    monkeypatch.setattr(async_tasks, "fire_and_forget", schedule_background_work)

    response = await _post_as(
        _principal(is_admin=is_admin),
        "/api/v1/knowledge-bases",
        files={"files": ("source.txt", b"source content", "text/plain")},
        data={"name": "authorized-files-kb"},
    )

    if is_admin:
        assert response.status_code == 400
        assert response.json()["detail"] == _POST_AUTH_VALIDATION_DETAIL
        mode_selector.assert_called_once_with()
        validate_config.assert_awaited_once()
    else:
        assert response.status_code == 403
        assert response.json()["detail"] == _ADMIN_DETAIL
        mode_selector.assert_not_called()
        validate_config.assert_not_awaited()

    save_uploaded_files.assert_not_awaited()
    prepare_durable_source_manifests.assert_not_called()
    create_kb_instance.assert_not_called()
    process_and_index_kb.assert_not_awaited()
    register_kb_in_registry.assert_not_awaited()
    assign_kb_to_main_agent.assert_not_awaited()
    schedule_background_work.assert_not_called()


@pytest.mark.parametrize("operations_enabled", [False, True])
@pytest.mark.parametrize("is_admin", [False, True])
async def test_url_creation_authorizes_before_mode_selection_and_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    operations_enabled: bool,
    is_admin: bool,
) -> None:
    mode_selector = Mock(return_value=operations_enabled)
    check_url_safety = AsyncMock(return_value="https://docs.example.test")
    validate_config = AsyncMock(side_effect=HTTPException(status_code=400, detail=_POST_AUTH_VALIDATION_DETAIL))
    submit_operation = AsyncMock()
    create_kb_instance = Mock()
    register_kb_in_registry = AsyncMock()
    schedule_background_work = Mock()

    monkeypatch.setattr(creation, "creation_operations_enabled", mode_selector)
    monkeypatch.setattr(creation, "submit_operation", submit_operation)
    monkeypatch.setattr(create_from_url, "assert_url_fetch_allowed", check_url_safety)
    monkeypatch.setattr(create_from_url, "validate_kb_config", validate_config)
    monkeypatch.setattr(create_from_url, "create_kb_instance", create_kb_instance)
    monkeypatch.setattr(create_from_url, "register_kb_in_registry", register_kb_in_registry)
    monkeypatch.setattr(BackgroundTasks, "add_task", schedule_background_work)

    response = await _post_as(
        _principal(is_admin=is_admin),
        "/api/v1/knowledge-bases/create-from-url",
        data={
            "name": "authorized-url-kb",
            "website_url": "https://docs.example.test",
        },
    )

    if is_admin:
        assert response.status_code == 400
        assert response.json()["detail"] == _POST_AUTH_VALIDATION_DETAIL
        mode_selector.assert_called_once_with()
        check_url_safety.assert_awaited_once_with("https://docs.example.test")
        validate_config.assert_awaited_once()
    else:
        assert response.status_code == 403
        assert response.json()["detail"] == _ADMIN_DETAIL
        mode_selector.assert_not_called()
        check_url_safety.assert_not_awaited()
        validate_config.assert_not_awaited()

    submit_operation.assert_not_awaited()
    create_kb_instance.assert_not_called()
    register_kb_in_registry.assert_not_awaited()
    schedule_background_work.assert_not_called()
