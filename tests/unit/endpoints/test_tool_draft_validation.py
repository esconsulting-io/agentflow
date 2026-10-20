from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from app.endpoints import management
from framework.tools.sandbox.deno_argv import deno_executable_ready

pytestmark = pytest.mark.unit


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(management.router)
    app.dependency_overrides[management.get_current_user] = lambda: object()
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", AsyncMock())
    monkeypatch.setattr(management, "require_tool_scope_for_machine", lambda *_: None)
    # Validation must never cross into registration, agent loading, or persistence.
    monkeypatch.setattr(management.ToolService, "create_tool", AsyncMock(side_effect=AssertionError("registered")))
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(side_effect=AssertionError("loaded agent")))
    with TestClient(app) as client:
        yield client


def payload(**changes):
    return {
        "name": "calculate_discount",
        "export_name": "calculate_discount",
        "description": "Calculate a discounted price",
        "function_code": "export function calculate_discount(price) { return price; }",
        "args_schema": {"type": "object", "properties": {"price": {"type": "number"}}, "required": ["price"]},
        "secure_execution": True,
        **changes,
    }


@pytest.mark.skipif(not deno_executable_ready(), reason="Requires the CI-provisioned Deno parser")
@pytest.mark.parametrize(
    "changes,field",
    [
        ({"function_code": "export function calculate_discount(price) { return { final_price: ; } }"}, "function_code"),
        ({"function_code": "export function other(price) { return price; }"}, "function_code"),
        ({"args_schema": {"type": "object", "properties": {"args": {}}, "required": ["args"]}}, "args_schema"),
        (
            {"args_schema": {"type": "object", "properties": {"price": {"type": "bogus"}}, "required": ["price"]}},
            "args_schema",
        ),
        ({"description": "x" * 4001}, "description"),
        ({"name": "x" * 129}, "name"),
        ({"export_name": "other"}, "export_name"),
        ({"function_code": "x" * 50_001}, "function_code"),
        ({"description": ""}, "description"),
        ({"args_schema": {"type": "array", "properties": {}}}, "args_schema"),
        ({"group": "x" * 129}, "group"),
    ],
)
def test_invalid_draft_returns_control_errors_without_registration(client, changes, field):
    response = client.post("/agent/main/tools/validate", json=payload(**changes))
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["errors"][0]["field"] == field
    assert result["errors"][0]["message"]
    if "final_price: ;" in changes.get("function_code", ""):
        assert "line 1, column" in result["errors"][0]["message"]
        assert "file://" not in result["errors"][0]["message"]


@pytest.mark.skipif(not deno_executable_ready(), reason="Requires the CI-provisioned Deno parser")
def test_validation_uses_registration_contract_without_execution(client):
    from app.endpoints.shared import ToolRegistrationRequest

    body = payload(
        function_code="throw new Error('must not execute'); export function calculate_discount(price) { return price; }"
    )
    response = client.post("/agent/main/tools/validate", json=body)
    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": [], "execution_tested": False}
    resolved = management._resolve_tool_registration_runtime(ToolRegistrationRequest.model_validate(body))
    assert resolved["args_schema"] == body["args_schema"]


def test_unavailable_parser_is_recoverable(client, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_DENO_PATH", "/missing/deno")
    response = client.post("/agent/main/tools/validate", json=payload())
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["unavailable"] is True
    assert result["errors"] == []
    assert "retry" in result["message"]


def test_validate_route_is_registered_on_the_agent_router():
    """The UI disables Save until this exact route answers, so its absence is a product outage.

    Deno-free on purpose: every other case here skips without the parser, which
    is how a missing route reached a release unnoticed.
    """
    routes = {(route.path, method) for route in management.router.routes for method in getattr(route, "methods", set())}
    assert ("/agent/{id}/tools/validate", "POST") in routes


def test_valid_draft_reports_valid_without_registering(client, monkeypatch):
    monkeypatch.setattr(
        management,
        "_resolve_tool_registration_runtime",
        lambda request: {"args_schema": request.args_schema},
    )
    response = client.post("/agent/main/tools/validate", json=payload())
    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": [], "execution_tested": False}


@pytest.mark.parametrize("declaration", ["", 'import type { integration } from "@agentflow/sandbox";'])
def test_validation_rejects_missing_runtime_sandbox_import(client, declaration, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    body = payload(
        function_code=declaration + "\nexport async function calculate_discount(price) { "
        'return integration.client("qa_api").get("/?price=" + price); }'
    )
    response = client.post("/agent/main/tools/validate", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["errors"][0]["field"] == "function_code"
    assert 'import { integration } from "@agentflow/sandbox"' in result["errors"][0]["message"]
    assert "file://" not in result["errors"][0]["message"]


@pytest.mark.parametrize(
    "source",
    [
        'import { integration as api } from "@agentflow/sandbox"; '
        'export async function calculate_discount(price) { return api.client("qa_api").get("/?price=" + price); }',
        'import { integration } from "@agentflow/sandbox"; '
        "export async function calculate_discount(price) { "
        'return integration.client("qa_api").get("/?price=" + price); }',
        "export function calculate_discount(price) { const integration = { value: price }; return integration.value; }",
        "export function calculate_discount(price) { "
        'return { integration: "integration.client is documentation", price }; }',
    ],
)
def test_validation_accepts_runtime_import_alias_and_local_bindings_without_execution(client, source, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    response = client.post("/agent/main/tools/validate", json=payload(function_code=source))
    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": [], "execution_tested": False}


def test_validation_requires_control_plane_permission(client, monkeypatch):
    monkeypatch.setattr(
        management, "_require_agent_control_plane_admin", AsyncMock(side_effect=HTTPException(403, "Admin required"))
    )
    response = client.post("/agent/main/tools/validate", json=payload())
    assert response.status_code == 403
    assert response.json() == {"detail": "Admin required"}
