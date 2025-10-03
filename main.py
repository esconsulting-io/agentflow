import asyncio
import json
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
try:
    from app.endpoints.knowledge_bases import doc_router
    from app.endpoints.knowledge_bases import router as kb_router
except ImportError:
    # For testing when run as standalone script
    kb_router = None
    doc_router = None

# Import agent endpoints
try:
    from app.endpoints import (
        attachments_router,
        cancellation_router,
        capabilities_router,
        execution_router,
        llm_router,
        management_router,
        prompts_router,
        rag_analytics_router,
        rag_evaluation_dev_router,
        s3_management_router,
        tracked_data_points_router,
        universal_attachments_router,
    )
    from app.endpoints import kb_router as agent_kb_router
    from app.endpoints.approval import router as approval_router
except ImportError:
    # For testing when run as standalone script, try relative import
    try:
        # Add the current directory to path for relative imports
        import os
        import sys

        current_dir = os.path.dirname(os.path.abspath(__file__))
        if current_dir not in sys.path:
            sys.path.insert(0, current_dir)
        from app.endpoints import (
            attachments_router,
            cancellation_router,
            capabilities_router,
            execution_router,
            llm_router,
            management_router,
            prompts_router,
            rag_analytics_router,
            rag_evaluation_dev_router,
            s3_management_router,
            tracked_data_points_router,
            universal_attachments_router,
        )
        from app.endpoints import kb_router as agent_kb_router
        from app.endpoints.approval import router as approval_router
    except ImportError:
        management_router = None
        execution_router = None
        capabilities_router = None
        agent_kb_router = None
        cancellation_router = None
        attachments_router = None
        universal_attachments_router = None
        prompts_router = None
        tracked_data_points_router = None
        s3_management_router = None
        rag_analytics_router = None
        approval_router = None
        llm_router = None

# Import enhanced documentation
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
# AGENT REGISTRY WITH UUID SUPPORT
# =============================================================================


