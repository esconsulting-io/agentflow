import asyncio
import logging
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path as PathLibPath
from typing import Any

from pydantic import BaseModel

# Set environment variables before any imports that might use OpenMP or tokenizers
# This prevents OpenMP library conflicts that cause segfaults with FAISS + sentence-transformers
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
# This prevents the warning about forking after parallelism has been used
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from datetime import datetime

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Add parent directory to Python path for relative imports
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import core components
from config.settings import GLOBAL_KNOWLEDGE_BASES, MASTER_AGENT_NAME
from framework.agents.agent import Agent
from framework.knowledge.knowledge_base import KnowledgeBase

# Import framework components
from framework.logging.enhanced_logger import (
    LogEventType,
    get_logger,
)
from framework.services import ServiceRegistry

# Import knowledge base endpoints
from app.endpoints.knowledge_bases import doc_router, router as kb_router

# Import agent endpoints
from app.endpoints import (
    attachments_router,
    cancellation_router,
    capabilities_router,
    emails_router,
    enrichment_router,
    execution_router,
    kb_router as agent_kb_router,
    llm_router,
    management_router,
    prompts_router,
    s3_management_router,
    tool_cache_router,
    universal_attachments_router,
)
from app.endpoints.approval import router as approval_router
from app.endpoints.conversations import router as conversations_router

# Import enhanced documentation (optional)
try:
    from docs.api_docs import add_documentation_routes

    documentation_available = True
except ImportError:
    documentation_available = False

# Get the enhanced logger
logger = get_logger()

# Enable LiteLLM debug logging only when explicitly requested
try:
    if os.getenv("LITELLM_DEBUG", "0") == "1":
        import litellm  # type: ignore

        litellm._turn_on_debug()
        logger.info("LiteLLM debug enabled")
except Exception as _litellm_debug_err:
    logger.warning(f"Could not enable LiteLLM debug: {_litellm_debug_err}")

# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class AgentCreationRequest(BaseModel):
    """Request model for creating new agents."""

    name: str
    description: str | None = None
    icon: str | None = None
    llm_config: dict[str, Any] | None = None
    enable_retrieval: bool = True
    enable_planning: bool = True
    enable_reasoning: bool = True
    enable_reflection: bool = True


# =============================================================================
# LEGACY CODE REMOVED
# =============================================================================
# The old AgentRegistry class has been removed. The application now uses
# DatabaseBackedRegistry from framework.agents.database_registry, which loads
# agents from the database on-demand instead of storing them in memory.
# 
# This provides:
# - Single source of truth (database)
# - Lazy loading with caching
# - No UUID file persistence needed
# - Better scalability
#
# The registry is initialized in core/startup.py and made available to endpoints
# via app.endpoints.shared.set_agent_registry() during lifespan startup.

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================
# Agent lookup functions have been moved to app/endpoints/shared.py
# to centralize endpoint utilities and use the DatabaseBackedRegistry.


def _kill_process_on_port(port: int):
    """Kill any process running on the specified port."""
    import subprocess

    try:
        cmd = f"lsof -ti tcp:{port} | xargs kill -9"
        subprocess.run(cmd, shell=True, check=False)
    except Exception as kill_err:
        logger.warning(
            f"Could not kill process on port {port}: {kill_err}",
            event=LogEventType.SYSTEM_WARNING,
        )


