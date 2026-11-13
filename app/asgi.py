from datetime import datetime, timezone
from functools import cache
import logging
import math
import os
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api_errors import ApiError, api_error_handler
from app.endpoints import (
    admin_router,
    admin_scopes_router,
    agent_lab_evaluations_router,
    agent_lab_router,
    agents_router,
    artifact_types_router,
    attachments_router,
    batches_router,
    brand_profile_router,
    budget_router,
    cancellation_router,
    capabilities_router,
    conversation_topics_router,
    delegation_events_router,
    document_viewer_router,
    evals_router,
    evaluation_configurations_router,
    execution_router,
    files_router,
    goal_continuations_internal_router,
    guardrails_router,
    integrations_router,
    internal_execution_router,
    kb_creation_operations_router,
    knowledge_bases_catalog_router,
    llm_internal_router,
    llm_router,
    manifests_router,
    mcp_oauth_callback_router,
    mcp_servers_router,
    memory_router,
    mention_types_router,
    meta_router,
    model_catalog_router,
    prompt_blocks_router,
    prompts_router,
    runtime_auth_router,
    scheduled_jobs_internal_router,
    scopes_runtime_router,
    settings_router,
    skills_router,
    slack_admin_router,
    slack_events_router,
    slack_user_links_router,
    teams_router,
    tenant_provisioning_router,
    tenant_settings_router,
    toolkits_router,
    tools_router,
    universal_attachments_router,
    usage_router,
    wiki_router,
)
from app.endpoints.approval import router as approval_router
from app.endpoints.artifact_views import router as artifact_views_router
from app.endpoints.artifacts import router as artifacts_router
from app.endpoints.conversations import router as conversations_router
from app.endpoints.knowledge_bases import router as knowledge_bases_router
from app.endpoints.questions import router as questions_router
from app.endpoints.shared import AGENTFLOW_ERROR_CODE_HEADER
from app.lifespan import lifespan
from app.middleware.compression_middleware import SelectiveGZipMiddleware
from app.middleware.public_routes import public_docs_enabled as public_api_docs_enabled
from app.middleware.rate_limit import HeavyRouteRateLimitMiddleware
from app.middleware.request_size_limit import RequestSizeLimitMiddleware, get_max_request_body_bytes
from app.middleware.tracing_middleware import TracingMiddleware
from app.schemas.errors import ApiErrorEnvelope
from app.schemas.system import HealthResponse, ReadinessResponse, RootResponse
from config.settings import local_development_features_enabled
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
from framework.database.errors import DatabaseBusyError
from framework.llm.litellm_service import (
    BudgetEnforcementUnavailable,
    BudgetLimitReached,
    LLMRateLimitExceeded,
    TenantBudgetExceeded,
    UserBudgetExceeded,
)
from framework.llm.model_registry import ReasoningBudgetTooLargeError, ReasoningNotSupportedError
from framework.logging.enhanced_logger import get_logger, request_id_var
from framework.mcp.token_refresh import McpReauthRequiredError
from framework.plugins.contracts import ScopeDirectoryLoadingError
from framework.security.redaction import redact_text
from framework.services.agent_chat_error_classifier import (
    PROMPT_CONFIG_RETRY_AFTER_SECONDS,
    PROMPT_CONFIG_UNAVAILABLE_MESSAGE,
    REASONING_BUDGET_TOO_LARGE_MESSAGE,
)
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.services.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable
from framework.services.tenant_llm_service import TenantModelPolicyError
from framework.utils.request_dedup import (
    REQUEST_LOCK_UNAVAILABLE_MESSAGE,
    RequestLockUnavailable,
)

logger = get_logger()


class _UvicornAccessFilter(logging.Filter):
    """Drop access logs for health/docs paths to reduce noise."""

    _NOISY_PATHS = ("/health", "/ready", "/docs", "/redoc", "/openapi.json")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(path in msg for path in self._NOISY_PATHS)


logging.getLogger("uvicorn.access").addFilter(_UvicornAccessFilter())