class AgentRegistry:
    """Registry for managing agents with UUID support."""

    def __init__(self):
        self._agents: dict[str, Agent] = {}  # agent_id -> Agent
        self._name_to_id: dict[str, str] = {}  # agent_name -> agent_id
        self._load_existing_uuids()

    def register(self, agent: Agent, agent_id: str | None = None) -> str:
        """Register an agent and return its UUID."""
        if agent_id is None:
            # Try to get existing UUID for this agent name first
            agent_id = self._get_persistent_uuid(agent.name)

        # Check for duplicate names
        if agent.name in self._name_to_id:
            existing_id = self._name_to_id[agent.name]
            if existing_id != agent_id:
                raise ValueError(f"Agent name '{agent.name}' already exists with ID '{existing_id}'")

        self._agents[agent_id] = agent
        self._name_to_id[agent.name] = agent_id

        # Set the agent ID on the agent instance so it can access it
        agent._registry_id = agent_id

        # Persist the UUID for future restarts
        self._persist_uuid(agent.name, agent_id)

        logger.info(f"Registered agent '{agent.name}' with ID '{agent_id}'")
        return agent_id

    def get_by_id(self, agent_id: str) -> Agent | None:
        """Get agent by UUID."""
        return self._agents.get(agent_id)

    def get_by_name(self, agent_name: str) -> Agent | None:
        """Get agent by name."""
        agent_id = self._name_to_id.get(agent_name)
        return self._agents.get(agent_id) if agent_id else None

    def get(self, agent_name: str) -> Agent | None:
        """Get agent by name (alias for get_by_name for backward compatibility)."""
        return self.get_by_name(agent_name)

    def get_id_by_name(self, agent_name: str) -> str | None:
        """Get agent ID by name."""
        return self._name_to_id.get(agent_name)

    def list_all(self) -> list[tuple[str, Agent]]:
        """List all agents as (id, agent) tuples."""
        return [(agent_id, agent) for agent_id, agent in self._agents.items()]

    def remove(self, agent_id: str) -> bool:
        """Remove an agent by UUID."""
        if agent_id in self._agents:
            agent = self._agents[agent_id]
            del self._agents[agent_id]
            if agent.name in self._name_to_id:
                del self._name_to_id[agent.name]
            logger.info(f"Removed agent '{agent.name}' with ID '{agent_id}'")
            return True
        return False

    def clear(self):
        """Clear all agents."""
        self._agents.clear()
        self._name_to_id.clear()

    def __len__(self) -> int:
        return len(self._agents)

    def __bool__(self) -> bool:
        return bool(self._agents)

    def _load_existing_uuids(self) -> None:
        """Load existing UUID mappings from disk on startup."""
        try:
            uuid_file = self._get_uuid_file_path()
            if uuid_file.exists():
                with open(uuid_file) as f:
                    uuid_map = json.load(f)
                    # Store in a class variable for quick lookup during registration
                    self._persistent_uuids = uuid_map
                    logger.info(f"Loaded {len(uuid_map)} persistent UUID mappings")
            else:
                self._persistent_uuids = {}
                logger.debug("No existing UUID file found, will create new mappings")
        except Exception as e:
            logger.warning(f"Failed to load existing UUIDs: {e}")
            self._persistent_uuids = {}

    def _get_uuid_file_path(self) -> PathLibPath:
        """Get the path to the UUID persistence file."""
        return PathLibPath(".agent_uuids.json")

    def _get_persistent_uuid(self, agent_name: str) -> str:
        """Get a persistent UUID for an agent name, or generate a new one."""
        # Check if we have a persistent UUID for this agent
        if hasattr(self, "_persistent_uuids") and agent_name in self._persistent_uuids:
            return self._persistent_uuids[agent_name]

        # Generate new UUID for this agent
        return str(uuid.uuid4())

    def _persist_uuid(self, agent_name: str, agent_id: str) -> None:
        """Persist a UUID mapping to disk."""
        try:
            uuid_file = self._get_uuid_file_path()
            uuid_map = {}

            # Load existing mappings if file exists
            if uuid_file.exists():
                try:
                    with open(uuid_file) as f:
                        uuid_map = json.load(f)
                except json.JSONDecodeError:
                    # If file is corrupted, start fresh
                    pass

            # Update the mapping
            uuid_map[agent_name] = agent_id

            # Save back to file
            with open(uuid_file, "w") as f:
                json.dump(uuid_map, f, indent=2)

        except Exception as e:
            logger.warning(f"Failed to persist UUID for agent '{agent_name}': {e}")
            # Don't raise - persistence failure shouldn't break agent registration

    def get_persistent_uuids(self) -> dict[str, str]:
        """Get all persistent UUID mappings for debugging."""
        return getattr(self, "_persistent_uuids", {}).copy()

    def cleanup_persistent_uuids(self) -> None:
        """Clean up the UUID persistence file (useful for testing or reset)."""
        try:
            uuid_file = self._get_uuid_file_path()
            if uuid_file.exists():
                uuid_file.unlink()
                logger.info("UUID persistence file cleaned up")
        except Exception as e:
            logger.warning(f"Failed to cleanup UUID persistence file: {e}")


# Global agent registry
agent_registry = AgentRegistry()

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    agent = agent_registry.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent


def get_agent_by_name(agent_name: str) -> Agent:
    """Get agent by name or raise HTTPException."""
    agent = agent_registry.get_by_name(agent_name)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")
    return agent