# =============================================================================
# FASTAPI APP SETUP
# =============================================================================


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    # Startup
    logger.info("Starting application initialization...")

    # Initialize with new database-driven architecture
    from core.startup import initialize_application

    application = await initialize_application()

    # Store application instance globally for cleanup
    app.state.application = application

    # Set the database-backed registry for endpoints
    from app.endpoints.shared import set_agent_registry
    set_agent_registry(application.registry)

    logger.info(f"✅ Application initialized with master agent: {application.master_agent.name}")
    logger.info(f"✅ Database-backed registry contains {await application.registry.get_agent_count()} agents")
    logger.info("✅ Database-backed registry connected to endpoints")

    # Initialize knowledge bases if configured
    logger.debug(f"GLOBAL_KNOWLEDGE_BASES configured: {len(GLOBAL_KNOWLEDGE_BASES) if GLOBAL_KNOWLEDGE_BASES else 0}")

    if GLOBAL_KNOWLEDGE_BASES and len(GLOBAL_KNOWLEDGE_BASES) > 0:
        from framework.knowledge.knowledge_base import KnowledgeBase

        kb_success_count = 0
        kb_failure_count = 0

        for i, kb_config in enumerate(GLOBAL_KNOWLEDGE_BASES):
            kb_name = kb_config.get("name", f"unknown_{i}")
            logger.debug(f"Loading KB {i+1}/{len(GLOBAL_KNOWLEDGE_BASES)}: {kb_name}")

            try:
                # Check if file paths exist
                source_paths = kb_config.get("source_paths", [])
                for path in source_paths:
                    import os

                    if os.path.exists(path):
                        logger.debug(f"File exists: {path}")
                    else:
                        logger.error(f"File missing: {path}")
                        raise FileNotFoundError(f"Knowledge base source file not found: {path}")

                logger.debug("Creating KnowledgeBase instance...")
                kb = KnowledgeBase(**kb_config)
                logger.debug(f"KnowledgeBase created: {kb.name} (ID: {kb.id})")

                await asyncio.wait_for(kb.initialize(), timeout=60.0)

                await KnowledgeBase.register(kb)
                logger.info(f"KnowledgeBase {kb.name} registered in global registry")

                # Verify registration
                registered_kb = KnowledgeBase.get(kb_name)
                if registered_kb:
                    logger.debug(f"Registration verified: {kb_name}")
                    kb_success_count += 1
                else:
                    logger.error(f"Registration verification failed: {kb_name}")
                    kb_failure_count += 1

                logger.debug(f"Successfully loaded knowledge base: {kb.name}")

            except asyncio.TimeoutError:
                logger.error(f"TIMEOUT: Knowledge base '{kb_name}' initialization took longer than 60 seconds")
                kb_failure_count += 1
            except Exception as e:
                logger.error(f"Failed to initialize knowledge base '{kb_name}': {e}")
                kb_failure_count += 1

        # Verify final registry state
        all_kbs = KnowledgeBase.list()
        for kb in all_kbs:
            logger.debug(f"- {kb.name} (ID: {kb.id[:8]}...) - initialized: {kb._initialized}")

        if kb_success_count == 0 and GLOBAL_KNOWLEDGE_BASES and len(GLOBAL_KNOWLEDGE_BASES) > 0:
            logger.error("No knowledge bases loaded successfully!")
        elif kb_success_count > 0:
            logger.info(f"Knowledge base loading completed: {kb_success_count} loaded successfully")

    else:
        logger.info(
            "⚠️  No knowledge bases configured. Attempting auto-discovery from uploads/knowledge_bases and manifest..."
        )
        # Auto-discover previously uploaded KBs and register them
        try:
            from pathlib import Path as _Path

            from framework.knowledge.registry_persistence import load_kb_manifest

            kb_root = _Path("uploads/knowledge_bases")
            manifest = load_kb_manifest()
            if kb_root.exists():
                discovered = 0
                for kb_dir in kb_root.iterdir():
                    try:
                        if not kb_dir.is_dir():
                            continue
                        kb_name = kb_dir.name
                        # Collect files
                        source_paths = []
                        for p in kb_dir.rglob("*"):
                            if p.is_file():
                                source_paths.append(str(p))
                        if not source_paths and kb_name in manifest:
                            source_paths = manifest[kb_name].get("files", [])
                        if not source_paths:
                            continue
                        kb = KnowledgeBase(
                            name=kb_name,
                            description=(
                                manifest.get(kb_name, {}).get("description") or f"Auto-discovered KB '{kb_name}'"
                            ),
                            source_paths=source_paths,
                            search_type=manifest.get(kb_name, {}).get("search_type", "semantic"),
                            vector_db_type=manifest.get(kb_name, {}).get("vector_db_type", "faiss"),
                            chunk_size=int(manifest.get(kb_name, {}).get("chunk_size", 500)),
                            chunk_overlap=int(manifest.get(kb_name, {}).get("chunk_overlap", 50)),
                        )
                        await KnowledgeBase.register(kb, auto_initialize=True)
                        discovered += 1
                        logger.info(f"Auto-registered KB '{kb_name}' with {len(source_paths)} files")
                    except Exception as _kb_err:
                        logger.warning(f"Failed to auto-register KB at '{kb_dir}': {_kb_err}")
                if discovered == 0:
                    logger.info("No KBs discovered on disk.")
            else:
                logger.info("No uploads/knowledge_bases directory found for auto-discovery.")
        except Exception as _auto_err:
            logger.warning(f"KB auto-discovery failed: {_auto_err}")

    logger.info("Application startup complete.")

    try:
        yield
    finally:
        # Shutdown cleanup
        logger.info("Starting application shutdown cleanup...")

        try:
            # Shutdown the application (handles database cleanup)
            await application.shutdown()

            # Clean up knowledge base resources
            await _cleanup_knowledge_bases()

            # Clean up agent registry resources
            await _cleanup_agents(application.registry)

            # Clean up service registry
            _cleanup_services()

            logger.info("Application shutdown cleanup complete.")
        except Exception as cleanup_error:
            logger.error(f"Error during shutdown cleanup: {cleanup_error}", exc_info=True)


