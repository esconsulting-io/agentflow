from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints import toolkits as module
from app.endpoints.toolkits import ToolkitImportRequest, ToolkitValidateRequest, _require_toolkit_admin
from framework.services.customer_toolkit_service import (
    CustomerToolkitError,
    CustomerToolkitImportResult,
    ImportedToolkitTool,
)

pytestmark = pytest.mark.unit


def test_toolkit_validate_request_rejects_import_only_fields() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ToolkitValidateRequest.model_validate(
            {
                "manifest": {"toolkit_id": "acme_tools"},
                "credentials_by_tool": {"customer_echo": {"api_key": "secret"}},
            }
        )


def test_toolkit_import_request_accepts_assignment_and_credentials() -> None:
    request = ToolkitImportRequest.model_validate(
        {
            "manifest": {"toolkit_id": "acme_tools"},
            "target_agent_ids": ["MainAgent", "MainAgent"],
            "credentials_by_tool": {"customer_echo": {"api_key": "secret"}},
        }
    )

    assert request.target_agent_ids == ["MainAgent"]
    assert request.credentials_by_tool == {"customer_echo": {"api_key": "secret"}}


def test_toolkit_import_request_rejects_empty_assignment_list() -> None:
    with pytest.raises(ValidationError, match="target_agent_ids cannot be empty"):
        ToolkitImportRequest.model_validate(
            {
                "manifest": {"toolkit_id": "acme_tools"},
                "target_agent_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_require_toolkit_admin_rejects_when_feature_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOMER_TOOLKITS_ENABLED", "false")

    with pytest.raises(HTTPException) as exc_info:
        await _require_toolkit_admin(current_user=None)  # type: ignore[arg-type]

    assert exc_info.value.status_code == 403
    assert "disabled" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_validate_toolkit_maps_manifest_errors_to_422(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_toolkit_admin(_current_user):
        return None

    def fake_preview(_manifest):
        raise CustomerToolkitError("bad manifest")

    monkeypatch.setattr(module, "_require_toolkit_admin", fake_require_toolkit_admin)
    monkeypatch.setattr(module, "preview_customer_toolkit_manifest", fake_preview)

    with pytest.raises(HTTPException) as exc_info:
        await module.validate_toolkit(
            ToolkitValidateRequest(manifest={"toolkit_id": "acme_tools"}),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "bad manifest"


@pytest.mark.asyncio
async def test_import_toolkit_invalidates_runtime_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_invalidations: list[bool] = []
    agent_invalidations: list[str | None] = []

    async def fake_require_toolkit_admin(_current_user):
        return None

    async def fake_import_customer_toolkit(**kwargs):
        assert kwargs["tenant_id"] == "tenant-a"
        assert kwargs["user_id"] == "auth0|user"
        assert kwargs["target_agent_ids"] == ["MainAgent"]
        return CustomerToolkitImportResult(
            toolkit_id="acme_tools",
            toolkit_name="Acme Tools",
            toolkit_version="1.0.0",
            sha256="abc123",
            s3_key="toolkits/acme_tools/1.0.0/abc123.json",
            tools=[
                ImportedToolkitTool(
                    name="customer_echo",
                    tool_id="tool-1",
                    status="created",
                    assigned_agent_ids=["ResearchAgent", "MainAgent", "MainAgent"],
                    revision=1,
                )
            ],
        )

    class FakeRegistry:
        async def invalidate_cache(self, agent_id: str | None = None) -> None:
            agent_invalidations.append(agent_id)

    monkeypatch.setattr(module, "_require_toolkit_admin", fake_require_toolkit_admin)
    monkeypatch.setattr(module, "import_customer_toolkit", fake_import_customer_toolkit)
    monkeypatch.setattr(module.tool_registry, "invalidate_tenant_state", lambda: tenant_invalidations.append(True))
    monkeypatch.setattr(module, "get_agent_registry", lambda: FakeRegistry())

    response = await module.import_toolkit(
        ToolkitImportRequest(
            manifest={"toolkit_id": "acme_tools"},
            target_agent_ids=["MainAgent"],
            credentials_by_tool={"customer_echo": {"api_key": "secret"}},
        ),
        current_user=SimpleNamespace(tenant_name="tenant-a", auth0_user_id="auth0|user"),
    )

    assert response["toolkit_id"] == "acme_tools"
    assert tenant_invalidations == [True]
    assert agent_invalidations == [None]


@pytest.mark.asyncio
async def test_list_toolkits_uses_service_after_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_toolkit_admin(_current_user):
        return None

    async def fake_list_customer_toolkits():
        return [{"toolkit_id": "acme_tools", "version": "1.0.0", "tools": []}]

    monkeypatch.setattr(module, "_require_toolkit_admin", fake_require_toolkit_admin)
    monkeypatch.setattr(module, "list_customer_toolkits", fake_list_customer_toolkits)

    response = await module.list_toolkits(current_user=SimpleNamespace())

    assert response == [{"toolkit_id": "acme_tools", "version": "1.0.0", "tools": []}]