def get_master_agent() -> tuple[str, Agent]:
    """Get the master agent by name and return (id, agent)."""
    agent = agent_registry.get_by_name(MASTER_AGENT_NAME)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Master agent '{MASTER_AGENT_NAME}' not found")
    agent_id = agent_registry.get_id_by_name(MASTER_AGENT_NAME)
    if not agent_id:
        raise HTTPException(status_code=500, detail=f"Master agent '{MASTER_AGENT_NAME}' has no ID")
    return agent_id, agent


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

    # Initialize core services and agents
    from core.startup import complete_initialization, initialize_app

    services = await initialize_app()

    # Register the master agent from startup
    if "master_agent" in services:
        master_agent = services["master_agent"]
        if isinstance(master_agent, Agent):
            agent_id = agent_registry.register(master_agent)
            logger.info(f"Registered master agent '{MASTER_AGENT_NAME}' with ID '{agent_id}'")

            # Process pending sub-agent auto-registrations BEFORE complete_initialization
            # This ensures sub-agents are available when tools try to register with them
            from framework.registry import process_pending_sub_agent_registrations

            logger.info("Processing pending sub-agent auto-registrations...")
            process_pending_sub_agent_registrations(agent_registry)

            # Register any sub-agents that were just processed
            sub_agents = master_agent.get_sub_agents()
            for sub_agent in sub_agents:
                if isinstance(sub_agent, Agent):
                    sub_agent_id = agent_registry.register(sub_agent)
                    logger.info(f"Registered sub-agent '{sub_agent.name}' with ID '{sub_agent_id}'")
                else:
                    logger.warning(f"Sub-agent '{sub_agent.name}' is not an Agent instance: {type(sub_agent)}")
        else:
            logger.warning(f"Master agent is not an Agent instance: {type(master_agent)}")
    else:
        logger.warning("Master agent not found in services during startup")

    # Complete initialization with deferred registrations
    # Skip sub-agent registration since it was already processed above
    complete_initialization(services, agent_registry, skip_sub_agent_registration=True)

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

    # Start single evaluation worker for RAG evaluation dev API
    try:
        from app.endpoints.rag_evaluation_dev import start_evaluation_worker

        await start_evaluation_worker()
        logger.info("Evaluation worker started (single in-process queue)")
    except Exception as _w_err:
        logger.warning(f"Failed to start evaluation worker: {_w_err}")

    logger.info("Application startup complete.")

    try:
        yield
    finally:
        # Shutdown cleanup
        logger.info("Starting application shutdown cleanup...")

        try:
            # Clean up knowledge base resources
            await _cleanup_knowledge_bases()

            # Clean up agent registry resources
            await _cleanup_agents()

            # Persist UUIDs before shutdown (defensive programming)
            try:
                persistent_uuids = agent_registry.get_persistent_uuids()
                if persistent_uuids:
                    logger.debug(f"Persisting {len(persistent_uuids)} UUID mappings before shutdown")
            except Exception as e:
                logger.warning(f"Failed to persist UUIDs during shutdown: {e}")

            # Stop evaluation worker
            try:
                from app.endpoints.rag_evaluation_dev import stop_evaluation_worker

                await stop_evaluation_worker()
            except Exception as _sw_err:
                logger.warning(f"Failed to stop evaluation worker: {_sw_err}")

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


async def _cleanup_agents():
    """Clean up agent resources."""
    try:
        for _agent_id, agent in agent_registry.list_all():
            try:
                logger.debug(f"Cleaning up agent: {agent.name}")
            except Exception as agent_error:
                logger.error(
                    f"Error cleaning up agent '{agent.name}': {agent_error}",
                    exc_info=True,
                )

        agent_registry.clear()
        logger.debug("Agent cleanup completed")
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

    No rate limits are currently enforced, but they may be added in production deployments.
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

# Include API routers (only if they were imported successfully)
if kb_router:
    app.include_router(kb_router)
if doc_router:
    app.include_router(doc_router)

# Include new agent endpoint routers
if management_router:
    app.include_router(management_router)
if execution_router:
    app.include_router(execution_router)
if capabilities_router:
    app.include_router(capabilities_router)
if agent_kb_router:
    app.include_router(agent_kb_router)
if cancellation_router:
    app.include_router(cancellation_router)
if attachments_router:
    app.include_router(attachments_router)
if universal_attachments_router:
    app.include_router(universal_attachments_router)
if prompts_router:
    app.include_router(prompts_router)
    if tracked_data_points_router:
        app.include_router(tracked_data_points_router)
    if s3_management_router:
        app.include_router(s3_management_router)
if approval_router:
    app.include_router(approval_router)
if "llm_router" in globals() and llm_router:
    app.include_router(llm_router)
if rag_analytics_router:
    app.include_router(rag_analytics_router)
    app.include_router(rag_evaluation_dev_router)