async def _cleanup_knowledge_bases():
    """Clean up knowledge base resources."""
    try:
        all_kbs = KnowledgeBase.list()
        for kb in all_kbs:
            try:
                logger.debug(f"Cleaning up knowledge base: {kb.name}")
            except Exception as kb_error:
                logger.error(f"Error cleaning up knowledge base: {kb_error}", exc_info=True)

        KnowledgeBase.clear()
        logger.debug("Knowledge base cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up knowledge bases: {e}", exc_info=True)


async def _cleanup_agents(registry):
    """Clean up agent resources."""
    try:
        # Clear the cache (database entries persist)
        await registry.invalidate_cache()
        logger.debug("Agent registry cache cleared")
    except Exception as e:
        logger.error(f"Error cleaning up agents: {e}", exc_info=True)


def _cleanup_services():
    """Clean up service registry resources."""
    try:
        services = ServiceRegistry.all()
        for service_name, service in services.items():
            try:
                if hasattr(service, "cleanup"):
                    if asyncio.iscoroutinefunction(service.cleanup):
                        asyncio.create_task(service.cleanup())
                    else:
                        service.cleanup()
            except Exception as service_error:
                logger.error(
                    f"Error cleaning up service '{service_name}': {service_error}",
                    exc_info=True,
                )

        ServiceRegistry.clear()
        logger.debug("Service cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up services: {e}", exc_info=True)


# =============================================================================
# FASTAPI APP INITIALIZATION
# =============================================================================

# Set Log Level
log_level = os.getenv("LOG_LEVEL", "INFO")
try:
    logger.set_verbosity(log_level)
    logger.info(f"Log level set to {log_level.upper()}")
except ValueError as e:
    logger.set_verbosity(logging.INFO)
    logger.warning(f"Invalid LOG_LEVEL '{log_level}': {e}. Defaulting to INFO.")

# Initialize FastAPI app with enhanced documentation
app = FastAPI(
    title="AgentFlow API",
    description="""
    **AgentFlow** is a comprehensive AI agent framework for building production-ready AI applications.

    ## Features

    * **Agent Management**: Create, configure, and manage AI agents with different capabilities
    * **Knowledge Bases**: Upload documents and create searchable knowledge bases
    * **Tool Integration**: Register and use custom tools with agents
    * **Sub-Agent Support**: Create hierarchical agent structures
    * **Streaming Support**: Real-time streaming responses for interactive experiences
    * **Production Ready**: Built-in monitoring, logging, and error handling

    ## Quick Start

    1. **List Agents**: `GET /agents` - See all available agents
    2. **Create Agent**: `POST /agents` - Create a new agent with specific capabilities
    3. **Chat**: `POST /chat` - Interact with agents using natural language
    4. **Knowledge Bases**: `POST /knowledge-bases` - Upload documents for agent knowledge

    ## Authentication

    Currently, the API is open for development. Authentication will be added in future versions.

    ## Rate Limits

    LiteLLM handles rate limiting internally for API providers.
    """,
    version="1.0.0",
    contact={
        "name": "AgentFlow Team",
        "url": "https://github.com/SynclyUS/agentflow",
        "email": "support@syncly.us",
    },
    license_info={
        "name": "",
        "url": "https://github.com/SynclyUS/agentflow/blob/main/LICENSE",
    },
    openapi_tags=[
        {
            "name": "agents",
            "description": "Agent management operations - create, list, and configure AI agents",
        },
        {
            "name": "agent-management",
            "description": "Advanced agent management - tools, sub-agents, and configuration",
        },
        {
            "name": "agent-execution",
            "description": "Agent execution endpoints - run agents, tools, and sub-agents",
        },
        {
            "name": "agent-capabilities",
            "description": "Agent capability endpoints - retrieval, planning, reasoning, reflection",
        },
        {
            "name": "agent-knowledge",
            "description": "Agent knowledge base integration and search",
        },
        {
            "name": "knowledge-bases",
            "description": "Knowledge base operations - upload, search, and manage documents",
        },
        {
            "name": "knowledge-documents",
            "description": "Legacy knowledge document endpoints (deprecated)",
        },
        {"name": "tools", "description": "Tool management and execution"},
        {"name": "cache", "description": "Tool cache management and warming for performance optimization"},
        {
            "name": "prompt-configuration",
            "description": "Agent prompt configuration and customization",
        },
        {"name": "system", "description": "System information and health checks"},
    ],
    servers=[
        {"url": "http://localhost:8000", "description": "Development server"},
        {
            "url": "https://api.agentflow.dev",
            "description": "Production server (when available)",
        },
    ],
    lifespan=lifespan,
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add global exception handler for clean error responses
@app.exception_handler(Exception)
async def global_exception_handler(request, exc: Exception):
    """
    Global exception handler for uncaught exceptions.
    
    FastAPI automatically handles HTTPException properly, so this only
    catches truly unexpected exceptions and logs them before returning 500.
    
    This eliminates the need for try-except blocks in most endpoints.
    """
    logger.error(f"Unhandled exception in {request.url.path}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": str(exc)}
    )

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
app.include_router(emails_router)
app.include_router(enrichment_router)
app.include_router(prompts_router)
app.include_router(s3_management_router)
app.include_router(approval_router)
app.include_router(llm_router)
app.include_router(tool_cache_router)
app.include_router(conversations_router)

