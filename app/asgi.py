import asyncio
from datetime import datetime
import logging
import os

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import psutil

from app.endpoints import (
    activity_router,
    artifact_types_router,
    attachments_router,
    batches_router,
    cancellation_router,
    capabilities_router,
    completions_router,
    context_blocks_router,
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
    prompts_router,
    s3_management_router,
    settings_router,
    skills_router,
    subagents_router,
    tasks_router,
    universal_attachments_router,
    vapi_webhook_router,
)
from app.endpoints.approval import router as approval_router
from app.endpoints.artifacts import router as artifacts_router
from app.endpoints.conversations import router as conversations_router
from app.endpoints.knowledge_bases import doc_router, router as knowledge_bases_router
from app.endpoints.meetings import router as meetings_router
from app.endpoints.questions import router as questions_router
from app.endpoints.shared import get_agent_registry
from app.lifespan import lifespan
from framework.llm.model_registry import get_model_spec, get_supported_model_ids, supports_vision
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import get_current_user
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


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    environment = os.getenv("ENVIRONMENT", "dev")
    detail = str(exc) if environment in {"dev", "development", "test", "local"} else "Internal server error"
    return JSONResponse(status_code=500, content={"detail": detail})


# ---------------------------------------------------------------------------
# Router mounts.
#
# Every customer-facing router is mounted twice:
#   1. Under its legacy prefix (unversioned, e.g. ``/api/meetings`` or
#      ``/artifacts``) — preserves backward compatibility for existing
#      callers, including the Syncly SPA.
#   2. Under ``/api/v1/...`` — the canonical prefix for external
#      integrations (REST and the Python SDK). Wave 2 will deprecate the
#      legacy paths with ``Deprecation`` + ``Sunset`` headers.
#
# Internal and webhook routers (``/internal/*``, the vapi webhook's fixed
# third-party paths, the top-level system probes) keep their fixed paths
# and are *not* aliased under ``/api/v1`` — they're not part of the
# customer-facing contract.
# ---------------------------------------------------------------------------

# Routers whose prefix was normalised from ``/api/<name>`` to ``/<name>``
# in this PR. Each gets mounted twice: once under ``/api`` (legacy) and
# once under ``/api/v1``.
_DUAL_MOUNT_API_ROUTERS = (
    activity_router,
    approval_router,
    batches_router,
    completions_router,
    conversations_router,
    emails_router,
    files_router,
    llm_router,
    meetings_router,
    questions_router,
    s3_management_router,
    universal_attachments_router,
)

# Routers with non-``/api`` prefixes that still want a ``/api/v1`` alias
# added. Original mount is unchanged; the v1 alias is additive. Disjoint
# from ``_DUAL_MOUNT_API_ROUTERS`` — anything that lives there should not
# be repeated here.
_V1_ALIAS_ROUTERS = (
    artifacts_router,
    attachments_router,
    cancellation_router,
    capabilities_router,
    context_blocks_router,
    doc_router,
    execution_router,
    knowledge_bases_router,
    knowledge_bases_catalog_router,
    management_router,
    manifests_router,
    memory_router,
    prompts_router,
    settings_router,
    skills_router,
    subagents_router,
    tasks_router,
    artifact_types_router,
)


