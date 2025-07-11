import asyncio
import logging
import time
import uuid
import sys
import os
from contextlib import asynccontextmanager
from typing import List, Union, Dict, Any, Optional

# Add parent directory to Python path for relative imports
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import core components
from config.settings import MASTER_AGENT_NAME, GLOBAL_KNOWLEDGE_BASES

# Import framework components
from fastapi import FastAPI, HTTPException, Path
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse as FastAPIStreamingResponse

# Import the enhanced logger
from framework.logging.enhanced_logger import (
    LogEventType, 
    get_logger, 
    conversation_id_var, 
    message_id_var, 
)

# Import new architecture components
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.models.executable import Event, EventType, EventMetadata
from framework.models.enums import ExecutionType
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.services import ServiceRegistry

# Import API models
from framework.models.core_models import AgentRequest, BaseAgentInfo, ToolInfoResponse

# Import utilities
from framework.utils.kwargs_utils import extract_client_ids, build_call_id

# Import knowledge base endpoints
try:
    from app.endpoints.knowledge_bases import router as kb_router, doc_router
except ImportError:
    # For testing when run as standalone script
    kb_router = None
    doc_router = None

# Import agent endpoints  
try:
    from app.endpoints import (
        management_router, 
        execution_router, 
        capabilities_router, 
        kb_router as agent_kb_router
    )
except ImportError:
    # For testing when run as standalone script, try relative import
    try:
        # Add the current directory to path for relative imports
        import sys
        import os
        current_dir = os.path.dirname(os.path.abspath(__file__))
        if current_dir not in sys.path:
            sys.path.insert(0, current_dir)
        from app.endpoints import (
            management_router, 
            execution_router, 
            capabilities_router, 
            kb_router as agent_kb_router
        )
    except ImportError:
        management_router = None
        execution_router = None
        capabilities_router = None
        agent_kb_router = None

# Get the enhanced logger
logger = get_logger()

# =============================================================================
# AGENT REGISTRY WITH UUID SUPPORT
# =============================================================================

class AgentRegistry:
    """Registry for managing agents with UUID support."""
    
    def __init__(self):
        self._agents: Dict[str, Agent] = {}  # agent_id -> Agent
        self._name_to_id: Dict[str, str] = {}  # agent_name -> agent_id
    
    def register(self, agent: Agent, agent_id: Optional[str] = None) -> str:
        """Register an agent and return its UUID."""
        if agent_id is None:
            agent_id = str(uuid.uuid4())
        
        # Check for duplicate names
        if agent.name in self._name_to_id:
            existing_id = self._name_to_id[agent.name]
            if existing_id != agent_id:
                raise ValueError(f"Agent name '{agent.name}' already exists with ID '{existing_id}'")
        
        self._agents[agent_id] = agent
        self._name_to_id[agent.name] = agent_id
        
        logger.info(f"Registered agent '{agent.name}' with ID '{agent_id}'")
        return agent_id
    
    def get_by_id(self, agent_id: str) -> Optional[Agent]:
        """Get agent by UUID."""
        return self._agents.get(agent_id)
    
    def get_by_name(self, agent_name: str) -> Optional[Agent]:
        """Get agent by name."""
        agent_id = self._name_to_id.get(agent_name)
        return self._agents.get(agent_id) if agent_id else None
    
    def get_id_by_name(self, agent_name: str) -> Optional[str]:
        """Get agent ID by name."""
        return self._name_to_id.get(agent_name)
    
    def list_all(self) -> List[tuple[str, Agent]]:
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

# Global agent registry
agent_registry = AgentRegistry()

# =============================================================================
# SSE RESPONSE FOR EVENTS
# =============================================================================