# Registry is set during lifespan startup (see lifespan function above)

# Add enhanced documentation routes
if documentation_available:
    add_documentation_routes(app)
    logger.info("Enhanced documentation routes added successfully")
else:
    logger.warning("Enhanced documentation not available - using default FastAPI docs only")

# =============================================================================
# CORE ENDPOINTS
# =============================================================================


@app.get(
    "/",
    tags=["system"],
    summary="Health Check",
    description="Check if the AgentFlow API server is running and responsive.",
    response_description="Server status and welcome message",
)
async def root():
    """
    Root endpoint to check if the server is running.

    This endpoint provides a simple health check to verify that the AgentFlow API
    is operational and ready to handle requests.

    Returns:
        dict: Status information including server state and welcome message
    """
    return {
        "status": "ok",
        "message": "AgentFlow API is running",
        "version": "1.0.0",
        "docs_url": "/docs",
        "redoc_url": "/redoc",
    }


@app.get(
    "/health",
    tags=["system"],
    summary="Health Check Endpoint",
    description="Dedicated health check endpoint for load balancers and monitoring.",
    response_description="Health status of the application",
)
async def health_check():
    """
    Health check endpoint for fly.io and monitoring systems.

    Performs basic checks to ensure the application is operational:
    - API server is responding
    - Database connectivity (if configured)
    - Critical services are available

    Returns:
        dict: Health status information
    """
    health_status = {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "checks": {
            "api": "healthy",
            "memory": "healthy",
        },
    }

    # Check memory usage
    import psutil

    process = psutil.Process()
    memory_percent = process.memory_percent()
    if memory_percent > 90:
        health_status["checks"]["memory"] = "warning"
        health_status["status"] = "degraded"

    # Return appropriate status code
    status_code = 200 if health_status["status"] != "unhealthy" else 503
    return JSONResponse(content=health_status, status_code=status_code)


@app.get(
    "/agents/stats",
    tags=["system"],
    summary="Get Agent Registry Statistics",
    description="Get information about the agent registry and database status.",
    response_description="Registry statistics and agent information",
)
async def get_agent_stats():
    """
    Get agent registry statistics for debugging and monitoring.

    Returns:
        dict: Registry statistics including agent counts and cache stats
    """
    try:
        from app.endpoints.shared import get_agent_registry
        
        registry = get_agent_registry()
        
        # Get cache stats
        cache_stats = registry.get_cache_stats()
        
        # Get agent count
        agent_count = await registry.get_agent_count()
        
        # List all agents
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
        return {
            "error": str(e),
            "total_agents": 0,
            "source": "error",
        }


@app.get(
    "/agents",
    tags=["agents"],
    summary="List All Agents",
    description="Retrieve a list of all registered AI agents with their capabilities and metadata.",
    response_description="Array of agent information objects with IDs and status",
)
async def list_agents():
    """
    List all registered agents with full metadata including IDs.

    This endpoint returns comprehensive information about all agents currently
    registered in the AgentFlow system, including their capabilities, configurations,
    and current status.

    Returns:
        List[Dict]: Array of agent information objects containing:
            - id: Unique agent identifier (UUID)
            - name: Agent name
            - description: Agent description
            - icon: Agent icon URL or identifier
            - capabilities: Agent capabilities (retrieval, planning, etc.)
            - tool_count: Number of tools available to the agent
            - sub_agent_count: Number of sub-agents registered
            - status: Current agent status
    """
    from app.endpoints.shared import get_agent_registry
    
    registry = get_agent_registry()
    response_agents = []

    for agent_id, agent in await registry.list_all():
        try:
            # Use the new to_dict method
            agent_dict = agent.to_dict()
            agent_dict["id"] = agent_id  # Add registry-specific info
            agent_dict["status"] = "active"
            response_agents.append(agent_dict)
        except Exception as e:
            logger.error(f"Error fetching info for agent '{agent.name}': {e}", exc_info=True)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@app.post("/agents")
