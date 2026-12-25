from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.tools import ToolCreateRequest, ToolUpdateRequest, _is_editable_kind
from agentflow_core.models.tool_data import ToolData

_BASE_PAYLOAD = {
    "name": "integration_dependency_tool",
    "description": "A safe test tool",
    "function_code": "export function integration_dependency_tool() { return { ok: true }; }",
}


def test_custom_tools_run_only_in_the_secure_sandbox() -> None:
    with pytest.raises(ValidationError, match="secure_execution"):
        ToolCreateRequest(**_BASE_PAYLOAD, secure_execution=False)
    with pytest.raises(ValidationError, match="secure_execution"):
        ToolUpdateRequest(secure_execution=None)


def test_tool_update_payload_treats_null_client_dependencies_as_no_change() -> None:
    request = ToolUpdateRequest(client_dependencies=None)
    update_data = request.model_dump(exclude_unset=True)

    assert update_data["client_dependencies"] is None
    assert ToolUpdateRequest(client_dependencies=[]).model_dump(exclude_unset=True)["client_dependencies"] == []


def test_tool_update_requires_a_change() -> None:
    with pytest.raises(ValidationError, match="At least one tool field change"):
        ToolUpdateRequest()
    with pytest.raises(ValidationError, match="At least one tool field change"):
        ToolUpdateRequest(expected_revision=2)
    with pytest.raises(ValidationError, match="approval_timeout requires approval_required=true"):
        ToolUpdateRequest(approval_required=False, approval_timeout=60)


def test_tool_payload_validates_integration_dependencies() -> None:
    assert ToolCreateRequest(**_BASE_PAYLOAD).integration_dependencies is None
    assert ToolCreateRequest(**_BASE_PAYLOAD, integration_dependencies=None).integration_dependencies is None
    assert ToolCreateRequest(**_BASE_PAYLOAD, integration_dependencies=[]).integration_dependencies == []

    request = ToolCreateRequest(
        **_BASE_PAYLOAD,
        integration_dependencies=[{"provider_id": "perplexity", "capability": "web_search", "visibility": "runtime"}],
    )

    assert request.integration_dependencies == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "runtime",
            "capability": "web_search",
        }
    ]
    assert "integration_dependencies" not in ToolUpdateRequest(available=True).model_dump(exclude_unset=True)
    assert (
        ToolUpdateRequest(integration_dependencies=None).model_dump(exclude_unset=True)["integration_dependencies"]
        is None
    )
    assert (
        ToolUpdateRequest(integration_dependencies=[]).model_dump(exclude_unset=True)["integration_dependencies"] == []
    )

    named = ToolCreateRequest(**_BASE_PAYLOAD, integration_dependencies=[{"provider_id": "customer_api"}])
    assert named.integration_dependencies is not None
    assert named.integration_dependencies[0]["provider_id"] == "customer_api"
    with pytest.raises(ValidationError):
        ToolCreateRequest(**_BASE_PAYLOAD, integration_dependencies=[{"provider_id": "not/a/provider"}])


def test_tool_execution_policy_payload_rejects_coerced_supports_async() -> None:
    with pytest.raises(ValidationError):
        ToolCreateRequest(**_BASE_PAYLOAD, supports_async="true")

    with pytest.raises(ValidationError):
        ToolUpdateRequest(supports_async="false")


@pytest.mark.parametrize(
    ("source", "metadata", "editable"),
    [
        ("custom", {}, True),
        ("custom", {"created_via": "custom_api_integration"}, False),
        ("system", {}, False),
        ("mcp_server", {}, False),
        ("toolkit", {}, False),
    ],
)
def test_only_custom_tools_authored_here_have_editable_definitions(source, metadata, editable) -> None:
    tool = ToolData(
        is_public=True,
        id="tool-1",
        name="probe",
        description=None,
        function_code=None,
        source=source,
        metadata=metadata,
    )

    assert _is_editable_kind(tool) is editable
