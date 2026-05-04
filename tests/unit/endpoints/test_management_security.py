from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import management as management_endpoints
from app.endpoints.shared import ToolPersistenceRequest

pytestmark = pytest.mark.unit


def _tool_persistence_request(**overrides: object) -> ToolPersistenceRequest:
    payload = {
        "name": "Example Tool",
        "description": "A safe test tool",
        "function_code": "def example_tool() -> dict:\n    return {'ok': True}",
    }
    payload.update(overrides)
    return ToolPersistenceRequest(**payload)


def test_tool_module_name_normalizes_default_from_tool_name() -> None:
    request = _tool_persistence_request(name="123 CRM: Query!")

    assert management_endpoints._tool_module_name(request) == "user_123_crm_query"


def test_tool_module_name_rejects_path_segments() -> None:
    request = _tool_persistence_request(module_name="../evil")

    with pytest.raises(HTTPException) as exc_info:
        management_endpoints._tool_module_name(request)

    assert exc_info.value.status_code == 422


def test_tool_module_name_rejects_reserved_package_initializer() -> None:
    request = _tool_persistence_request(module_name="__init__")

    with pytest.raises(HTTPException) as exc_info:
        management_endpoints._tool_module_name(request)

    assert exc_info.value.status_code == 422


def test_resolve_user_tool_path_stays_inside_tools_user() -> None:
    request = _tool_persistence_request(module_name="safe_tool.py")

    path = management_endpoints._resolve_user_tool_path(request)
    tools_user_dir = (Path(__file__).resolve().parents[3] / "tools" / "user").resolve()

    assert path == tools_user_dir / "safe_tool.py"


def test_ensure_user_tool_package_creates_initializer(tmp_path: Path) -> None:
    tools_user_dir = tmp_path / "tools" / "user"

    management_endpoints._ensure_user_tool_package(tools_user_dir)

    init_path = tools_user_dir / "__init__.py"
    assert init_path.exists()
    assert "User-created tool modules" in init_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_persist_tool_disabled_outside_non_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(management_endpoints.settings, "ENVIRONMENT", "prod")
    # Local-dev bypass user ID short-circuits the Syncly Core API admin lookup.
    # The test exercises the prod-environment gate that runs *after* the admin
    # check, so the user has to clear admin-guard before that gate fires.
    current_user = SimpleNamespace(
        auth0_user_id="dev|local-dev-user",
        principal_type="user",
        token_scopes=["tools:write"],
        raw_token=None,
    )

    with pytest.raises(HTTPException) as exc_info:
        await management_endpoints.persist_tool(
            _tool_persistence_request(),
            id="MainAgent",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 403