def _mount_routers() -> None:
    """Attach every router to the FastAPI app with legacy + v1 mounts.

    Kept as a function purely to keep the module body readable; the
    ordering below mirrors the legacy include order one-for-one so a reader
    diffing against git history can still follow which mount corresponds
    to which historical path.
    """
    # Legacy mounts — unchanged from before PR #318.
    app.include_router(knowledge_bases_router)
    app.include_router(doc_router)
    app.include_router(management_router)
    app.include_router(manifests_router)
    app.include_router(execution_router)
    app.include_router(internal_execution_router)
    app.include_router(capabilities_router)
    app.include_router(knowledge_bases_catalog_router)
    app.include_router(cancellation_router)
    app.include_router(attachments_router)
    app.include_router(activity_router, prefix="/api")
    app.include_router(universal_attachments_router, prefix="/api")
    app.include_router(emails_router, prefix="/api")
    app.include_router(prompts_router)
    app.include_router(s3_management_router, prefix="/api")
    app.include_router(approval_router, prefix="/api")
    app.include_router(questions_router, prefix="/api")
    app.include_router(llm_router, prefix="/api")
    app.include_router(llm_internal_router)
    app.include_router(completions_router, prefix="/api")
    app.include_router(batches_router, prefix="/api")
    app.include_router(files_router, prefix="/api")
    app.include_router(journey_webhook_router)
    app.include_router(conversations_router, prefix="/api")
    app.include_router(artifacts_router)
    app.include_router(settings_router)
    app.include_router(memory_router)
    app.include_router(subagents_router)
    app.include_router(tasks_router)
    app.include_router(meetings_router, prefix="/api")
    app.include_router(vapi_webhook_router)
    app.include_router(skills_router)
    app.include_router(artifact_types_router)
    app.include_router(context_blocks_router)

    # ``/api/v1/*`` aliases — additive. The two tuples above are disjoint
    # by construction; the ``seen`` set is a cheap belt-and-braces against
    # a future editor adding a router to both without noticing.
    v1_seen: set[int] = set()
    for router in (*_DUAL_MOUNT_API_ROUTERS, *_V1_ALIAS_ROUTERS):
        if id(router) in v1_seen:
            continue
        v1_seen.add(id(router))
        app.include_router(router, prefix="/api/v1")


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


@app.get(
    "/agents/stats",
    tags=["system"],
    summary="Get Agent Registry Statistics",
    dependencies=[Depends(get_current_user)],
)
async def get_agent_stats():
    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents()
    return {
        "total_agents": await registry.get_agent_count(),
        "active_agents": len(agent_configs),
        "agent_names": [config.name for config in agent_configs],
        "cache_stats": registry.get_cache_stats(),
        "source": "database",
    }


@app.get(
    "/agents",
    tags=["agents"],
    summary="List All Agents",
    dependencies=[Depends(get_current_user)],
)
async def list_agents():
    registry = get_agent_registry()
    response_agents = []

    agent_configs = await registry.list_active_agents()
    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )
    # A single broken agent shouldn't 500 the whole listing — skip & log,
    # so the admin UI still renders the agents that did load.
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, Exception):
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: {agent}")
            continue
        if agent is None:
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: registry returned None")
            continue
        try:
            agent_dict = agent.to_dict()
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: to_dict failed: {exc}")
            continue
        agent_dict["id"] = cfg.agent_id
        agent_dict["status"] = "active"
        response_agents.append(agent_dict)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@app.get(
    "/models",
    tags=["models"],
    summary="List Available Models",
    dependencies=[Depends(get_current_user)],
)
async def list_available_models():
    available_models = []

    for model_str in get_supported_model_ids():
        spec = get_model_spec(model_str)
        if not spec or "/" not in model_str:
            continue

        model_info = {
            "id": model_str,
            "name": spec.name,
            "provider": extract_provider(model_str, default="unknown"),
            "description": spec.description or f"{spec.name} model",
            "capabilities": {
                "contextWindow": spec.context_window,
                "supportsVision": supports_vision(model_str),
                "supportsStreaming": True,
                "supportsTools": True,
                "supportsReasoning": spec.supported_reasoning_efforts is not None,
            },
            "supportedReasoningEfforts": spec.supported_reasoning_efforts,
            "available": True,
        }
        if spec.cost_per_1k_tokens is not None:
            model_info["costPer1kTokens"] = spec.cost_per_1k_tokens
        if spec.max_tokens is not None:
            model_info["maxTokens"] = spec.max_tokens

        available_models.append(model_info)

    logger.info(f"Returning {len(available_models)} available models")
    return available_models
