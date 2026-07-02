from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.endpoints import toolkits as module
from app.endpoints.toolkits import ToolkitImportRequest, ToolkitValidateRequest, _require_toolkit_admin
from framework.services.customer_toolkit_service import (
    CustomerToolkitError,
    CustomerToolkitImportResult,
    ImportedToolkitTool,
)

pytestmark = pytest.mark.unit

_SAMPLE_SOURCE = """
/**
 * @tool
 * @name customer_echo
 * @description Echo a value.
 */
export async function customer_echo(value) {
  return { value };
}
"""


def test_toolkit_validate_request_rejects_legacy_manifest_shape() -> None:
    with pytest.raises(Exception, match="manifest-based toolkit requests were replaced"):
        ToolkitValidateRequest.model_validate(
            {
                "manifest": {"toolkit_id": "acme_tools", "version": "1.0.0", "tools": []},
            }
        )


def test_toolkit_validate_request_rejects_manifest_mixed_with_new_fields() -> None:
    with pytest.raises(Exception, match="manifest-based toolkit requests were replaced"):
        ToolkitValidateRequest.model_validate(
            {
                "source": _SAMPLE_SOURCE,
                "module_name": "acme-tools",
                "manifest": {"toolkit_id": "acme_tools"},
            }
        )


def test_toolkit_import_request_accepts_assignment() -> None:
    request = ToolkitImportRequest.model_validate(
        {
            "source": _SAMPLE_SOURCE,
            "module_name": "acme-tools",
            "target_agent_ids": ["MainAgent", "MainAgent"],
        }
    )

    assert request.target_agent_ids == ["MainAgent"]


def test_toolkit_import_request_rejects_empty_assignment_list() -> None:
    with pytest.raises(Exception, match="target_agent_ids cannot be empty"):
        ToolkitImportRequest.model_validate(
            {
                "source": _SAMPLE_SOURCE,
                "module_name": "acme-tools",
                "target_agent_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_require_toolkit_admin_rejects_when_feature_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOMER_TOOLKITS_ENABLED", "false")

    with pytest.raises(Exception) as exc_info:
        await _require_toolkit_admin(current_user=None)  # type: ignore[arg-type]

    assert exc_info.value.status_code == 403
    assert "disabled" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_validate_toolkit_maps_source_errors_to_422(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_toolkit_admin(_current_user):
        return None

    def fake_preview(_source, *, module_name, filename):
        raise CustomerToolkitError("bad source")

    monkeypatch.setattr(module, "_require_toolkit_admin", fake_require_toolkit_admin)
    monkeypatch.setattr(module, "preview_customer_toolkit_source", fake_preview)

    with pytest.raises(Exception) as exc_info:
        await module.validate_toolkit(
            ToolkitValidateRequest(source=_SAMPLE_SOURCE, module_name="acme-tools"),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 422
    assert "bad source" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_import_toolkit_invalidates_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_toolkit_admin(_current_user):
        return None

    async def fake_import(**_kwargs):
        return CustomerToolkitImportResult(
            module_name="acme-tools",
            sha256="abc123",
            s3_key="toolkits/modules/acme-tools/abc123/module.ts",
            tools=[
                ImportedToolkitTool(
                    name="customer_echo",
                    tool_id="tool-1",
                    status="created",
                    assigned_agent_ids=["MainAgent"],
                    revision=1,
                    export_name="customer_echo",
                )
            ],
        )

    invalidated: dict[str, bool] = {"tenant": False, "registry": False}

    class FakeRegistry:
        async def invalidate_cache(self):
            invalidated["registry"] = True

    monkeypatch.setattr(module, "_require_toolkit_admin", fake_require_toolkit_admin)
    monkeypatch.setattr(module, "import_customer_toolkit", fake_import)
    monkeypatch.setattr(
        module.tool_registry,
        "invalidate_tenant_state",
        lambda: invalidated.__setitem__("tenant", True),
    )
    monkeypatch.setattr(module, "get_agent_registry", lambda: FakeRegistry())

    response = await module.import_toolkit(
        ToolkitImportRequest(source=_SAMPLE_SOURCE, module_name="acme-tools"),
        current_user=SimpleNamespace(tenant_name="tenant-a", auth0_user_id="user-1"),
    )

    assert invalidated["tenant"] is True
    assert invalidated["registry"] is True
    assert response["module_name"] == "acme-tools"
    assert response["tools"][0]["export_name"] == "customer_echo"
