# import asyncio
# import logging
# import time
# import uuid
# import sys
# import os
# from contextlib import asynccontextmanager
# from typing import List, Union, Dict, Any
# 
# # Add parent directory to Python path for relative imports
# sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 
# # Import core components
# from core.config import MASTER_AGENT_NAME, GLOBAL_KNOWLEDGE_BASES
# 
# # Import framework components needed by endpoints
# from fastapi import FastAPI, HTTPException, Path  # type: ignore
# from fastapi.middleware.cors import CORSMiddleware  # type: ignore
# from fastapi.responses import StreamingResponse as FastAPIStreamingResponse  # type: ignore
# 
# # Import the enhanced logger
# from framework.streaming.enhanced_logger import (
#     LogEventType, 
#     get_logger, 
#     conversation_id_var, 
#     message_id_var, 
# )
# from framework.models.core_models import AgentRequest, BaseAgentInfo, ToolInfoResponse
# from framework.models.stream_models import create_error_chunk, ExecutionContext
# from framework.models.enums import ExecutionType
# from framework.registry import agent_registry
# from framework.knowledge.knowledge_base import KnowledgeBase
# from framework.services import ServiceRegistry
# 
# # Import knowledge base endpoints
# from app.endpoints.knowledge_bases import router as kb_router, doc_router
# 
# # Get the enhanced logger
# logger = get_logger()
# 
# 
# # =============================================================================
# # CONFIGURATION & SETUP
# # =============================================================================
# 
# # Log startup information
# logger.info("Success Agents server starting up", event=LogEventType.SYSTEM_INFO)
# 
# # Set Log Level AFTER settings are potentially loaded
# log_level = os.getenv("LOG_LEVEL", "INFO")
# try:
#     logger.set_verbosity(log_level)
#     logger.info(f"Log level set to {log_level.upper()}")
# except ValueError as e:
#     logger.set_verbosity(logging.INFO)  # Fallback to INFO on error
#     logger.warning(f"Invalid LOG_LEVEL '{log_level}': {e}. Defaulting to INFO.")
# 
# 
# # =============================================================================
# # HELPER FUNCTIONS
# # =============================================================================
# 
# def _get_agent(agent_name: str = MASTER_AGENT_NAME):
#     """Get agent from registry or return error response."""
#     agent = agent_registry.get(agent_name)
#     if not agent:
#         error_message = f"Agent '{agent_name}' not found in registry."
#         logger.error(error_message)
#         return None
#     return agent
# 
# 
# async def streaming_request(
#     agent_request: AgentRequest, 
#     agent, 
#     conversation_id: str, 
#     message_id: str
# ):
#     """Handle streaming agent requests with SSE."""
#     from framework.models.stream_models import create_sse_response, ExecutionContext
#     
#     # Create generator that yields chunks from agent
#     async def chunk_generator():
#         try:
#             # Build capability overrides from request
#             kwargs = {}
#             if agent_request.enable_retrieval is not None:
#                 kwargs['enable_retrieval_override'] = agent_request.enable_retrieval
#             if agent_request.enable_planning is not None:
#                 kwargs['enable_planning_override'] = agent_request.enable_planning
#             if agent_request.enable_reasoning is not None:
#                 kwargs['enable_reasoning_override'] = agent_request.enable_reasoning
#             if agent_request.enable_reflection is not None:
#                 kwargs['enable_reflection_override'] = agent_request.enable_reflection
#             
#             # Directly iterate over agent's generator
#             async for chunk in agent.run(
#                 message=agent_request.message,
#                 conversation_id=conversation_id,
#                 message_id=message_id,
#                 history=agent_request.history or [],
#                 parent_call_id=None,
#                 **kwargs
#             ):
#                 # Chunks should now be MessageChunk objects from agent.run()
#                 yield chunk
#             
#         except Exception as e:
#             logger.error(f"Error during chunk generation: {e}", exc_info=True)
#             context = ExecutionContext.create(
#                 conversation_id=conversation_id,
#                 message_id=message_id,
#                 call_type=ExecutionType.AGENT,
#                 call_name="master_agent"
#             )
#             error_chunk = create_error_chunk(
#                 context=context,
#                 error_message=f"An unexpected error occurred: {type(e).__name__}",
#                 error_type=type(e).__name__,
#                 details={"error": str(e)}
#             )
#             yield error_chunk
#     
#     # Use the framework's SSE response helper
#     return create_sse_response(chunk_generator())
# 
# 
# async def request(
#     agent_request: AgentRequest, 
#     agent, 
#     conversation_id: str, 
#     message_id: str
# ):
#     """Handle non-streaming agent requests by returning all chunks at once."""
#     start_time = time.time()
#     all_chunks = []
#     
#     # Build capability overrides from request
#     kwargs = {}
#     if agent_request.enable_retrieval is not None:
#         kwargs['enable_retrieval_override'] = agent_request.enable_retrieval
#     if agent_request.enable_planning is not None:
#         kwargs['enable_planning_override'] = agent_request.enable_planning
#     if agent_request.enable_reasoning is not None:
#         kwargs['enable_reasoning_override'] = agent_request.enable_reasoning
#     if agent_request.enable_reflection is not None:
#         kwargs['enable_reflection_override'] = agent_request.enable_reflection
#     
#     # Collect all chunks from agent's generator
#     # Base agent handles all exceptions and converts them to proper error chunks
#     async for chunk in agent.run(
#         message=agent_request.message,
#         conversation_id=conversation_id,
#         message_id=message_id,
#         history=agent_request.history or [],
#         parent_call_id=None,
#         **kwargs
#     ):
#         # Chunks are MessageChunk objects from agent.run()
#         if hasattr(chunk, 'model_dump'):
#             all_chunks.append(chunk.model_dump())
#         elif hasattr(chunk, 'to_dict'):
#             all_chunks.append(chunk.to_dict())
#         else:
#             logger.error(f"Unexpected chunk type from agent: {type(chunk)}")
#             # Create error chunk for invalid chunk types (very rare edge case)
#             context = ExecutionContext.create(
#                 conversation_id=conversation_id,
#                 message_id=message_id,
#                 call_type=ExecutionType.AGENT,
#                 call_name="master_agent"
#             )
#             error_chunk = create_error_chunk(
#                 context=context,
#                 error_message=f"Invalid chunk type: {type(chunk)}",
#                 error_type="InvalidChunkType"
#             )
#             all_chunks.append(error_chunk.model_dump())
#     
#     processing_time_ms = int((time.time() - start_time) * 1000)
#     
#     # Add processing metadata to the last chunk
#     if all_chunks:
#         last_chunk = all_chunks[-1]
#         if not last_chunk.get('metadata'):
#             last_chunk['metadata'] = {}
#         last_chunk['metadata']['processing_time_ms'] = processing_time_ms
#         last_chunk['metadata']['total_chunks'] = len(all_chunks)
#     
#     # Return chunks array - same format as streaming but all at once
#     return all_chunks
# 
# 
# def error(e: Exception, conversation_id: str, message_id: str) -> List[Dict[str, Any]]:
#     """Standardized error handling for unhandled exceptions."""
#     logger.exception(f"Unhandled error in /agent endpoint: {e}")
#     context = ExecutionContext.create(
#         conversation_id=conversation_id,
#         message_id=message_id,
#         call_type=ExecutionType.AGENT,
#         call_name="system"
#     )
#     error_chunk = create_error_chunk(
#         context=context,
#         error_message="Unhandled agent interaction error",
#         error_type="UnhandledError",
#         details={"error": str(e)}
#     )
#     return [error_chunk.model_dump()]
# 
# 
# def _kill_process_on_port(port: int):
#     """Kill any process running on the specified port."""
#     import subprocess
#     try:
#         cmd = f"lsof -ti tcp:{port} | xargs kill -9"
#         subprocess.run(cmd, shell=True, check=False)
#     except Exception as kill_err:
#         logger.warning(f"Could not kill process on port {port}: {kill_err}", event=LogEventType.SYSTEM_WARNING)
# 
# 
# # =============================================================================
# # FASTAPI APP SETUP
# # =============================================================================
# 
# @asynccontextmanager
# async def lifespan(app: FastAPI):
#     """Application startup and shutdown events."""
#     # Startup
#     logger.info("Starting application initialization...")
#     
#     # Initialize core services and agents
#     from core.startup import initialize_app
#     services = await initialize_app()
#     
#     # Initialize knowledge bases if configured
#     if GLOBAL_KNOWLEDGE_BASES:
#         # Create KnowledgeBase instances directly and register them
#         from framework.knowledge.knowledge_base import KnowledgeBase
#         
#         for kb_config in GLOBAL_KNOWLEDGE_BASES:
#             try:
#                 # Create KnowledgeBase instance with simplified constructor
#                 kb = KnowledgeBase(**kb_config)
#                 
#                 # Initialize the knowledge base
#                 await kb.initialize()
#                 
#                 # Register it
#                 await KnowledgeBase.register(kb)
#                 
#                 logger.info(f"Initialized knowledge base: {kb.name}")
#             except Exception as e:
#                 logger.error(f"Failed to initialize knowledge base {kb_config.get('name', 'unknown')}: {e}")
#     else:
#         logger.info("No knowledge bases configured - knowledge search capabilities will be disabled")
#     
#     logger.info("Application startup complete.")
#     
#     try:
#         yield
#     finally:
#         # Shutdown cleanup
#         logger.info("Starting application shutdown cleanup...")
#         
#         try:
#             # Clean up knowledge base resources
#             await _cleanup_knowledge_bases()
#             
#             # Clean up agent registry resources
#             await _cleanup_agents()
#             
#             # Clean up service registry
#             _cleanup_services()
#             
#             logger.info("Application shutdown cleanup complete.")
#         except Exception as cleanup_error:
#             logger.error(f"Error during shutdown cleanup: {cleanup_error}", exc_info=True)
#         
#         logger.info("Application shutdown complete.")
# 
# 
# async def _cleanup_knowledge_bases():
#     """Clean up knowledge base resources to prevent leaks."""
#     try:
#         # Get all knowledge bases and clean them up
#         all_kbs = KnowledgeBase.list()
#         for kb in all_kbs:
#             try:
#                 # Most cleanup is handled automatically by Python's garbage collection
#                 # Just log that we're cleaning up
#                 logger.debug(f"Cleaning up knowledge base: {kb.name}")
#             except Exception as kb_error:
#                 logger.error(f"Error cleaning up knowledge base: {kb_error}", exc_info=True)
#         
#         # Clear the registry
#         KnowledgeBase.clear()
#         
#         logger.debug("Knowledge base cleanup completed")
#     except Exception as e:
#         logger.error(f"Error cleaning up knowledge bases: {e}", exc_info=True)
# 
# 
# async def _cleanup_agents():
#     """Clean up agent resources to prevent leaks."""
#     try:
#         # Clean up each agent's resources
#         for agent_name, agent in agent_registry.items():
#             try:
#                 # Most cleanup is handled automatically by Python's garbage collection
#                 # Just log that we're cleaning up
#                 logger.debug(f"Cleaning up agent: {agent_name}")
#                     
#             except Exception as agent_error:
#                 logger.error(f"Error cleaning up agent '{agent_name}': {agent_error}", exc_info=True)
#         
#         # Clear registries
#         agent_registry.clear()
#         
#         logger.debug("Agent cleanup completed")
#     except Exception as e:
#         logger.error(f"Error cleaning up agents: {e}", exc_info=True)
# 
# 
# def _cleanup_services():
#     """Clean up service registry resources."""
#     try:
#         # Clean up services that might have cleanup methods
#         services = ServiceRegistry.get_all()
#         for service_name, service in services.items():
#             try:
#                 if hasattr(service, 'cleanup'):
#                     if asyncio.iscoroutinefunction(service.cleanup):
#                         # If it's async, we need to run it
#                         asyncio.create_task(service.cleanup())
#                     else:
#                         service.cleanup()
#             except Exception as service_error:
#                 logger.error(f"Error cleaning up service '{service_name}': {service_error}", exc_info=True)
#         
#         # Clear the service registry
#         ServiceRegistry.clear()
#         
#         logger.debug("Service cleanup completed")
#     except Exception as e:
#         logger.error(f"Error cleaning up services: {e}", exc_info=True)
# 
# 
# # Initialize FastAPI app
# app = FastAPI(lifespan=lifespan)
# 
# # Add CORS middleware
# app.add_middleware(
#     CORSMiddleware,
#     allow_origins=["*"],
#     allow_credentials=True,
#     allow_methods=["*"],
#     allow_headers=["*"],
# )
# 
# # Include API routers
# app.include_router(kb_router)
# app.include_router(doc_router)
# 
# 
# # =============================================================================
# # CLEAN ENDPOINT DEFINITIONS
# # =============================================================================
# 
# @app.get("/")
# async def root():
#     """Root endpoint to check if the server is running."""
#     return {"status": "ok", "message": "Server is running"}
# 
# 
# @app.get("/agents", response_model=List[BaseAgentInfo])
# async def list_agents():
#     """List all registered agents."""
#     response_agents = []
#     if not agent_registry:
#         logger.warning("Agent registry is empty when calling /agents.")
#         return []
# 
#     for agent_name, agent_instance in agent_registry.items():
#         try:
#             tool_count = len(agent_instance.list_tools(format="internal"))
#             sub_agent_count = len(agent_instance.list_agents(format="internal"))
#             description = getattr(agent_instance, 'description', None)
#             icon = getattr(agent_instance, 'icon', None)
# 
#             response_agents.append(
#                 BaseAgentInfo(
#                     name=agent_name,
#                     description=description,
#                     icon=icon,
#                     tool_count=tool_count,
#                     sub_agent_count=sub_agent_count,
#                 )
#             )
#         except Exception as e:
#             logger.error(f"Error fetching info for agent '{agent_name}': {e}", exc_info=True)
# 
#     logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
#     return response_agents
# 
# 
# @app.get("/agents/{agent_name}/tools", response_model=List[ToolInfoResponse])
# async def list_tools(
#     agent_name: str = Path(..., title="The name of the agent whose tools to list")
# ):
#     """List tools registered with a specific agent."""
#     agent_instance = agent_registry.get(agent_name)
#     if not agent_instance:
#         logger.warning(f"Agent '{agent_name}' not found when calling /agents/{agent_name}/tools.")
#         raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")
# 
#     try:
#         agent_tools_internal = agent_instance.list_tools(format="internal")
#         response_tools = []
#         for t_dict in agent_tools_internal:
#             t_dict['agent_name'] = agent_name
#             try:
#                 response_tools.append(ToolInfoResponse(**t_dict))
#             except Exception as model_err:
#                  logger.error(f"Error creating ToolInfoResponse for tool '{t_dict.get('name', 'Unknown')}' in agent '{agent_name}': {model_err}", data=t_dict)
# 
#         logger.info(f"Returning {len(response_tools)} tools for agent '{agent_name}' via /agents/{agent_name}/tools endpoint")
#         return response_tools
#     except Exception as e:
#         logger.exception(f"Error listing tools for agent '{agent_name}': {e}")
#         raise HTTPException(status_code=500, detail=f"Error listing tools for agent '{agent_name}': {e}")
# 
# 
# @app.post("/chat", response_model=None)
# async def call_agent(
#     agent_request: AgentRequest,
# ) -> Union[FastAPIStreamingResponse, List[Dict[str, Any]]]:
#     """
#     Main endpoint for agent interactions.
#     Returns:
#     - FastAPIStreamingResponse for streaming requests (SSE format)
#     - List[Dict] for non-streaming requests (array of chunks, including error chunks)
#     """
#     conversation_id = agent_request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
#     message_id = agent_request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
# 
#     # Set context variables for logging
#     cv_token_conv = conversation_id_var.set(conversation_id)  # type: ignore
#     cv_token_msg = message_id_var.set(message_id)  # type: ignore
# 
#     try:
#         # Get agent or return error
#         agent = _get_agent()
#         if not agent:
#             return error(RuntimeError("Agent not found"), conversation_id, message_id)
# 
#         logger.info(f"Request: '{str(agent_request.message)[:80]}{'...' if len(str(agent_request.message)) > 80 else ''}')")
# 
#         # Route to appropriate handler
#         if agent_request.stream:
#             return await streaming_request(agent_request, agent, conversation_id, message_id)
#         else:
#             return await request(agent_request, agent, conversation_id, message_id)
# 
#     except HTTPException:
#         raise
#     except Exception as e:
#         return error(e, conversation_id, message_id)
#     finally:
#         conversation_id_var.reset(cv_token_conv)
#         message_id_var.reset(cv_token_msg)
# 
# 
# 
# # =============================================================================
# # MAIN EXECUTION
# # =============================================================================
# 
# if __name__ == "__main__":
#     import uvicorn  # type: ignore
# 
#     port = 8000
#     try:
#         _kill_process_on_port(port)
#         logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
#         uvicorn.run(
#             "main:app", 
#             host="0.0.0.0", 
#             port=port, 
#             reload=False
#         )
#     except Exception as e:
#         logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
#         print(f"Error starting server: {e}")
