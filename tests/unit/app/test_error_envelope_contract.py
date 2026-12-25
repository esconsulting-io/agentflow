"""Every error the application renders validates against ``ApiErrorBody`` and carries a registered code (ERR-2, C25).

One route per registered exception handler raises that handler's exception through the real application. A handler
added without a case here fails ``test_every_registered_handler_has_a_contract_case``.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError, WebSocketRequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel
import pytest
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.app import asgi
from agentflow_core.app.api_errors import (
    LEGACY_TOP_LEVEL_FIELDS,
    ApiError,
    ApiErrorBody,
    document_error_codes,
    legacy_detail_message,
)
from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
from agentflow_core.budget.errors import (
    BudgetEnforcementUnavailable,
    BudgetLimitReached,
    RunBudgetReached,
    UserBudgetLimitReached,
)
from agentflow_core.catalog.agent_resource_tool_requirements import PrivateToolAssignmentError
from agentflow_core.database.errors import DatabaseBusyError, TenantSchemaNotReady
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.error_codes import ErrorCode, registered_error_codes
from agentflow_core.execution.request_lock import RequestLockUnavailable
from agentflow_core.knowledge.upload_staging import UploadValidationError
from agentflow_core.llm.litellm_service import LLMRateLimitExceeded
from agentflow_core.llm.providers.secrets_manager import PlatformSecretUnavailable
from agentflow_core.llm.reasoning import ReasoningBudgetTooLargeError, ReasoningNotSupportedError
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.main import app
from agentflow_core.mcp.errors import McpReauthRequiredError
from agentflow_core.plugins.contracts import ScopeDirectoryLoadingError
from agentflow_core.prompts.prompt_config_service import PromptConfigReadTimeout
from agentflow_core.storage.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable

_RESETS_AT = datetime.now(UTC) + timedelta(days=3)

# exception type -> (factory, expected status, expected code)
_CASES: dict[type[BaseException], tuple[Callable[[], BaseException], int, str]] = {
    ApiError: (lambda: ApiError(409, ErrorCode.CONFLICT, "Taken.", {"name": "x"}), 409, "conflict"),
    StarletteHTTPException: (lambda: HTTPException(404, "Thing not found"), 404, "not_found"),
    DomainOperationError: (lambda: DomainOperationError("access_denied", "No."), 403, "domain_access_denied"),
    UploadValidationError: (lambda: UploadValidationError("Bad file."), 400, "knowledge_base_upload_invalid"),
    PrivateToolAssignmentError: (
        lambda: PrivateToolAssignmentError([str(UUID(int=1))]),
        409,
        "tool_private_to_creator",
    ),
    AgentRegistryUnavailable: (lambda: AgentRegistryUnavailable("down"), 503, "agent_registry_unavailable"),
    ScopeDirectoryLoadingError: (lambda: ScopeDirectoryLoadingError(), 503, "scope_directory_loading"),
    TenantSchemaNotReady: (lambda: TenantSchemaNotReady("upgrading"), 503, "tenant_schema_not_ready"),
    DatabaseBusyError: (lambda: DatabaseBusyError(scope="tenant", retry_after_seconds=2), 503, "database_busy"),
    TenantBootstrapDeferred: (lambda: TenantBootstrapDeferred("acme"), 503, "tenant_bootstrap_deferred"),
    PromptConfigReadTimeout: (lambda: PromptConfigReadTimeout(), 503, "prompt_config_unavailable"),
    RequestLockUnavailable: (lambda: RequestLockUnavailable(), 503, "request_coordination_unavailable"),
    PlatformSecretUnavailable: (lambda: PlatformSecretUnavailable("x"), 503, "platform_credential_unavailable"),
    TenantStorageNotProvisioned: (
        lambda: TenantStorageNotProvisioned("acme", "bucket"),
        503,
        "tenant_storage_not_provisioned",
    ),
    TenantStorageUnavailable: (
        lambda: TenantStorageUnavailable("acme", "bucket", "policy", retryable=True),
        503,
        "tenant_storage_unavailable",
    ),
    BudgetEnforcementUnavailable: (
        lambda: BudgetEnforcementUnavailable("Budget enforcement is unavailable."),
        503,
        "budget_enforcement_unavailable",
    ),
    BudgetLimitReached: (lambda: BudgetLimitReached(period_resets_at=_RESETS_AT), 429, "budget_limit_reached"),
    UserBudgetLimitReached: (
        lambda: UserBudgetLimitReached(period_resets_at=_RESETS_AT),
        429,
        "user_budget_limit_reached",
    ),
    RunBudgetReached: (lambda: RunBudgetReached(), 429, "run_budget_reached"),
    LLMRateLimitExceeded: (
        lambda: LLMRateLimitExceeded(scope="tenant", tenant_id="acme", user_id=None, limit=5, retry_after_seconds=7),
        429,
        "llm_rate_limit_exceeded",
    ),
    TenantModelPolicyError: (lambda: TenantModelPolicyError("blocked"), 403, "tenant_model_policy_violation"),
    ReasoningNotSupportedError: (lambda: ReasoningNotSupportedError("no"), 422, "reasoning_not_supported"),
    ReasoningBudgetTooLargeError: (lambda: ReasoningBudgetTooLargeError("big"), 422, "validation_error"),
    McpReauthRequiredError: (
        lambda: McpReauthRequiredError(server_id="srv", server_name="Server", credential_scope="user"),
        409,
        "mcp_reauth_required",
    ),
    IntegrityError: (lambda: IntegrityError("INSERT", {}, Exception("duplicate")), 500, "server_error"),
    Exception: (lambda: RuntimeError("boom"), 500, "server_error"),
}
# Handled elsewhere: request validation runs before the route (covered below); websocket validation is not HTTP.
_NOT_ROUTE_RAISED = {RequestValidationError, WebSocketRequestValidationError}
_BODY_FIELDS = set(ApiErrorBody.model_fields)
_REGISTERED = {entry.code for entry in registered_error_codes()}


def _assert_contract(response, *, status_code: int, code: str) -> dict:
    assert response.status_code == status_code
    body = response.json()
    ApiErrorBody.model_validate(body)
    assert set(body) <= _BODY_FIELDS | LEGACY_TOP_LEVEL_FIELDS, set(body) - _BODY_FIELDS - LEGACY_TOP_LEVEL_FIELDS
    assert body["code"] == code
    assert body["code"] in _REGISTERED
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["X-AgentFlow-Error-Code"] == code
    return body


def test_every_registered_handler_has_a_contract_case():
    handled = {key for key in app.exception_handlers if isinstance(key, type)}

    assert handled - _NOT_ROUTE_RAISED == set(_CASES)


@pytest.mark.parametrize("exception_type", list(_CASES), ids=lambda exception_type: exception_type.__name__)
def test_each_handler_renders_the_one_envelope(exception_type):
    factory, status_code, code = _CASES[exception_type]
    route_path = f"/_test/error-contract/{exception_type.__name__}"

    @app.get(route_path)
    async def _raise():
        raise factory()

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path, headers={"X-Request-ID": "contract"})
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]

    _assert_contract(response, status_code=status_code, code=code)


def test_request_validation_and_router_errors_render_the_one_envelope():
    route_path = "/_test/error-contract/validation"

    class _Payload(BaseModel):
        name: str

    @app.post(route_path)
    async def _accept(payload: _Payload) -> dict[str, str]:
        return {"name": payload.name}

    client = TestClient(app)
    try:
        invalid = client.post(route_path, json={})
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]

    _assert_contract(invalid, status_code=422, code="request_invalid")
    _assert_contract(client.get("/_test/error-contract/missing-route"), status_code=404, code="not_found")
    _assert_contract(client.post("/health"), status_code=405, code="method_not_allowed")


def test_api_error_mirrors_legacy_detail_from_message_or_details():
    plain_path, structured_path = "/_test/error-contract/plain", "/_test/error-contract/structured"

    @app.get(plain_path)
    async def _plain():
        raise ApiError(404, ErrorCode.NOT_FOUND, "Thing not found")

    @app.get(structured_path)
    async def _structured():
        raise ApiError(409, ErrorCode.CONFLICT, "Taken.", {"operation": "create", "path": "a/b"})

    client = TestClient(app)
    try:
        plain = _assert_contract(client.get(plain_path), status_code=404, code="not_found")
        structured = _assert_contract(client.get(structured_path), status_code=409, code="conflict")
    finally:
        app.router.routes[:] = [
            route for route in app.router.routes if getattr(route, "path", None) not in {plain_path, structured_path}
        ]

    assert plain["detail"] == "Thing not found"
    assert structured["detail"] == {
        "code": "conflict",
        "error_code": "conflict",
        "message": "Taken.",
        "operation": "create",
        "path": "a/b",
    }


def test_api_error_is_an_http_exception_with_the_message_as_detail():
    error = ApiError(403, ErrorCode.PERMISSION_DENIED, "No.", headers={"Retry-After": "5"})

    assert isinstance(error, HTTPException)
    assert (error.status_code, error.detail, error.code, error.retry_after_seconds) == (
        403,
        "No.",
        "permission_denied",
        5,
    )


def test_api_error_rejects_unregistered_codes():
    with pytest.raises(TypeError, match="not registered"):
        ApiError(409, "conflict", "Taken.")  # type: ignore[arg-type]


def test_openapi_publishes_the_error_code_registry():
    schema = document_error_codes({"openapi": "3.1.0"})

    assert schema["x-error-codes"] == [
        {
            "code": entry.code,
            "owner": entry.owner,
            "description": entry.description,
            "transitional": entry.transitional,
        }
        for entry in registered_error_codes()
    ]
    transitional = {entry["code"] for entry in schema["x-error-codes"] if entry["transitional"]}
    assert {"bad_request", "not_found", "conflict"} <= transitional
    assert "agent_not_found" not in transitional
    assert asgi.document_error_codes is document_error_codes


_DICT_DETAIL = {"code": "approval_resolved", "message": "Already resolved.", "approval_status": "approved"}
_ERROR_ONLY_DETAIL = {"error": "native_install_not_started", "message": None}
_HEADER_CODED_DETAIL = {"error_code": "turn_in_flight", "message": "A turn is running.", "run_id": "r1"}
_HEADER_CODED = {"X-AgentFlow-Error-Code": "turn_in_flight"}

# (HTTPException the site raised, ApiError it raises now): ES-1032 conversions must not change the wire.
_WIRE_NEUTRAL_CONVERSIONS: dict[str, tuple[Callable[[], HTTPException], Callable[[], ApiError]]] = {
    "string detail": (
        lambda: HTTPException(404, "Thing not found"),
        lambda: ApiError(404, ErrorCode.NOT_FOUND, "Thing not found"),
    ),
    "retry-after header": (
        lambda: HTTPException(503, "Server at streaming capacity", headers={"Retry-After": "1"}),
        lambda: ApiError(
            503, ErrorCode.SERVICE_UNAVAILABLE, "Server at streaming capacity", headers={"Retry-After": "1"}
        ),
    ),
    "dict detail": (
        lambda: HTTPException(409, detail=_DICT_DETAIL),
        lambda: ApiError(
            409, ErrorCode.CONFLICT, legacy_detail_message(_DICT_DETAIL), _DICT_DETAIL, legacy_detail=_DICT_DETAIL
        ),
    ),
    "dict detail read through its error key": (
        lambda: HTTPException(503, detail=_ERROR_ONLY_DETAIL),
        lambda: ApiError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            legacy_detail_message(_ERROR_ONLY_DETAIL),
            _ERROR_ONLY_DETAIL,
            legacy_detail=_ERROR_ONLY_DETAIL,
        ),
    ),
    "code carried in the header": (
        lambda: HTTPException(409, detail=_HEADER_CODED_DETAIL, headers=_HEADER_CODED),
        lambda: ApiError(
            409,
            ErrorCode.TURN_IN_FLIGHT,
            legacy_detail_message(_HEADER_CODED_DETAIL),
            _HEADER_CODED_DETAIL,
            legacy_detail=_HEADER_CODED_DETAIL,
        ),
    ),
    "410": (lambda: HTTPException(410, "Expired."), lambda: ApiError(410, ErrorCode.GONE, "Expired.")),
    "415": (
        lambda: HTTPException(415, "Unsupported file."),
        lambda: ApiError(415, ErrorCode.UNSUPPORTED_MEDIA_TYPE, "Unsupported file."),
    ),
}


@pytest.mark.parametrize("case", list(_WIRE_NEUTRAL_CONVERSIONS))
def test_converted_raise_sites_render_exactly_what_their_http_exception_rendered(case):
    before_factory, after_factory = _WIRE_NEUTRAL_CONVERSIONS[case]
    before_path, after_path = "/_test/error-contract/before", "/_test/error-contract/after"

    @app.get(before_path)
    async def _before():
        raise before_factory()

    @app.get(after_path)
    async def _after():
        raise after_factory()

    client = TestClient(app)
    try:
        before = client.get(before_path, headers={"X-Request-ID": "wire"})
        after = client.get(after_path, headers={"X-Request-ID": "wire"})
    finally:
        app.router.routes[:] = [
            route for route in app.router.routes if getattr(route, "path", None) not in {before_path, after_path}
        ]

    assert after.status_code == before.status_code
    assert after.content == before.content
    assert dict(after.headers) == dict(before.headers)