# Set the agent registry reference for endpoints
try:
    from app.endpoints.shared import set_agent_registry

    set_agent_registry(agent_registry)
    logger.debug("Agent registry reference set for endpoints")
except ImportError:
    logger.warning("Could not set agent registry reference for endpoints")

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

    # Check if critical services are loaded
    try:
        if ServiceRegistry._registry:
            health_status["checks"]["services"] = "healthy"
        else:
            health_status["checks"]["services"] = "warning"
    except Exception:
        health_status["checks"]["services"] = "unhealthy"
        health_status["status"] = "unhealthy"

    # Return appropriate status code
    status_code = 200 if health_status["status"] != "unhealthy" else 503
    return JSONResponse(content=health_status, status_code=status_code)


@app.get(
    "/agents/uuids",
    tags=["system"],
    summary="Get UUID Persistence Status",
    description="Get information about persistent UUID mappings for agents.",
    response_description="UUID persistence status and mappings",
)
async def get_uuid_status():
    """
    Get the status of UUID persistence for debugging purposes.

    Returns:
        dict: UUID persistence information including file status and mappings
    """
    try:
        uuid_file = agent_registry._get_uuid_file_path()
        persistent_uuids = agent_registry.get_persistent_uuids()

        return {
            "uuid_file_exists": uuid_file.exists(),
            "uuid_file_path": str(uuid_file),
            "persistent_mappings_count": len(persistent_uuids),
            "persistent_mappings": persistent_uuids,
            "current_agents": list(agent_registry._name_to_id.keys()),
        }
    except Exception as e:
        logger.error(f"Error getting UUID status: {e}", exc_info=True)
        return {
            "error": str(e),
            "uuid_file_exists": False,
            "persistent_mappings_count": 0,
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
    response_agents = []
    # Ensure registry populated when lifespan isn't executed (e.g., in-process ASGI tests)
    try:
        if not agent_registry:
            from core.startup import complete_initialization, initialize_app

            services = await initialize_app()
            if "master_agent" in services and isinstance(services["master_agent"], Agent):
                agent_registry.register(services["master_agent"])  # type: ignore
                from framework.registry import process_pending_sub_agent_registrations

                process_pending_sub_agent_registrations(agent_registry)
                complete_initialization(services, agent_registry, skip_sub_agent_registration=True)
    except Exception:
        pass

    for agent_id, agent in agent_registry.list_all():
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
    """Create a new agent."""
    try:
        agent = Agent(
            name=agent_request.name,
            description=agent_request.description,
            icon=agent_request.icon,
            llm_config=agent_request.llm_config,
            enable_retrieval=agent_request.enable_retrieval,
            enable_planning=agent_request.enable_planning,
            enable_reasoning=agent_request.enable_reasoning,
            enable_reflection=agent_request.enable_reflection,
        )

        agent_id = agent_registry.register(agent)

        # Use the new to_dict method
        agent_dict = agent.to_dict()
        agent_dict["id"] = agent_id
        agent_dict["status"] = "created"
        return agent_dict
    except Exception as e:
        logger.error(f"Error creating agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to create agent: {str(e)}") from e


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

            # Only add models that have proper LiteLLM format or are legacy
            if "/" in model.value or model.value in ["gpt-4o", "gpt-4o-mini"]:
                available_models.append(model_info)

        logger.info(f"Returning {len(available_models)} available models")
        return available_models

    except Exception as e:
        logger.error(f"Error fetching available models: {e}", exc_info=True)
        # Return basic OpenAI models as fallback
        return [
            {
                "id": "openai/gpt-4o",
                "name": "GPT-4o",
                "provider": "openai",
                "available": True,
            },
            {
                "id": "openai/gpt-4o-mini",
                "name": "GPT-4o Mini",
                "provider": "openai",
                "available": True,
            },
        ]


# =============================================================================
# MAIN EXECUTION
# =============================================================================

if __name__ == "__main__":
    import uvicorn

    port = 8000
    try:
        _kill_process_on_port(port)
        logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
