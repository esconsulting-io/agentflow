from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import tools
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.process_settings import configure_process_settings

_VALID = {"valid": True, "errors": [], "sandbox_unavailable": False, "message": None}


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(tools.router)
    app.add_exception_handler(ApiError, api_error_handler)
    admin = authenticated_principal_fixture(
        user_id="tool-admin", tenant_name="tenant-a", token_scopes=("agentflow:admin",)
    )
    app.dependency_overrides[tools.get_current_user] = lambda: admin
    # Validation must never cross into registration or persistence.
    monkeypatch.setattr(tools.ToolService, "create_tool", AsyncMock(side_effect=AssertionError("registered")))
    with TestClient(app) as client:
        yield client


def payload(**changes):
    return {
        "name": "calculate_discount",
        "export_name": "calculate_discount",
        "description": "Calculate a discounted price",
        "function_code": "export function calculate_discount(price) { return price; }",
        "args_schema": {"type": "object", "properties": {"price": {"type": "number"}}, "required": ["price"]},
        **changes,
    }


@pytest.mark.usefixtures("sugarbun_runtime")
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
        ({"args_schema": {"type": "array", "properties": {}}}, "args_schema"),
        ({"group": "x" * 129}, "group"),
    ],
)
def test_invalid_draft_returns_control_errors_without_registration(client, changes, field):
    response = client.post("/tools/validate", json=payload(**changes))
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["errors"][0]["field"] == field
    assert result["errors"][0]["message"]
    if "final_price: ;" in changes.get("function_code", ""):
        assert "line 1, column" in result["errors"][0]["message"]
        assert "file://" not in result["errors"][0]["message"]


@pytest.mark.usefixtures("sugarbun_runtime")
def test_validation_uses_registration_contract_without_execution(client):
    body = payload(
        description="",
        function_code=(
            "throw new Error('must not execute'); export function calculate_discount(price) { return price; }"
        ),
    )
    response = client.post("/tools/validate", json=body)
    assert response.status_code == 200
    result = response.json()
    permissions = result.pop("permissions")
    assert result == _VALID
    assert permissions["network_hosts"] == []
    assert permissions["parameters"] == ["price"]
    assert len(permissions["fingerprint"]) == 64
    request = tools.ToolCreateRequest.model_validate(body)
    resolved = tools.resolve_sandbox_runtime(**tools._sandbox_runtime_arguments(request))
    assert resolved["args_schema"] == body["args_schema"]
    assert request.description == ""


def test_unavailable_parser_is_recoverable(client, monkeypatch):
    configure_process_settings(monkeypatch, SUGARBUN_CLI="/missing/sugarbun")
    response = client.post("/tools/validate", json=payload())
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["sandbox_unavailable"] is True
    assert result["errors"] == []
    assert "retry" in result["message"]


def test_validate_route_is_registered_on_the_tools_router():
    """The UI disables Save until this exact route answers, so its absence is a product outage.

    SugarBun-free on purpose: every other case here skips without the parser, which
    is how a missing route reached a release unnoticed.
    """
    routes = {(route.path, method) for route in tools.router.routes for method in getattr(route, "methods", set())}
    assert ("/tools/validate", "POST") in routes


def test_valid_draft_reports_valid_without_registering(client, monkeypatch):
    monkeypatch.setattr(
        tools,
        "resolve_sandbox_runtime",
        lambda **arguments: {
            "args_schema": arguments["args_schema"],
            "param_names": ["price"],
            "integration_dependencies": [],
            "network_allowlist": [],
        },
    )
    response = client.post("/tools/validate", json=payload())
    assert response.status_code == 200
    result = response.json()
    permissions = result.pop("permissions")
    assert result == _VALID
    assert permissions["network_hosts"] == []
    assert permissions["parameters"] == ["price"]
    assert len(permissions["fingerprint"]) == 64


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Regression from the Deno cutover: `deno check` reported `integration` used without a runtime import, and "
        "SugarBun's inspect and bundle do not type-check, so the draft validates and fails at its first call instead. "
        "Needs an unbound-identifier diagnostic in `sugarbun inspect` (or an accepted gap) before this ships."
    ),
)
@pytest.mark.parametrize("declaration", ["", 'import type { integration } from "@agentflow/sandbox";'])
def test_validation_rejects_missing_runtime_sandbox_import(client, declaration, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    body = payload(
        function_code=declaration + "\nexport async function calculate_discount(price) { "
        'return integration.client("qa_api").get("/?price=" + price); }'
    )
    response = client.post("/tools/validate", json=body)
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
    response = client.post("/tools/validate", json=payload(function_code=source))
    assert response.status_code == 200
    result = response.json()
    permissions = result.pop("permissions")
    assert result == _VALID
    assert permissions["network_hosts"] == []
    assert permissions["parameters"] == ["price"]
    assert len(permissions["fingerprint"]) == 64


def test_validation_requires_a_signed_in_user(client):
    runtime = authenticated_principal_fixture(
        user_id="tool-member", tenant_name="tenant-a", token_use="runtime_session"
    )
    client.app.dependency_overrides[tools.get_current_user] = lambda: runtime
    response = client.post("/tools/validate", json=payload())
    assert response.status_code == 403
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "permission_denied",
        "message": "A signed-in user is required to change tools.",
        "details": None,
        "detail": "A signed-in user is required to change tools.",
    }


@pytest.mark.usefixtures("sugarbun_runtime")
def test_review_lists_resolved_network_permissions_and_refuses_stale_save(client):
    body = payload(
        function_code="""/**
 * @tool
 * @name calculate_discount
 * @description Calculate a discounted price.
 * @param price - Price.
 * @allowNet ["api.example.com"]
 */
 export function calculate_discount(price) { return price; }"""
    )
    response = client.post("/tools/validate", json=body)
    assert response.status_code == 200
    review = response.json()["permissions"]
    assert review["network_hosts"] == ["api.example.com"]
    assert review["approval_required"] is True
    assert review["parameters"] == ["price"]
    assert review["execution_timeout"] == 300
    body["permission_review_fingerprint"] = review["fingerprint"]
    body["function_code"] = body["function_code"].replace("api.example.com", "other.example.com")
    rejected = client.post("/tools", json=body)
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "tool_permission_review_stale"
    assert tools.ToolService.create_tool.await_count == 0