log_level = os.getenv("LOG_LEVEL", "INFO")
try:
    logger.set_verbosity(log_level)
    logger.info(f"Log level set to {log_level.upper()}")
except ValueError as e:
    logger.set_verbosity(logging.INFO)
    logger.warning(f"Invalid LOG_LEVEL '{log_level}': {e}. Defaulting to INFO.")


app = FastAPI(
    title="AgentFlow API",
    description="AI agent orchestration framework with knowledge base integration and streaming support.",
    version="1.0.0",
    docs_url="/docs" if public_api_docs_enabled() else None,
    redoc_url="/redoc" if public_api_docs_enabled() else None,
    openapi_url="/openapi.json" if public_api_docs_enabled() else None,
    servers=[
        {"url": "http://localhost:8000", "description": "Development server"},
    ],
    lifespan=lifespan,
)


_cors_raw = os.getenv("CORS_ALLOWED_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]

_DEFAULT_CORS_ORIGIN_REGEX = (
    r"^https://[a-z0-9-]+(\.next)?\.useagentflow\.co$"
    r"|^https://[a-z0-9-]+\.agentflow-staging\.useagentflow\.co$"
    r"|^https://[a-z0-9-]+(\.next)?\.syncly\.us$"
    r"|^https?://[a-z0-9-]+(\.next)?\.(syncly-dev\.net|syncly-dev\.us)$"
    r"|^https://[a-z0-9-]+\.syncly-staging\.us$"
    r"|^http://(localhost|127\.0\.0\.1):\d+$"
)
_CORS_ORIGIN_REGEX = os.getenv("CORS_ALLOWED_ORIGIN_REGEX", _DEFAULT_CORS_ORIGIN_REGEX)
# Response headers the API contract tells cross-origin browser clients to read.
_CORS_EXPOSE_HEADERS = ("Retry-After", AGENTFLOW_ERROR_CODE_HEADER)

# Gzip JSON/text >1KB. SSE (text/event-stream) is skipped — buffering
# events to compress adds latency for ~zero savings on tiny payloads.
app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

app.add_middleware(TracingMiddleware)

app.add_middleware(RequestSizeLimitMiddleware, max_body_bytes=get_max_request_body_bytes())

app.add_middleware(HeavyRouteRateLimitMiddleware)

# Add CORS last so Starlette wraps it around all other user middleware.
# Browser clients then receive CORS headers even for middleware-generated
# errors such as the request-size guard's 413 response.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=_CORS_ORIGIN_REGEX,
    allow_credentials="*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=list(_CORS_EXPOSE_HEADERS),
)


def _current_request_id(request: Request) -> str:
    return request_id_var.get(None) or request.headers.get("X-Request-ID") or "unknown"


def _message_from_detail(detail) -> str:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return "Request validation failed"
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("error")
        if isinstance(message, str):
            return message
    return str(detail)


_STATUS_CODE_TO_ERROR_CODE: dict[int, str] = {
    400: "bad_request",
    401: "authentication_required",
    403: "permission_denied",
    404: "not_found",
    409: "conflict",
    413: "request_too_large",
    422: "validation_error",
    429: "rate_limited",
    503: "service_unavailable",
}


def _default_error_code(status_code: int) -> str:
    code = _STATUS_CODE_TO_ERROR_CODE.get(status_code)
    if code is not None:
        return code
    if status_code >= 500:
        return "server_error"
    return f"http_{status_code}"


@cache
def _structured_errors_enabled() -> bool:
    """Resolve the structured-error toggle once. The env is fixed post-boot,
    so this runs per error response otherwise. Tests that flip the env can
    call ``_structured_errors_enabled.cache_clear()``.
    """
    raw = os.getenv("AGENTFLOW_STRUCTURED_ERRORS")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return os.getenv("ENVIRONMENT", "dev").strip().lower() not in {"dev", "development", "test", "testing", "local"}