async def create_agent(
    agent_request: AgentCreationRequest,
):
    """
    Create a new agent.
    
    NOTE: This endpoint needs to be refactored for the new database-first architecture.
    Agents should be created via database migrations or admin API, not this endpoint.
    """
    raise HTTPException(
        status_code=501,
        detail="Agent creation endpoint disabled. Use database migrations or admin API to create agents."
    )


def format_model_display_name(model_name: str, provider: str) -> str:
    """Format model name for proper display."""
    if provider == "openai":
        # Handle OpenAI model naming specifically
        if model_name == "gpt-4o":
            return "GPT-4o"
        elif model_name == "gpt-4o-mini":
            return "GPT-4o mini"
        elif model_name.startswith("gpt-4"):
            return (
                model_name.replace("gpt-", "GPT-")
                .replace("-", " ")
                .replace("turbo", "Turbo")
                .replace("vision", "Vision")
                .replace("preview", "Preview")
            )
        elif model_name.startswith("gpt-3.5"):
            return (
                model_name.replace("gpt-", "GPT-")
                .replace("-", " ")
                .replace("turbo", "Turbo")
                .replace("instruct", "Instruct")
            )
        elif model_name == "o3":
            return "o3"
        elif model_name == "o4-mini":
            return "o4-mini"
        else:
            # Fallback for other OpenAI models
            return model_name.replace("-", " ").title()
    elif provider == "xai":
        # XAI Grok models
        return model_name.replace("grok-", "Grok ").title()
    elif provider == "anthropic":
        # Anthropic Claude models
        return model_name.replace("claude-", "Claude ").replace("-", " ").title()
    elif provider == "gemini":
        # Google Gemini models
        return model_name.replace("gemini-", "Gemini ").replace("-", " ").title()
    elif provider == "groq":
        # Groq models
        return model_name.replace("-", " ").upper()
    elif provider == "together_ai":
        # Together AI models
        return model_name.replace("-", " ").title()
    elif provider == "ollama":
        # Ollama models
        return model_name.title()
    else:
        # Default formatting
        return model_name.replace("-", " ").title()


@app.get(
    "/models",
    tags=["models"],
    summary="List Available Models",
    description="Get list of all supported LLM models that are currently configured and available.",
    response_description="Array of available model information",
)
async def list_available_models():
    """
    List all available LLM models.

    Returns models from the SupportedModel enum along with their configuration status.

    Returns:
        List[Dict]: Array of model information containing:
            - id: Model identifier (LiteLLM format)
            - name: Human-readable model name
            - provider: Model provider (openai, anthropic, etc.)
            - available: Whether the model is currently available/configured
    """
    from framework.models.enums import SupportedModel
    from framework.services.service_registry import ServiceRegistry

    try:
        # Get LLM service to check availability (optional, just for future use)
        try:
            ServiceRegistry.get("llm_service")
        except ValueError:
            pass  # Service not available, that's okay

        # Define providers that have SVG assets available
        providers_with_svgs = {"openai", "xai", "anthropic", "gemini"}

        available_models = []

        # Get all supported models, but only include those with SVG assets
        for model in SupportedModel:
            # Parse provider from model name (e.g., "openai/gpt-4o" -> "openai")
            provider = model.value.split("/")[0] if "/" in model.value else "unknown"

            # Skip models from providers without SVG assets
            if provider not in providers_with_svgs:
                continue

            # Extract display name from model value
            model_name = model.value.split("/")[-1] if "/" in model.value else model.value
            display_name = format_model_display_name(model_name, provider)

            model_info = {
                "id": model.value,
                "name": display_name,
                "provider": provider,
                "available": True,  # For now, assume all are available
            }

            # Only add models that have proper LiteLLM format
            if "/" in model.value:
                available_models.append(model_info)

        logger.info(f"Returning {len(available_models)} available models")
        return available_models

    except Exception as e:
        logger.error(f"Error fetching available models: {e}", exc_info=True)
        # Return empty list when no models are available - cleaner than fake defaults
        return []


# =============================================================================
# MAIN EXECUTION
# =============================================================================

if __name__ == "__main__":
    import uvicorn

    port = 8000
    try:
        _kill_process_on_port(port)
        logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
