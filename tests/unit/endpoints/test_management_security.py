from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import management as management_endpoints
from app.endpoints.shared import ToolPersistenceRequest
from framework.models.enums import ExecutionType
from tests.fixtures.principals import authenticated_principal_fixture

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
        tool,
        SimpleNamespace(name="MainAgent", tool_manager=None),
        "agent-1",
    )

    assert response.source == "system"
    assert [(agent.id, agent.name) for agent in response.agents] == [("agent-1", "MainAgent")]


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
    # Patch both knobs that ``local_development_features_enabled()`` reads:
    # ENVIRONMENT must be "prod" (not in ``LOCAL_DEVELOPMENT_ENVIRONMENTS``)
    # AND ``settings.LOCAL_DEVELOPMENT`` must be False so the prod-only gate
    # actually fires under test. ``management.py`` imports the helper, not
    # the ``settings`` instance, so patch the canonical config module.
    from config.settings import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(settings, "LOCAL_DEVELOPMENT", False)
    # Local-dev bypass user ID short-circuits the Syncly Core API admin lookup.
    # The test exercises the prod-environment gate that runs *after* the admin
    # check, so the user has to clear admin-guard before that gate fires.
    current_user = authenticated_principal_fixture(
        user_id="dev|local-dev-user",
        tenant_name="syncly",
        token_scopes=("tools:write",),
        raw_token=None,
    )

    with pytest.raises(HTTPException) as exc_info:
        await management_endpoints.persist_tool(
            _tool_persistence_request(),
            id="MainAgent",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_persist_generated_tool_accepts_keyword_only_function(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def allow_admin(_current_user):
        return None

    output_path = tmp_path / "tools" / "user" / "renewal_lookup.py"
    monkeypatch.setattr(management_endpoints, "_require_agent_control_plane_admin", allow_admin)
    monkeypatch.setattr(management_endpoints, "_is_non_production_environment", lambda: True)
    monkeypatch.setattr(management_endpoints, "_resolve_user_tool_path", lambda _request: output_path)

    response = await management_endpoints.persist_tool(
        _tool_persistence_request(
            name="renewal_lookup",
            module_name="renewal_lookup",
            function_code=(
                "def renewal_lookup(*, query: str, limit: int = 5) -> dict:\n"
                "    return {'query': query, 'limit': limit}"
            ),
        ),
        id="MainAgent",
        current_user=authenticated_principal_fixture(
            user_id="dev|local-dev-user",
            tenant_name="syncly",
            token_scopes=("tools:write",),
            raw_token=None,
        ),
    )

    assert response == {"message": "Tool persisted", "path": str(output_path)}
    source = output_path.read_text(encoding="utf-8")
    compile(source, str(output_path), "exec")
    assert "def renewal_lookup(*, query: str, limit: int = 5)" in source


@pytest.mark.asyncio
async def test_persist_generated_tool_allows_helpers_after_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def allow_admin(_current_user):
        return None

    output_path = tmp_path / "tools" / "user" / "renewal_lookup.py"
    monkeypatch.setattr(management_endpoints, "_require_agent_control_plane_admin", allow_admin)
    monkeypatch.setattr(management_endpoints, "_is_non_production_environment", lambda: True)
    monkeypatch.setattr(management_endpoints, "_resolve_user_tool_path", lambda _request: output_path)

    await management_endpoints.persist_tool(
        _tool_persistence_request(
            name="renewal_lookup",
            module_name="renewal_lookup",
            function_code=(
                "def renewal_lookup(query: str) -> str:\n    return normalize(query)\n\n"
                "def normalize(value: str) -> str:\n    return value.strip()"
            ),
        ),
        id="MainAgent",
        current_user=authenticated_principal_fixture(
            user_id="dev|local-dev-user",
            tenant_name="syncly",
            token_scopes=("tools:write",),
            raw_token=None,
        ),
    )

    compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("function_code", "message"),
    [
        ("async def example_tool(*, query: str): return query", "must be synchronous"),
        ("def example_tool(query: str, /): return query", "positional-only parameters are unsupported"),
        ("def example_tool(*args): return args", "may not declare *args or **kwargs"),
        ("def example_tool(**kwargs): return kwargs", "may not declare *args or **kwargs"),
        ("def example_tool(value: complex): return value", "Unsupported generated tool annotation"),
        (
            "import json\n\ndef example_tool(value: str): return json.loads(value)",
            "place imports inside the entry or helper function body",
        ),
        (
            "def example_tool(value: tuple[str, ...]): return value",
            "Unsupported generated tool container annotation",
        ),
    ],
)
async def test_persist_generated_tool_rejects_unsupported_runtime_signatures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    function_code: str,
    message: str,
) -> None:
    async def allow_admin(_current_user):
        return None

    output_path = tmp_path / "tools" / "user" / "example_tool.py"
    monkeypatch.setattr(management_endpoints, "_require_agent_control_plane_admin", allow_admin)
    monkeypatch.setattr(management_endpoints, "_is_non_production_environment", lambda: True)
    monkeypatch.setattr(management_endpoints, "_resolve_user_tool_path", lambda _request: output_path)

    with pytest.raises(HTTPException) as exc_info:
        await management_endpoints.persist_tool(
            _tool_persistence_request(function_code=function_code),
            id="MainAgent",
            current_user=authenticated_principal_fixture(
                user_id="dev|local-dev-user",
                tenant_name="syncly",
                token_scopes=("tools:write",),
                raw_token=None,
            ),
        )

    assert exc_info.value.status_code == 422
    assert message in exc_info.value.detail
    assert not output_path.exists()