def create_sse_response(event_generator) -> FastAPIStreamingResponse:
    """Create SSE response from Event generator."""
    
    async def event_stream():
        """Convert Events to SSE format."""
        try:
            async for event in event_generator:
                if isinstance(event, Event):
                    # Convert Event to SSE format
                    event_data = {
                        "type": event.type.value,
                        "call_id": event.call_id,
                        "parent_call_id": event.parent_call_id,
                        "root_call_id": event.root_call_id,
                        "content": event.content,
                        "timestamp": event.timestamp.isoformat(),
                        "metadata": {
                            "icon": event.metadata.icon if event.metadata else None,
                            "display_name": event.metadata.display_name if event.metadata else None,
                            "type": event.metadata.type if event.metadata else None,
                            "description": event.metadata.description if event.metadata else None,
                        } if event.metadata else None
                    }
                    
                    # Send as SSE
                    import json
                    yield f"data: {json.dumps(event_data)}\n\n"
                else:
                    # Handle unexpected event types
                    logger.warning(f"Unexpected event type in SSE stream: {type(event)}")
                    
        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}", exc_info=True)
            # Send error event
            error_event = {
                "type": "error",
                "call_id": build_call_id("error"),
                "content": {
                    "error_message": str(e),
                    "error_type": type(e).__name__
                },
                "timestamp": time.time()
            }
            import json
            yield f"data: {json.dumps(error_event)}\n\n"
    
    return FastAPIStreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Cache-Control"
        }
    )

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
        logger.warning(f"Could not kill process on port {port}: {kill_err}", event=LogEventType.SYSTEM_WARNING)

# =============================================================================
# FASTAPI APP SETUP
# =============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    # Startup
    logger.info("Starting application initialization...")
    
    # Initialize core services and agents
    from core.startup import initialize_app
    services = await initialize_app()
    
    # Register the master agent from startup
    if "master_agent" in services:
        master_agent = services["master_agent"]
        if isinstance(master_agent, Agent):
            agent_registry.register(master_agent)
            logger.info(f"Registered master agent '{MASTER_AGENT_NAME}' with ID")
        else:
            logger.warning(f"Master agent is not an Agent instance: {type(master_agent)}")
    else:
        logger.warning("Master agent not found in services during startup")
    
    # Initialize knowledge bases if configured
    if GLOBAL_KNOWLEDGE_BASES:
        from framework.knowledge.knowledge_base import KnowledgeBase
        
        for kb_config in GLOBAL_KNOWLEDGE_BASES:
            try:
                kb = KnowledgeBase(**kb_config)
                await kb.initialize()
                await KnowledgeBase.register(kb)
                logger.info(f"Initialized knowledge base: {kb.name}")
            except Exception as e:
                logger.error(f"Failed to initialize knowledge base {kb_config.get('name', 'unknown')}: {e}")
    else:
        logger.info("No knowledge bases configured - knowledge search capabilities will be disabled")
    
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
        for agent_id, agent in agent_registry.list_all():
            try:
                logger.debug(f"Cleaning up agent: {agent.name}")
            except Exception as agent_error:
                logger.error(f"Error cleaning up agent '{agent.name}': {agent_error}", exc_info=True)
        
        agent_registry.clear()
        logger.debug("Agent cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up agents: {e}", exc_info=True)

def _cleanup_services():
    """Clean up service registry resources."""
    try:
        services = ServiceRegistry.get_all()
        for service_name, service in services.items():
            try:
                if hasattr(service, 'cleanup'):
                    if asyncio.iscoroutinefunction(service.cleanup):
                        asyncio.create_task(service.cleanup())
                    else:
                        service.cleanup()
            except Exception as service_error:
                logger.error(f"Error cleaning up service '{service_name}': {service_error}", exc_info=True)
        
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

# Initialize FastAPI app
app = FastAPI(lifespan=lifespan)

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

# =============================================================================
# CORE ENDPOINTS
# =============================================================================

@app.get("/")
async def root():
    """Root endpoint to check if the server is running."""
    return {"status": "ok", "message": "Server is running"}

@app.get("/agents", response_model=List[BaseAgentInfo])
async def list_agents():
    """List all registered agents."""
    response_agents = []
    
    for agent_id, agent in agent_registry.list_all():
        try:
            tool_count = len(agent.list_tools())
            sub_agent_count = len(agent.list_sub_agents())
            
            response_agents.append(
                BaseAgentInfo(
                    name=agent.name,
                    description=agent.description,
                    icon=agent.icon,
                    tool_count=tool_count,
                    sub_agent_count=sub_agent_count,
                )
            )
        except Exception as e:
            logger.error(f"Error fetching info for agent '{agent.name}': {e}", exc_info=True)
    
    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents

@app.post("/agents")
async def create_agent(
    name: str,
    description: Optional[str] = None,
    icon: Optional[str] = None,
    llm_config: Optional[Dict[str, Any]] = None,
    enable_retrieval: bool = True,
    enable_planning: bool = True,
    enable_reasoning: bool = True,
    enable_reflection: bool = True,
):
    """Create a new agent."""
    try:
        agent = Agent(
            name=name,
            description=description,
            icon=icon,
            llm_config=llm_config,
            enable_retrieval=enable_retrieval,
            enable_planning=enable_planning,
            enable_reasoning=enable_reasoning,
            enable_reflection=enable_reflection,
        )
        
        agent_id = agent_registry.register(agent)
        
        return {
            "id": agent_id,
            "name": agent.name,
            "description": agent.description,
            "icon": agent.icon,
            "status": "created"
        }
    except Exception as e:
        logger.error(f"Error creating agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to create agent: {str(e)}")

# =============================================================================
# LEGACY CHAT ENDPOINT (for backward compatibility)
# =============================================================================

@app.post("/chat", response_model=None)
async def chat(
    agent_request: AgentRequest,
):
    """
    Legacy chat endpoint that uses the master agent.
    
    This endpoint maintains backward compatibility with the old system
    while using the new Event-based architecture internally.
    """
    conversation_id, message_id = extract_client_ids(agent_request)

    # Set context variables for logging
    cv_token_conv = conversation_id_var.set(conversation_id)
    cv_token_msg = message_id_var.set(message_id)

    try:
        # Get master agent
        master_agent_id, master_agent = get_master_agent()
        
        logger.info(f"Chat request: '{str(agent_request.message)[:80]}{'...' if len(str(agent_request.message)) > 80 else ''}'")

        # Build kwargs for valid overrides (capabilities are set during agent creation, not runtime)
        kwargs = {}
        # Note: Capability overrides (enable_*) are not supported at runtime
        # They are configured during agent creation via Agent constructor

        # Convert history from HistoryMessage to Dict format
        conversation_history = []
        if agent_request.history:
            for hist_msg in agent_request.history:
                if hasattr(hist_msg, 'model_dump'):
                    # It's a HistoryMessage pydantic model
                    conversation_history.append(hist_msg.model_dump())
                elif isinstance(hist_msg, dict):
                    # It's already a dict
                    conversation_history.append(hist_msg)
                else:
                    # Convert to dict manually
                    conversation_history.append({
                        "role": getattr(hist_msg, 'role', 'user'),
                        "content": getattr(hist_msg, 'content', str(hist_msg))
                    })

        # Create event generator
        event_generator = master_agent.run(
            input=agent_request.message,
            stream=agent_request.stream,
            verbose=False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            **kwargs
        )

        if agent_request.stream:
            # Return SSE stream
            return create_sse_response(event_generator)
        else:
            # Collect all events and return as JSON
            events = []
            async for event in event_generator:
                if isinstance(event, Event):
                    events.append({
                        "type": event.type.value,
                        "call_id": event.call_id,
                        "parent_call_id": event.parent_call_id,
                        "root_call_id": event.root_call_id,
                        "content": event.content,
                        "timestamp": event.timestamp.isoformat(),
                        "metadata": {
                            "icon": event.metadata.icon if event.metadata else None,
                            "display_name": event.metadata.display_name if event.metadata else None,
                            "type": event.metadata.type if event.metadata else None,
                            "description": event.metadata.description if event.metadata else None,
                        } if event.metadata else None
                    })
            
            return events

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in chat endpoint: {e}", exc_info=True)
        # Return error event
        error_event = {
            "type": "error",
            "call_id": build_call_id("error"),
            "content": {
                "error_message": str(e),
                "error_type": type(e).__name__
            },
            "timestamp": time.time()
        }
        return [error_event]
    finally:
        conversation_id_var.reset(cv_token_conv)
        message_id_var.reset(cv_token_msg)

# =============================================================================
# MAIN EXECUTION
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    
    port = 8000
    try:
        _kill_process_on_port(port)
        logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run(
            "app:app", 
            host="0.0.0.0", 
            port=port, 
            reload=False
        )
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
        print(f"Error starting server: {e}") 