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
    document_viewer_router,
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
    prompt_blocks_router,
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
from app.middleware.compression_middleware import SelectiveGZipMiddleware
from app.middleware.tracing_middleware import TracingMiddleware
from framework.llm.litellm_service import LLMRateLimitExceeded, TenantBudgetExceeded, UserBudgetExceeded
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import TenantModelPolicyError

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
    servers=[
        {"url": "http://localhost:8000", "description": "Development server"},
    ],
    lifespan=lifespan,
)


_cors_raw = os.getenv("CORS_ALLOWED_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]

# Mirrors api/src/utils/requestGuards.ts TENANT_ORIGIN_RULES — keep in sync.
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

# Gzip JSON/text >1KB. SSE (text/event-stream) is skipped — buffering
# events to compress adds latency for ~zero savings on tiny payloads.
app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

app.add_middleware(TracingMiddleware)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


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
        return response
    allowed = origin in _cors_origins or bool(_CORS_ORIGIN_REGEX_COMPILED.fullmatch(origin))
    if not allowed:
        return response
    response.headers["Access-Control-Allow-Origin"] = origin
    # Vary: Origin keeps proxies from caching the per-tenant header across origins.
    existing_vary = response.headers.get("vary")
    response.headers["Vary"] = f"{existing_vary}, Origin" if existing_vary else "Origin"
    if _CORS_ALLOW_CREDENTIALS:
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


@app.exception_handler(TenantBudgetExceeded)
async def tenant_budget_exceeded_handler(request: Request, exc: TenantBudgetExceeded):
    """Map per-tenant LLM budget exhaustion to HTTP 429 with the structured
    body the SPA's error toast renders. Field shape is part of the
    contract; ``Retry-After`` is set to seconds until window reset.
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


@app.exception_handler(UserBudgetExceeded)
async def user_budget_exceeded_handler(request: Request, exc: UserBudgetExceeded):
    """Map per-user LLM budget exhaustion to HTTP 429."""
    now = datetime.now(timezone.utc)
    retry_after_seconds = max(int(math.ceil((exc.period_resets_at - now).total_seconds())), 1)
    reset_iso = exc.period_resets_at.isoformat().replace("+00:00", "Z")
    logger.warning(
        f"User budget exceeded: tenant={exc.tenant_id} user={exc.user_id} "
        f"spend=${exc.current_spend:.2f} limit=${exc.limit:.2f}",
        event="user_budget.exceeded",
        data={
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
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
            "error": "user_budget_exceeded",
            "message": (
                f"Monthly LLM budget reached for this user. Contact your admin or wait until "
                f"{reset_iso} for the cap to reset."
            ),
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "current_spend_usd": exc.current_spend,
            "limit_usd": exc.limit,
            "period": exc.period,
            "period_resets_at": reset_iso,
        },
        headers={"Retry-After": str(retry_after_seconds)},
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(LLMRateLimitExceeded)
async def llm_rate_limit_exceeded_handler(request: Request, exc: LLMRateLimitExceeded):
    """Map configured shared tenant/user RPM exhaustion to HTTP 429."""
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
    response = JSONResponse(
        status_code=429,
        content={
            "error": "llm_rate_limit_exceeded",
            "message": f"LLM request rate limit reached. Retry in {exc.retry_after_seconds} seconds.",
            "scope": exc.scope,
            "tenant_id": exc.tenant_id,
            "user_id": exc.user_id,
            "limit_per_minute": exc.limit,
            "retry_after_seconds": exc.retry_after_seconds,
        },
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(TenantModelPolicyError)
async def tenant_model_policy_error_handler(request: Request, exc: TenantModelPolicyError):
    """Map BYO model policy violations to a structured 403."""
    logger.warning(
        f"Tenant model policy blocked LLM request at {request.url.path}: {exc}",
        event="tenant_model_policy.blocked",
        data={"path": request.url.path, "error": str(exc)},
    )
    response = JSONResponse(
        status_code=403,
        content={"error": "tenant_model_policy_violation", "message": str(exc)},
    )
    return _attach_cors_headers(request, response)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    environment = os.getenv("ENVIRONMENT", "dev")
    detail = str(exc) if environment in {"dev", "development", "test", "local"} else "Internal server error"
    return JSONResponse(status_code=500, content={"detail": detail})


# Customer-facing routers mount under /api/v1. The internal/webhook
# routers below keep fixed paths — internal/* is M2M; Vapi webhooks
# are pinned upstream; / /health /ready stay at root for ALB probes.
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
    document_viewer_router,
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
    prompt_blocks_router,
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
    """200 when the replica can serve traffic (DB reachable). ALB target
    health uses this; /health stays as the liveness probe.
    """
    from framework.database.connection import health_check_database

    try:
        db_ok = await health_check_database()
    except (RuntimeError, OSError):
        db_ok = False

    if db_ok:
        return JSONResponse(content={"ready": True}, status_code=200)
    return JSONResponse(content={"ready": False, "reason": "database unavailable"}, status_code=503)