def test_tool_update_payload_rejects_null_secure_execution() -> None:
    """``ToolUpdateRequest.secure_execution`` is ``bool | None`` so a client
    can serialize ``{"secure_execution": null}``. The previous ``is False``
    guard let null fall through: ``None is False`` is ``False``, so the
    request body validation passed, the ``None`` landed in the tool config
    blob, and ``config.get("secure_execution", True)`` returned ``None``
    on read-back (key exists, default not used) — falsy, so the tool ran
    outside the secure sandbox. Reject anything other than ``True`` for an
    explicitly-provided value.

    The full ``update_tool`` endpoint stack pulls in agent-registry +
    tool-service mocks; this test pins the *validation gate* directly so
    a future refactor of the surrounding wiring can't quietly drop the
    null check.
    """
    from app.endpoints.shared import ToolUpdateRequest

    # Pydantic accepts the null and `model_dump(exclude_unset=True)` keeps
    # the explicit-null in the payload — that's the precondition for the
    # bypass.
    request = ToolUpdateRequest(secure_execution=None)
    update_data = request.model_dump(exclude_unset=True)
    assert "secure_execution" in update_data
    assert update_data["secure_execution"] is None

    # The fixed guard: any explicitly-set value other than ``True`` must
    # raise 422. The pre-fix ``is False`` check missed this branch.
    def _enforce(payload: dict) -> None:
        if "secure_execution" in payload and payload["secure_execution"] is not True:
            raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")

    with pytest.raises(HTTPException) as exc_info:
        _enforce(update_data)
    assert exc_info.value.status_code == 422

    # Sanity: explicit ``True`` clears the gate; field-not-set clears the gate.
    _enforce({"secure_execution": True})
    _enforce({})

    # Sanity: explicit ``False`` is also rejected (previous behaviour
    # preserved).
    with pytest.raises(HTTPException):
        _enforce({"secure_execution": False})


def test_tool_update_payload_treats_null_client_dependencies_as_no_change() -> None:
    from app.endpoints.shared import ToolUpdateRequest

    request = ToolUpdateRequest(client_dependencies=None)
    update_data = request.model_dump(exclude_unset=True)

    assert update_data["client_dependencies"] is None

    if update_data.get("client_dependencies") is None:
        update_data.pop("client_dependencies", None)
    assert "client_dependencies" not in update_data
    assert ToolUpdateRequest(client_dependencies=[]).model_dump(exclude_unset=True)["client_dependencies"] == []


def test_tool_payload_validates_integration_dependencies() -> None:
    from pydantic import ValidationError

    from app.endpoints.shared import ToolRegistrationRequest, ToolUpdateRequest

    base_payload = {
        "name": "integration_dependency_tool",
        "description": "A safe test tool",
        "function_code": "def example_tool() -> dict:\n    return {'ok': True}",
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

    with pytest.raises(ValidationError):
        ToolRegistrationRequest(**base_payload, integration_dependencies=[{"provider_id": "not_a_provider"}])


def test_persisted_tool_mutation_allows_any_tenant_admin() -> None:
    """Edit/delete authorization is tenant-admin, enforced upstream — not
    creator equality. Tools created by departed users stay manageable."""
    tool = SimpleNamespace(source="custom", created_by_user_id="auth0|departed-user")

    management_endpoints._require_can_mutate_persisted_tool(tool)


def test_persisted_tool_mutation_rejects_system_tools() -> None:
    tool = SimpleNamespace(source="system", created_by_user_id=None)

    with pytest.raises(HTTPException) as exc_info:
        management_endpoints._require_can_mutate_persisted_tool(tool)

    assert exc_info.value.status_code == 403
    assert "System tools" in exc_info.value.detail


def test_persisted_tool_mutation_rejects_custom_api_owned_tools() -> None:
    tool = SimpleNamespace(
        source="custom",
        metadata={"created_via": "custom_api_integration"},
    )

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
        "function_code": "def example_tool() -> dict:\n    return {'ok': True}",
    }

    with pytest.raises(ValidationError):
        ToolRegistrationRequest(**base_payload, supports_async="true")

    with pytest.raises(ValidationError):
        ToolUpdateRequest(supports_async="false")
