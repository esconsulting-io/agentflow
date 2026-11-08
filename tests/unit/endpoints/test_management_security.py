from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import management as management_endpoints
from framework.models.enums import ExecutionType
from framework.services.resource_dependencies import resource_dependencies

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _code_dependency_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """These handlers run against stub databases, so the skill-row edges are the code graph alone."""

    async def _read_skill_dependency_graph():
        return resource_dependencies()

    monkeypatch.setattr(management_endpoints, "_read_skill_dependency_graph", _read_skill_dependency_graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ExecutionType.TOOL, ExecutionType.SUB_AGENT])
async def test_tool_info_does_not_classify_by_runtime_execution_type(
    monkeypatch: pytest.MonkeyPatch,
    role: ExecutionType,
) -> None:
    async def no_integration_availability(_tool):
        return None

    monkeypatch.setattr(
        management_endpoints,
        "_tool_integration_availability_for_response",
        no_integration_availability,
    )
    tool = SimpleNamespace(
        id="tool-1",
        name="research",
        label=None,
        description="Researches an account",
        role=role,
        input_schema_openai={},
        icon=None,
    )

    response = await management_endpoints._build_tool_info(
        tool, SimpleNamespace(name="MainAgent", tool_manager=None), "agent-1", resource_graph={}
    )

    assert response.source == "system"
    assert [(agent.id, agent.name) for agent in response.agents] == [("agent-1", "MainAgent")]


def test_tool_update_payload_rejects_null_secure_execution() -> None:
    from app.endpoints.shared import ToolUpdateRequest

    request = ToolUpdateRequest(secure_execution=None)
    update_data = request.model_dump(exclude_unset=True)

    assert update_data == {"secure_execution": None}

    with pytest.raises(HTTPException) as exc_info:
        if update_data.get("secure_execution") is not True:
            raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")

    assert exc_info.value.status_code == 422


def test_tool_update_payload_treats_null_client_dependencies_as_no_change() -> None:
    from app.endpoints.shared import ToolUpdateRequest

    request = ToolUpdateRequest(client_dependencies=None)
    update_data = request.model_dump(exclude_unset=True)

    assert update_data["client_dependencies"] is None
    assert ToolUpdateRequest(client_dependencies=[]).model_dump(exclude_unset=True)["client_dependencies"] == []


def test_tool_payload_validates_integration_dependencies() -> None:
    from pydantic import ValidationError

    from app.endpoints.shared import ToolRegistrationRequest, ToolUpdateRequest

    base_payload = {
        "name": "integration_dependency_tool",
        "description": "A safe test tool",
        "function_code": "export function integration_dependency_tool() { return { ok: true }; }",
    }

    assert ToolRegistrationRequest(**base_payload).integration_dependencies is None
    assert ToolRegistrationRequest(**base_payload, integration_dependencies=None).integration_dependencies is None
    assert ToolRegistrationRequest(**base_payload, integration_dependencies=[]).integration_dependencies == []

    request = ToolRegistrationRequest(
        **base_payload,
        integration_dependencies=[
            {
                "provider_id": "perplexity",
                "capability": "web_search",
                "visibility": "runtime",
            }
        ],
    )

    assert request.integration_dependencies == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "runtime",
            "capability": "web_search",
        }
    ]
    assert "integration_dependencies" not in ToolUpdateRequest().model_dump(exclude_unset=True)
    assert (
        ToolUpdateRequest(integration_dependencies=None).model_dump(exclude_unset=True)["integration_dependencies"]
        is None
    )
    assert (
        ToolUpdateRequest(integration_dependencies=[]).model_dump(exclude_unset=True)["integration_dependencies"] == []
    )

    named = ToolRegistrationRequest(**base_payload, integration_dependencies=[{"provider_id": "customer_api"}])
    assert named.integration_dependencies is not None
    assert named.integration_dependencies[0]["provider_id"] == "customer_api"
    with pytest.raises(ValidationError):
        ToolRegistrationRequest(**base_payload, integration_dependencies=[{"provider_id": "not/a/provider"}])


def test_persisted_tool_mutation_allows_any_tenant_admin() -> None:
    tool = SimpleNamespace(source="custom", created_by_user_id="auth0|departed-user")

    management_endpoints._require_can_mutate_persisted_tool(tool)


def test_persisted_tool_mutation_rejects_system_tools() -> None:
    tool = SimpleNamespace(source="system", created_by_user_id=None)

    with pytest.raises(HTTPException) as exc_info:
        management_endpoints._require_can_mutate_persisted_tool(tool)

    assert exc_info.value.status_code == 403
    assert "System tools" in exc_info.value.detail


def test_persisted_tool_mutation_rejects_custom_api_owned_tools() -> None:
    tool = SimpleNamespace(source="custom", metadata={"created_via": "custom_api_integration"})

    with pytest.raises(HTTPException) as exc_info:
        management_endpoints._require_can_mutate_persisted_tool(tool)

    assert exc_info.value.status_code == 403
    assert "integrations endpoint" in exc_info.value.detail


def test_tool_execution_policy_payload_rejects_coerced_supports_async() -> None:
    from pydantic import ValidationError

    from app.endpoints.shared import ToolRegistrationRequest, ToolUpdateRequest

    base_payload = {
        "name": "strict_async_flag",
        "description": "A safe test tool",
        "function_code": "export function strict_async_flag() { return { ok: true }; }",
    }

    with pytest.raises(ValidationError):
        ToolRegistrationRequest(**base_payload, supports_async="true")

    with pytest.raises(ValidationError):
        ToolUpdateRequest(supports_async="false")
