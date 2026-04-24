from datetime import datetime, timezone
import logging
import math
import os
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import psutil

from app.endpoints import (
    activity_router,
    agent_conversations_router,
    artifact_types_router,
    attachments_router,
    batches_router,
    budget_router,
    cancellation_router,
    capabilities_router,
    completions_router,
    context_blocks_router,
    email_ai_drafting_router,
    emails_router,
    execution_router,
    files_router,
    internal_execution_router,
    journey_webhook_router,
    knowledge_bases_catalog_router,
    llm_internal_router,
    llm_router,
    management_router,
    manifests_router,
    memory_router,
    meta_router,
    prompts_router,
    s3_management_router,
    settings_router,
    skills_router,
    subagents_router,
    tasks_router,
    universal_attachments_router,
    usage_router,
    vapi_webhook_router,
)
from app.endpoints.approval import router as approval_router
from app.endpoints.artifacts import router as artifacts_router
from app.endpoints.conversations import router as conversations_router
from app.endpoints.knowledge_bases import doc_router, router as knowledge_bases_router
from app.endpoints.meetings import router as meetings_router
from app.endpoints.questions import router as questions_router
from app.lifespan import lifespan
from framework.llm.litellm_service import TenantBudgetExceeded
from framework.logging.enhanced_logger import get_logger
from framework.middleware.compression_middleware import SelectiveGZipMiddleware
from framework.middleware.tracing_middleware import TracingMiddleware

logger = get_logger()


# Filter noisy Uvicorn access logs (health checks, docs)
class _UvicornAccessFilter(logging.Filter):
    _NOISY_PATHS = ("/health", "/ready", "/docs", "/redoc", "/openapi.json")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(path in msg for path in self._NOISY_PATHS)


logging.getLogger("uvicorn.access").addFilter(_UvicornAccessFilter())


# Set Log Level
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
    servers=[
        {"url": "http://localhost:8000", "description": "Development server"},
    ],
    lifespan=lifespan,
)