def _api_error_content(
    request: Request,
    *,
    status_code: int,
    detail,
    code: str | None = None,
    message: str | None = None,
    details=None,
    retry_after_seconds: int | None = None,
    extra: dict | None = None,
) -> dict:
    if not _structured_errors_enabled():
        if extra:
            return jsonable_encoder(extra)
        return jsonable_encoder({"detail": detail})

    resolved_message = message or _message_from_detail(detail)
    resolved_code = code or _default_error_code(status_code)
    api_error = ApiErrorEnvelope(
        code=resolved_code,
        message=resolved_message,
        request_id=_current_request_id(request),
        details=details,
        retry_after_seconds=retry_after_seconds,
    )
    content = dict(extra or {})
    content.update(api_error.model_dump(exclude_none=True))
    # Keep the historical FastAPI `detail` key while SDKs and clients migrate
    # to the stable AgentFlow error fields above.
    content.setdefault("detail", detail)
    return jsonable_encoder(content)


app.add_exception_handler(ApiError, api_error_handler)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    response = JSONResponse(
        status_code=exc.status_code,
        content=_api_error_content(request, status_code=exc.status_code, detail=exc.detail),
        headers=exc.headers,
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    response = JSONResponse(
        status_code=422,
        content=_api_error_content(
            request,
            status_code=422,
            detail=exc.errors(),
            details=exc.errors(),
        ),
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(AgentRegistryUnavailable)
async def agent_registry_unavailable_handler(request: Request, exc: AgentRegistryUnavailable):
    response = JSONResponse(
        status_code=503,
        content=_api_error_content(
            request,
            status_code=503,
            detail=str(exc),
            code="agent_registry_unavailable",
            message="Agent registry unavailable",
            details=exc.to_details(),
        ),
    )
    return _attach_cors_headers(request, response)


_CORS_ORIGIN_REGEX_COMPILED = re.compile(_CORS_ORIGIN_REGEX)

# CORS spec forbids `Allow-Origin: *` with `Allow-Credentials: true`.
# CORSMiddleware disables credentials in wildcard mode; mirror that here.
_CORS_ALLOW_WILDCARD = "*" in _cors_origins
_CORS_ALLOW_CREDENTIALS = not _CORS_ALLOW_WILDCARD


def _attach_cors_headers(request: Request, response: JSONResponse) -> JSONResponse:
    """Set CORS headers on error responses where CORSMiddleware may not run.

    Some exception paths (notably handler-emitted responses on early
    server crashes) bypass the middleware chain. The SPA drops bodies
    without ``Access-Control-Allow-Origin``, so we set them defensively
    — idempotent when the middleware would have set them anyway.
    """
    origin = request.headers.get("origin")
    if not origin:
        return response
    if _CORS_ALLOW_WILDCARD:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Expose-Headers"] = ", ".join(_CORS_EXPOSE_HEADERS)
        return response
    allowed = origin in _cors_origins or bool(_CORS_ORIGIN_REGEX_COMPILED.fullmatch(origin))
    if not allowed:
        return response
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Expose-Headers"] = ", ".join(_CORS_EXPOSE_HEADERS)
    # Vary: Origin keeps proxies from caching the per-tenant header across origins.
    existing_vary = response.headers.get("vary")
    response.headers["Vary"] = f"{existing_vary}, Origin" if existing_vary else "Origin"
    if _CORS_ALLOW_CREDENTIALS:
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


def _retry_after_seconds(period_resets_at: datetime) -> int:
    now = datetime.now(timezone.utc)
    return max(int(math.ceil((period_resets_at - now).total_seconds())), 1)


def _structured_error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    category: str,
    message: str,
    retryable: bool,
    retry_after_seconds: int | None = None,
    extra_fields: dict[str, object] | None = None,
) -> JSONResponse:
    extra = {
        "error": code,
        "error_source": "agentflow",
        "error_category": category,
        "retryable": retryable,
        "message": message,
    }
    if extra_fields:
        extra.update(extra_fields)
    headers = {"Retry-After": str(retry_after_seconds)} if retry_after_seconds is not None else None
    response = JSONResponse(
        status_code=status_code,
        content=_api_error_content(
            request,
            status_code=status_code,
            detail=message,
            code=code,
            retry_after_seconds=retry_after_seconds,
            extra=extra,
        ),
        headers=headers,
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(ScopeDirectoryLoadingError)
async def scope_directory_loading_handler(request: Request, exc: ScopeDirectoryLoadingError):
    """Expose background directory hydration as an expected, retryable condition."""
    retry_after_seconds = max(1, math.ceil(exc.retry_after_seconds))
    logger.info(
        f"Scope directory loading at {request.url.path}",
        event="scope.directory.loading",
        data={"path": request.url.path, "retry_after_seconds": retry_after_seconds},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="scope_directory_loading",
        category="scope_directory",
        message="Scope directory options are still loading. Retry shortly.",
        retryable=True,
        retry_after_seconds=retry_after_seconds,
    )


@app.exception_handler(DatabaseBusyError)
async def database_busy_error_handler(request: Request, exc: DatabaseBusyError):
    """Map opt-in database admission saturation to a bounded retryable response."""
    logger.warning(
        f"Database admission saturated at {request.url.path}",
        event="database.admission.saturated",
        data={
            "scope": exc.scope,
            "retry_after_seconds": exc.retry_after_seconds,
            "path": request.url.path,
        },
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="database_busy",
        category="database_capacity",
        message="Database capacity is temporarily unavailable. Retry shortly.",
        retryable=True,
        retry_after_seconds=exc.retry_after_seconds,
        extra_fields={"scope": exc.scope},
    )


@app.exception_handler(TenantBootstrapDeferred)
async def tenant_bootstrap_deferred_handler(request: Request, exc: TenantBootstrapDeferred):
    """Expose transient catalog contention during explicit provisioning."""
    logger.warning(
        f"Tenant bootstrap deferred at {request.url.path}",
        event="tenant.bootstrap.deferred",
        data={"tenant": exc.tenant, "path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="tenant_bootstrap_deferred",
        category="tenant_bootstrap",
        message="Tenant catalog convergence is already in progress. Retry shortly.",
        retryable=True,
        retry_after_seconds=exc.retry_after_seconds,
    )


@app.exception_handler(PromptConfigReadTimeout)
async def prompt_config_read_timeout_handler(request: Request, _exc: PromptConfigReadTimeout):
    """Report a bounded required-context read failure as retryable."""
    logger.warning(
        f"Prompt configuration read timed out at {request.url.path}",
        event="prompt_config.read_timeout",
        data={"path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="prompt_config_unavailable",
        category="required_context",
        message=PROMPT_CONFIG_UNAVAILABLE_MESSAGE,
        retryable=True,
        retry_after_seconds=PROMPT_CONFIG_RETRY_AFTER_SECONDS,
    )


@app.exception_handler(RequestLockUnavailable)
async def request_lock_unavailable_handler(request: Request, exc: RequestLockUnavailable):
    """Reject work when distributed request ownership cannot be confirmed."""
    logger.warning(
        f"Request coordination unavailable at {request.url.path}",
        event="request_dedup.unavailable",
        data={"path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="request_coordination_unavailable",
        category="request_coordination",
        message=REQUEST_LOCK_UNAVAILABLE_MESSAGE,
        retryable=True,
        retry_after_seconds=exc.retry_after_seconds,
    )


@app.exception_handler(TenantStorageNotProvisioned)
async def tenant_storage_not_provisioned_handler(request: Request, exc: TenantStorageNotProvisioned):
    """Map a missing tenant S3 bucket to an actionable 503.

    Bucket creation is owned by tenant provisioning, never by request paths,
    so a missing bucket is an operator problem — not a client error and not a
    generic 500.
    """
    logger.error(
        f"Tenant storage not provisioned at {request.url.path}: {exc}",
        event="tenant_storage.not_provisioned",
        data={"tenant": exc.tenant, "bucket_name": exc.bucket_name, "path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="tenant_storage_not_provisioned",
        category="tenant_storage",
        message="Tenant storage is not configured for durable knowledge-base uploads. Contact an administrator.",
        retryable=False,
    )


@app.exception_handler(TenantStorageUnavailable)
async def tenant_storage_unavailable_handler(request: Request, exc: TenantStorageUnavailable):
    """Map storage-policy validation failures to an actionable 503."""
    logger.error(
        f"Tenant storage unavailable at {request.url.path}: {exc}",
        event="tenant_storage.unavailable",
        data={"tenant": exc.tenant, "bucket_name": exc.bucket_name, "path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="tenant_storage_unavailable",
        category="tenant_storage",
        message=(
            "Tenant storage is temporarily unavailable. Try again shortly."
            if exc.retryable
            else "Tenant storage configuration requires administrator attention."
        ),
        retryable=exc.retryable,
        retry_after_seconds=30 if exc.retryable else None,
    )


@app.exception_handler(BudgetEnforcementUnavailable)
async def budget_enforcement_unavailable_handler(request: Request, exc: BudgetEnforcementUnavailable):
    """Map a missing budget-enforcement Redis to an actionable 503.

    Budget enforcement is fail-closed: without Redis no LLM or embedding
    request may dispatch. Surfacing the misconfiguration as a generic 500
    hid the root cause from operators during live testing.
    """
    logger.error(
        f"Budget enforcement unavailable at {request.url.path}: {exc}",
        event="budget_enforcement.unavailable",
        data={"path": request.url.path},
    )
    return _structured_error_response(
        request,
        status_code=503,
        code="budget_enforcement_unavailable",
        category="budget_enforcement",
        message=str(exc),
        retryable=False,
    )


@app.exception_handler(BudgetLimitReached)
async def budget_limit_reached_handler(request: Request, exc: BudgetLimitReached):
    """Return one privacy-safe denial for every provider-defined budget tier."""

    retry_after_seconds = _retry_after_seconds(exc.period_resets_at)
    reset_iso = exc.period_resets_at.isoformat().replace("+00:00", "Z")
    return _structured_error_response(
        request,
        status_code=429,
        code="budget_limit_reached",
        category="budget_enforcement",
        message=f"Monthly LLM budget reached. Try again after {reset_iso}.",
        retryable=False,
        retry_after_seconds=retry_after_seconds,
    )


@app.exception_handler(TenantBudgetExceeded)
async def tenant_budget_exceeded_handler(request: Request, exc: TenantBudgetExceeded):
    """Map per-tenant LLM budget exhaustion to HTTP 429 with the structured
    body the SPA's error toast renders. Field shape is part of the
    contract; ``Retry-After`` is set to seconds until window reset.
    """
    retry_after_seconds = _retry_after_seconds(exc.period_resets_at)
    reset_iso = exc.period_resets_at.isoformat().replace("+00:00", "Z")
    message = (
        f"Monthly LLM budget reached. Contact your admin or wait until "
        f"{exc.period_resets_at.date().isoformat()} for the next reset."
    )
    logger.warning(
        f"Tenant budget exceeded: tenant={exc.tenant_id} spend=${exc.current_spend:.2f} limit=${exc.limit:.2f}",
        event="tenant_budget.exceeded",
        data={
            "tenant_id": exc.tenant_id,
            "current_spend_usd": exc.current_spend,
            "tenant_cap_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
            "path": request.url.path,
        },
    )
    return _structured_error_response(
        request,
        status_code=429,
        code="tenant_budget_exceeded",
        category="tenant_budget",
        message=message,
        retryable=False,
        retry_after_seconds=retry_after_seconds,
        extra_fields={
            "current_spend_usd": exc.current_spend,
            "tenant_cap_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
        },
    )


@app.exception_handler(UserBudgetExceeded)
async def user_budget_exceeded_handler(request: Request, exc: UserBudgetExceeded):
    """Map per-user LLM budget exhaustion to HTTP 429."""
    retry_after_seconds = _retry_after_seconds(exc.period_resets_at)
    reset_iso = exc.period_resets_at.isoformat().replace("+00:00", "Z")
    message = (
        f"Monthly LLM budget reached for this user. Contact your admin or wait until {reset_iso} for the cap to reset."
    )
    logger.warning(
        f"User budget exceeded: tenant={exc.tenant_id} user={exc.user_id} "
        f"spend=${exc.current_spend:.2f} limit=${exc.limit:.2f}",
        event="user_budget.exceeded",
        data={
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "current_spend_usd": exc.current_spend,
            "user_cap_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
            "path": request.url.path,
        },
    )
    return _structured_error_response(
        request,
        status_code=429,
        code="user_budget_exceeded",
        category="user_budget",
        message=message,
        retryable=False,
        retry_after_seconds=retry_after_seconds,
        extra_fields={
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "current_spend_usd": exc.current_spend,
            "user_cap_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
        },
    )


@app.exception_handler(LLMRateLimitExceeded)
async def llm_rate_limit_exceeded_handler(request: Request, exc: LLMRateLimitExceeded):
    """Map configured shared tenant/user RPM exhaustion to HTTP 429."""
    message = f"LLM request rate limit reached. Retry in {exc.retry_after_seconds} seconds."
    logger.warning(
        f"LLM rate limit exceeded: scope={exc.scope} tenant={exc.tenant_id} user={exc.user_id} limit={exc.limit}/min",
        event="llm_rate_limit.exceeded",
        data={
            "scope": exc.scope,
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "limit_per_minute": exc.limit,
            "retry_after_seconds": exc.retry_after_seconds,
            "path": request.url.path,
        },
    )
    return _structured_error_response(
        request,
        status_code=429,
        code="llm_rate_limit_exceeded",
        category="agent_rate_limit",
        message=message,
        retryable=True,
        retry_after_seconds=exc.retry_after_seconds,
        extra_fields={
            "scope": exc.scope,
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "limit_per_minute": exc.limit,
            "retry_after_seconds": exc.retry_after_seconds,
        },
    )


@app.exception_handler(TenantModelPolicyError)
async def tenant_model_policy_error_handler(request: Request, exc: TenantModelPolicyError):
    """Map BYO model policy violations to a structured 403."""
    message = str(exc)
    logger.warning(
        f"Tenant model policy blocked LLM request at {request.url.path}: {exc}",
        event="tenant_model_policy.blocked",
        data={"path": request.url.path, "error": str(exc)},
    )
    return _structured_error_response(
        request,
        status_code=403,
        code="tenant_model_policy_violation",
        category="model_policy",
        message=message,
        retryable=False,
    )


@app.exception_handler(ReasoningNotSupportedError)
async def reasoning_not_supported_handler(request: Request, exc: ReasoningNotSupportedError):
    """Map a reasoning control the effective model cannot honour to a structured 422.

    The resolver's message names the model and its supported values, so it is
    returned verbatim (as the chat error classifier does) instead of the generic
    500 an unhandled ``ValueError`` would produce.
    """
    message = redact_text(str(exc), max_chars=512)
    logger.warning(
        f"Reasoning control rejected at {request.url.path}: {message}",
        event="llm.reasoning_unsupported",
        data={"path": request.url.path, "error": message},
    )
    return _structured_error_response(
        request,
        status_code=422,
        code="reasoning_not_supported",
        category="model_policy",
        message=message,
        retryable=False,
    )


@app.exception_handler(ReasoningBudgetTooLargeError)
async def reasoning_budget_too_large_handler(request: Request, exc: ReasoningBudgetTooLargeError):
    message = redact_text(str(exc), max_chars=512)
    logger.warning(
        f"Reasoning budget rejected at {request.url.path}: {message}",
        event="llm.reasoning_budget_too_large",
        data={"path": request.url.path, "error": message},
    )
    return _structured_error_response(
        request,
        status_code=422,
        code="validation_error",
        category="validation_error",
        message=REASONING_BUDGET_TOO_LARGE_MESSAGE,
        retryable=False,
    )


@app.exception_handler(McpReauthRequiredError)
async def mcp_reauth_required_handler(request: Request, exc: McpReauthRequiredError):
    """Map a dead MCP OAuth grant to a structured 409 so any client can route
    the re-auth prompt: tenant-scoped grants to a tenant admin, user-scoped
    grants to the affected user. The top-level string ``detail`` plus the
    ``error``/``server_id``/``credential_scope`` fields are part of the client
    contract consumed by the SDKs.
    """
    message = str(exc)
    logger.warning(
        f"MCP OAuth credential requires re-authorization at {request.url.path}: {exc}",
        event="mcp.oauth.reauth_required",
        data={"path": request.url.path, "server_id": str(exc.server_id), "credential_scope": exc.credential_scope},
    )
    return _structured_error_response(
        request,
        status_code=409,
        code="mcp_reauth_required",
        category="mcp_oauth",
        message=message,
        retryable=False,
        extra_fields={
            "server_id": str(exc.server_id),
            "credential_scope": exc.credential_scope,
        },
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    detail = str(exc) if local_development_features_enabled() else "Internal server error"
    response = JSONResponse(
        status_code=500,
        content=_api_error_content(request, status_code=500, detail=detail),
    )
    return _attach_cors_headers(request, response)


# Customer-facing routers mount under /api/v1. Internal routers keep fixed
# paths for M2M callers; / /health /ready stay at root for ALB probes.
_V1_ROUTERS = (
    admin_router,
    admin_scopes_router,
    scopes_runtime_router,
    guardrails_router,
    agent_lab_router,
    agents_router,
    agent_lab_evaluations_router,
    approval_router,
    artifact_types_router,
    artifacts_router,
    artifact_views_router,
    attachments_router,
    batches_router,
    brand_profile_router,
    budget_router,
    cancellation_router,
    capabilities_router,
    delegation_events_router,
    conversations_router,
    document_viewer_router,
    evals_router,
    evaluation_configurations_router,
    execution_router,
    files_router,
    integrations_router,
    knowledge_bases_catalog_router,
    kb_creation_operations_router,
    knowledge_bases_router,
    llm_router,
    manifests_router,
    mcp_oauth_callback_router,
    mcp_servers_router,
    memory_router,
    mention_types_router,
    meta_router,
    model_catalog_router,
    prompt_blocks_router,
    prompts_router,
    questions_router,
    runtime_auth_router,
    settings_router,
    skills_router,
    slack_admin_router,
    slack_events_router,
    teams_router,
    slack_user_links_router,
    tenant_provisioning_router,
    tenant_settings_router,
    conversation_topics_router,
    toolkits_router,
    tools_router,
    universal_attachments_router,
    usage_router,
    wiki_router,
)

_INTERNAL_ROUTERS = (
    goal_continuations_internal_router,
    internal_execution_router,
    llm_internal_router,
    scheduled_jobs_internal_router,
)


def _mount_routers() -> None:
    """Attach every router to the FastAPI app under its canonical prefix."""
    for router in _V1_ROUTERS:
        app.include_router(router, prefix="/api/v1")
    for router in _INTERNAL_ROUTERS:
        app.include_router(router)


_mount_routers()


@app.get("/", response_model=RootResponse, tags=["system"], summary="Health Check")
async def root():
    return {
        "status": "ok",
        "message": "AgentFlow API is running",
        "version": "1.0.0",
        "docs_url": "/docs" if public_api_docs_enabled() else None,
        "redoc_url": "/redoc" if public_api_docs_enabled() else None,
    }


@app.get("/health", response_model=HealthResponse, tags=["system"], summary="Health Check Endpoint")
async def health_check():
    """Liveness probe. The process answering at all is the signal the LB
    needs, so this stays a constant 200 with no per-call work — readiness
    (DB reachability, app init) belongs on ``/ready``.
    """
    return JSONResponse(content={"status": "healthy"}, status_code=200)


def _unready(content: dict[str, object]) -> JSONResponse:
    """503 with the reason surfaced in logs, not just the response body.

    The body only reaches the health checker that killed the task, so an
    operator diagnosing a failed rollout could never see why replicas were
    unready. One log line per probe while unready is bounded and cheap.
    """
    logger.info(
        f"Readiness probe not ready: {content.get('reason')}",
        event="readiness.unready",
        data=content,
    )
    return JSONResponse(content=content, status_code=503)


@app.get("/ready", response_model=ReadinessResponse, tags=["system"], summary="Readiness Probe for ALB Target Health")
async def readiness_check():
    """200 only when the replica can actually serve chat traffic.

    A replica is ready when all configured runtime dependencies are usable:

    1. The application has finished its lazy bootstrap
       (``app.state.application.is_initialized()``). This gate keeps the
       ALB from routing the first chat request to a replica whose
       lifespan has only just started, so users don't pay the full
       agent-graph bootstrap on the request hot path.
    2. A database is configured, and the tenant database is reachable and
       fully migrated.
    3. When a global model-catalog database is configured, the accounting
       authority is reachable and the catalog service has a validated active
       snapshot. A local LKG cannot make paid execution ready by itself.

    ``/health`` stays the cheap liveness probe and is intentionally
    unchanged.
    """
    application = getattr(app.state, "application", None)
    # ``is_initialized`` is called unguarded: ``app.state.application`` is
    # always an ``Application`` (set in the lifespan). A missing method means
    # the wrong object was assigned — that must surface as a 500, not be
    # masked into a "not ready" response.
    if application is None or not application.is_initialized():
        return _unready({"ready": False, "reason": "application not initialized"})

    from framework.bootstrap.startup import database_configured

    # Health/docs-only mode (``AGENTFLOW_ALLOW_NO_DATABASE``) starts without a
    # database: the replica is alive but cannot serve chat traffic.
    if not database_configured():
        return _unready({"ready": False, "reason": "database not configured"})

    from framework.database.connection import (
        DATABASE_CONNECTIVITY_ERRORS,
        check_migrations_current,
        health_check_database,
    )

    # Only true connectivity loss is reported as "database unavailable" (retry).
    # A misconfiguration/capacity ``RuntimeError`` must propagate to the global
    # handler as a 500 rather than be masked as a transient DB-down probe.
    try:
        db_ok = await health_check_database()
    except DATABASE_CONNECTIVITY_ERRORS:
        db_ok = False

    if not db_ok:
        return _unready({"ready": False, "reason": "database unavailable"})

    migrations_ok = await check_migrations_current()
    if not migrations_ok:
        return _unready({"ready": False, "reason": "pending migrations"})

    from framework.llm.model_registry import is_model_catalog_ready

    if not is_model_catalog_ready():
        return _unready({"ready": False, "reason": "model catalog unavailable"})

    from framework.tools.sandbox.probe import customer_sandbox_required

    sandbox_readiness = getattr(app.state, "customer_toolkit_sandbox", None)
    if customer_sandbox_required() and (
        not isinstance(sandbox_readiness, dict) or sandbox_readiness.get("ready") is not True
    ):
        return _unready(
            {
                "ready": False,
                "reason": "customer toolkit sandbox unavailable",
                "sandbox": sandbox_readiness
                or {"ready": False, "mode": "javascript", "error": "sandbox probe not run"},
            }
        )

    tenant_readiness = application.startup_tenant_readiness()
    unready_tenants = {tenant: state for tenant, state in tenant_readiness.items() if state["ready"] is not True}
    if unready_tenants:
        return _unready(
            {
                "ready": False,
                "reason": "startup tenant unavailable",
                "tenants": tenant_readiness,
            }
        )

    content: dict[str, object] = {"ready": True}
    if tenant_readiness:
        content["tenants"] = tenant_readiness
    return JSONResponse(content=content, status_code=200)
