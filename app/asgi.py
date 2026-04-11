import asyncio
import contextlib
import logging
import os
from datetime import datetime

import psutil
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.endpoints import (
    activity_router,
    attachments_router,
    batches_router,
    cancellation_router,
    capabilities_router,
    completions_router,
    context_blocks_router,
    emails_router,
    execution_router,
    files_router,
    journey_webhook_router,
    llm_internal_router,
    llm_router,
    management_router,
    memory_router,
    prompts_router,
    s3_management_router,
    settings_router,
    skills_router,
    subagents_router,
    tasks_router,
    tool_cache_router,
    universal_attachments_router,
    vapi_webhook_router,
)
from app.endpoints import (
    kb_router as agent_kb_router,
)
from app.endpoints.approval import router as approval_router
from app.endpoints.artifacts import router as artifacts_router
from app.endpoints.conversations import router as conversations_router
from app.endpoints.knowledge_bases import doc_router
from app.endpoints.knowledge_bases import router as kb_router
from app.endpoints.meetings import router as meetings_router
from app.endpoints.questions import router as questions_router
from app.endpoints.shared import get_agent_registry
from app.lifespan import lifespan
from framework.llm.model_registry import get_model_spec, get_supported_model_ids, supports_vision
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.middleware.compression_middleware import SelectiveGZipMiddleware
from framework.middleware.tracing_middleware import TracingMiddleware
from framework.services import ServiceRegistry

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


# Mount static files for custom SVG icons
try:
    assets_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
    if os.path.exists(assets_path):
        app.mount("/assets", StaticFiles(directory=assets_path), name="assets")
        logger.info(f"Mounted assets directory at {assets_path}")
    else:
        logger.warning(f"Assets directory not found at {assets_path}")
except Exception as e:
    logger.error(f"Failed to mount assets directory: {e}", exc_info=True)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    environment = os.getenv("ENVIRONMENT", "dev")
    detail = str(exc) if environment in {"dev", "development", "test", "local"} else "Internal server error"
    return JSONResponse(status_code=500, content={"detail": detail})


# Include API routers
app.include_router(kb_router)
app.include_router(doc_router)
app.include_router(management_router)
app.include_router(execution_router)
app.include_router(capabilities_router)
app.include_router(agent_kb_router)
app.include_router(cancellation_router)
app.include_router(attachments_router)
app.include_router(universal_attachments_router)
app.include_router(activity_router)
app.include_router(emails_router)
app.include_router(prompts_router)
app.include_router(s3_management_router)
app.include_router(approval_router)
app.include_router(questions_router)
app.include_router(llm_router)
app.include_router(llm_internal_router)
app.include_router(completions_router)
app.include_router(batches_router)
app.include_router(files_router)
app.include_router(journey_webhook_router)
app.include_router(tool_cache_router)
app.include_router(conversations_router)
app.include_router(artifacts_router)
app.include_router(settings_router)
app.include_router(memory_router)
app.include_router(subagents_router)
app.include_router(tasks_router)
app.include_router(meetings_router)
app.include_router(vapi_webhook_router)
app.include_router(skills_router)
app.include_router(context_blocks_router)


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
    try:
        registry = get_agent_registry()
        cache_stats = registry.get_cache_stats()
        agent_count = await registry.get_agent_count()
        agent_configs = await registry.list_active_agents()
        agent_names = [config.name for config in agent_configs]

        return {
            "total_agents": agent_count,
            "active_agents": len(agent_names),
            "agent_names": agent_names,
            "cache_stats": cache_stats,
            "source": "database",
        }
    except Exception as e:
        logger.error(f"Error getting agent stats: {e}", exc_info=True)
        return {"error": str(e), "total_agents": 0, "source": "error"}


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
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, Exception) or agent is None:
            continue
        try:
            agent_dict = agent.to_dict()
            agent_dict["id"] = cfg.agent_id
            agent_dict["status"] = "active"
            response_agents.append(agent_dict)
        except Exception as e:
            logger.error(f"Error fetching info for agent '{agent.name}': {e}", exc_info=True)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@app.get("/models", tags=["models"], summary="List Available Models")
async def list_available_models(current_user: Auth0User = Depends(get_current_user)):
    try:
        with contextlib.suppress(ValueError):
            ServiceRegistry.get("llm_service")

        available_models = []

        for model_str in get_supported_model_ids():
            provider = extract_provider(model_str, default="unknown")

            spec = get_model_spec(model_str)
            if not spec:
                continue

            model_info = {
                "id": model_str,
                "name": spec.name,
                "provider": provider,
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

            if "/" in model_str:
                available_models.append(model_info)

        logger.info(f"Returning {len(available_models)} available models")
        return available_models
    except Exception as e:
        logger.error(f"Error fetching available models: {e}", exc_info=True)
        return []