_cors_raw = os.getenv("CORS_ALLOWED_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]

# Pattern-based matching for known deployment domains.
# Mirrors api/src/utils/requestGuards.ts TENANT_ORIGIN_RULES exactly.
_CORS_ORIGIN_REGEX = (
    r"^https://[a-z0-9-]+(\.next)?\.syncly\.us$"
    r"|^https?://[a-z0-9-]+(\.next)?\.(syncly-dev\.net|syncly-dev\.us)$"
    r"|^https://[a-z0-9-]+\.syncly-staging\.us$"
    r"|^http://(localhost|127\.0\.0\.1):\d+$"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=_CORS_ORIGIN_REGEX,
    allow_credentials="*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Gzip-compress JSON and text responses over 1KB for clients that advertise
# ``Accept-Encoding: gzip``. SSE (``text/event-stream``) is explicitly
# skipped so per-event flushes stay uncompressed — compressing SSE adds
# buffering latency and burns CPU on tiny events for near-zero savings.
app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

app.add_middleware(TracingMiddleware)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# Compiled copy of the CORS origin regex used by CORSMiddleware above. Kept
# in sync with ``_CORS_ORIGIN_REGEX`` so exception handlers can mirror the
# caller's ``Origin`` header directly on error responses — defending against
# cases where an exception path somehow bypasses the middleware layer
# (the SPA will silently drop the response body without ``Access-Control-Allow-Origin``).
_CORS_ORIGIN_REGEX_COMPILED = re.compile(_CORS_ORIGIN_REGEX)

# Mirror the CORSMiddleware ``allow_credentials`` decision so the defensive
# header set below stays consistent with what the middleware would emit.
# When a wildcard origin is configured the spec forbids
# ``Access-Control-Allow-Credentials: true`` paired with
# ``Access-Control-Allow-Origin: *`` — and the middleware itself disables
# credentials in that case.
_CORS_ALLOW_WILDCARD = "*" in _cors_origins
_CORS_ALLOW_CREDENTIALS = not _CORS_ALLOW_WILDCARD


def _attach_cors_headers(request: Request, response: JSONResponse) -> JSONResponse:
    """Mirror the caller's ``Origin`` header on an error response when allowed.

    The CORSMiddleware normally does this on the way out, but explicit
    exception handlers can occasionally emit a response that doesn't
    cleanly round-trip through the middleware chain (observed with
    server crashes prior to PR #378 on ``/artifacts/types``). Setting
    the header here is defensive: benign when the middleware would have
    set it anyway (idempotent — same value), critical when it wouldn't.
    """
    origin = request.headers.get("origin")
    if not origin:
        return response
    # Wildcard config short-circuits the allowlist check. Without this,
    # ``origin in _cors_origins`` would compare the request origin
    # against the literal "*" string and never match — silently
    # disabling the entire defensive layer in the very deployment mode
    # it's most likely to be needed.
    if _CORS_ALLOW_WILDCARD:
        # Spec forbids pairing the wildcard with credentials, and the
        # middleware disables credentials accordingly — emit the literal
        # "*" rather than the request origin to match.
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response
    allowed = origin in _cors_origins or bool(_CORS_ORIGIN_REGEX_COMPILED.fullmatch(origin))
    if not allowed:
        return response
    response.headers["Access-Control-Allow-Origin"] = origin
    # Browsers cache the ``Access-Control-Allow-Origin`` response keyed by
    # ``Vary: Origin`` — without this, a same-proxy request from a
    # different tenant origin would get a wrongly-cached header.
    existing_vary = response.headers.get("vary")
    response.headers["Vary"] = f"{existing_vary}, Origin" if existing_vary else "Origin"
    # Browser blocks the body of a credentialed cross-origin response unless
    # this header is present. The CORSMiddleware sets it when configured with
    # allow_credentials=True; mirror the same decision here so the defensive
    # path doesn't silently drop credentialed responses (e.g. fetch with
    # ``credentials: 'include'``) when the middleware is bypassed.
    if _CORS_ALLOW_CREDENTIALS:
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


@app.exception_handler(TenantBudgetExceeded)
async def tenant_budget_exceeded_handler(request: Request, exc: TenantBudgetExceeded):
    """Map per-tenant LLM budget exhaustion to an HTTP 429 with a structured body.

    The SPA relies on the shape documented in ``framework.llm.litellm_service.TenantBudgetExceeded``
    — fields must stay stable so the client-side error toast can render
    the remaining spend and reset date. ``Retry-After`` is the standard
    hint browsers and proxies use to back off; we set it to the seconds
    until the monthly window rolls over.
    """
    now = datetime.now(timezone.utc)
    retry_after_seconds = max(int(math.ceil((exc.period_resets_at - now).total_seconds())), 1)
    reset_iso = exc.period_resets_at.isoformat().replace("+00:00", "Z")
    logger.warning(
        f"Tenant budget exceeded: tenant={exc.tenant_id} spend=${exc.current_spend:.2f} limit=${exc.limit:.2f}",
        event="tenant_budget.exceeded",
        data={
            "tenant_id": exc.tenant_id,
            "current_spend_usd": exc.current_spend,
            "limit_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
            "path": request.url.path,
        },
    )
    response = JSONResponse(
        status_code=429,
        content={
            "error": "tenant_budget_exceeded",
            "message": (
                f"Monthly LLM budget reached. Contact your admin or wait until "
                f"{exc.period_resets_at.date().isoformat()} for the next reset."
            ),
            "current_spend_usd": exc.current_spend,
            "limit_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
        },
        headers={"Retry-After": str(retry_after_seconds)},
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    environment = os.getenv("ENVIRONMENT", "dev")
    detail = str(exc) if environment in {"dev", "development", "test", "local"} else "Internal server error"
    return JSONResponse(status_code=500, content={"detail": detail})


# ---------------------------------------------------------------------------
# Router mounts.
#
# Every customer-facing router is mounted exactly once, under ``/api/v1``.
# ``/api/v1`` is the one true customer-facing URL shape for REST and SDK
# traffic. Legacy paths (``/agent/*``, ``/artifacts/*``, ``/api/<name>/*``,
# etc.) that existed before the v1 standardisation are gone — AgentFlow
# isn't in production yet, so no back-compat window is needed.
#
# Exceptions:
#   * Machine-to-machine routers keep their fixed ``/internal/*`` prefix
#     (``/internal/evals``, ``/internal/llm``, ``/internal/journey``) —
#     not customer-facing.
#   * The Vapi webhook router keeps its fixed third-party paths
#     (``/api/vapi/*``, ``/api/calls/*``) — Vapi calls the URLs we
#     registered upstream, so versioning would desync the contract.
#   * System probes (``/``, ``/health``, ``/ready``) stay at the root —
#     ALB/k8s health checks hit fixed paths, unversioned by design.
# ---------------------------------------------------------------------------

# Every customer-facing router. Mounted under ``/api/v1``; any per-router
# prefix declared on ``APIRouter(prefix=...)`` is appended after that.
_V1_ROUTERS = (
    activity_router,
    agent_conversations_router,
    approval_router,
    artifact_types_router,
    artifacts_router,
    attachments_router,
    batches_router,
    budget_router,
    cancellation_router,
    capabilities_router,
    completions_router,
    context_blocks_router,
    conversations_router,
    doc_router,
    email_ai_drafting_router,
    emails_router,
    execution_router,
    files_router,
    knowledge_bases_catalog_router,
    knowledge_bases_router,
    llm_router,
    management_router,
    manifests_router,
    meetings_router,
    memory_router,
    meta_router,
    prompts_router,
    questions_router,
    s3_management_router,
    settings_router,
    skills_router,
    subagents_router,
    tasks_router,
    universal_attachments_router,
    usage_router,
)

# Machine-only and fixed-path routers that aren't under ``/api/v1``.
_INTERNAL_ROUTERS = (
    internal_execution_router,
    llm_internal_router,
    journey_webhook_router,
    vapi_webhook_router,
)


def _mount_routers() -> None:
    """Attach every router to the FastAPI app under its canonical prefix."""
    for router in _V1_ROUTERS:
        app.include_router(router, prefix="/api/v1")
    for router in _INTERNAL_ROUTERS:
        app.include_router(router)


_mount_routers()


@app.get("/", tags=["system"], summary="Health Check")
async def root():
    return {
        "status": "ok",
        "message": "AgentFlow API is running",
        "version": "1.0.0",
        "docs_url": "/docs",
        "redoc_url": "/redoc",
    }


@app.get("/health", tags=["system"], summary="Health Check Endpoint")
async def health_check():
    health_status = {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "checks": {
            "api": "healthy",
            "memory": "healthy",
        },
    }

    process = psutil.Process()
    memory_percent = process.memory_percent()
    if memory_percent > 90:
        health_status["checks"]["memory"] = "warning"
        health_status["status"] = "degraded"

    status_code = 200 if health_status["status"] != "unhealthy" else 503
    return JSONResponse(content=health_status, status_code=status_code)


@app.get("/ready", tags=["system"], summary="Readiness Probe for ALB Target Health")
async def readiness_check():
    """Returns 200 when the replica can serve traffic (DB connected).

    Use as the ALB target-group health check. /health stays as a liveness probe.
    """
    from framework.database.connection import health_check_database

    try:
        db_ok = await health_check_database()
    except (RuntimeError, OSError):
        db_ok = False

    if db_ok:
        return JSONResponse(content={"ready": True}, status_code=200)
    return JSONResponse(content={"ready": False, "reason": "database unavailable"}, status_code=503)
