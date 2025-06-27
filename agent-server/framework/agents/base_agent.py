"""
Base Agent Framework

This module provides the foundational BaseAgent class that all agents inherit from.
It handles the core agent lifecycle, conversation management, and streaming capabilities.

Key Features:
1. Universal Streaming: All agents use MessageChunk for consistent streaming
2. Tool Integration: Seamless tool execution with progress tracking
3. Capability System: Built-in support for planning, reasoning, and reflection
4. LLM Integration: Direct integration with language models for conversation
5. Error Handling: Comprehensive error handling and recovery

The BaseAgent provides a unified interface where all streaming events flow through
the same MessageChunk format, enabling consistent frontend handling and
universal composability across all agent types.

Usage:
    @agent(name="my_agent")
    class MyAgent(BaseAgent):
        async def run(self, message: str):
            # Agent implementation
            return "Response"

Important Notes:
- All agents inherit stream handler from parent context
- Tools can emit progress updates via MessageChunk
- Capabilities (planning, reasoning, reflection) use unified chunk format
- Sub-agents automatically inherit proper execution context
"""

import json
import asyncio
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, AsyncGenerator, Union, TypedDict
from functools import cached_property

from framework.streaming.enhanced_logger import get_logger, LogEventType
from framework.models.enums import ExecutionType, MessageRole, ChunkStage, ChunkState, ChunkStatus
from framework.models.stream_models import MessageChunk, create_message_chunk, create_error_chunk, ExecutionContext
from framework.models.agent_models import AgentConfig
from framework.models.core_models import ToolResponse
from framework.llm.llm_service import LLMService
from framework.llm.openai_utils import convert_to_openai_messages
from framework.tools.tool_executor import ToolExecutor
from framework.tools.base_tool import BaseTool
from core.config import DEFAULT_MAX_TURNS, DEFAULT_MAX_REFLECTION_ATTEMPTS
from framework.tools.tool_manager import ToolManager
from framework.streaming.call_tracker import CallTracker
from framework.services import ServiceRegistry
from config.error_handling import ToolNotFoundError, ToolExecutionError
from framework.llm.tool_context import enrich_tool_calls

# Get the enhanced logger
logger = get_logger()

class BaseAgent:
    """
    Base class for modular agents with retrieval,planning, reasoning, and reflection capabilities.
    
    This class provides a comprehensive framework for building intelligent agents that can:
    - Plan complex multi-step tasks
    - Reason through problems step-by-step
    - Reflect on their outputs and improve them
    - Execute tools and manage sub-agents
    - Stream real-time updates to clients
    
    Uses capability tools for:
    - Retrieval: retrieval tool for knowledge base search
    - Planning: planning tool for structured task planning
    - Reasoning: reasoning tool for step-by-step analysis
    - Reflection: reflection tool for response evaluation and improvement
    """

    def __init__(self, name: str = None, **config_overrides):
        """
        Initialize the BaseAgent with minimal setup.
        
        Args:
            name: The name of the agent (uses class name if not provided)
            **config_overrides: Override any configuration or dependencies
                - llm_service: Override the LLM service
                - tool_manager: Override the tool manager  
                - call_tracker: Override the call tracker
                - Any AgentConfig fields (description, llm_config, etc.)
        """
        self.name = name or self._get_agent_name()
        self._config_overrides = config_overrides
        self._initialized = False
        
        # Current Run Context IDs (set at the start of each run)
        self.current_call_id: Optional[str] = None
        self.current_parent_call_id: Optional[str] = None
        self.current_root_call_id: Optional[str] = None
        self.current_call_type: Optional[ExecutionType] = None
        self.current_conversation_id: Optional[str] = None
        self.current_message_id: Optional[str] = None
        
        # Knowledge base management
        self._registered_knowledge_bases: List[str] = []
        
        # Log initialization (minimal - services not loaded yet)
        logger.debug(f"BaseAgent instance created (pre-init): {self.name}")
    
    def _get_agent_name(self) -> str:
        """Get agent name from decorator or class name."""
        if hasattr(self.__class__, '_agent_config'):
            return self.__class__._agent_config.get('name', self.__class__.__name__)
        return self.__class__.__name__
    
    @cached_property
    def llm_service(self) -> LLMService:
        """Get LLM service, lazy-loaded."""
        # Check if explicitly provided in constructor
        if 'llm_service' in self._config_overrides:
            return self._config_overrides['llm_service']
        
        # Get from registry
        try:
            return ServiceRegistry.get('llm_service', LLMService)
        except ValueError as e:
            raise RuntimeError(
                f"LLM service not available for agent '{self.name}'. "
                "Ensure services are initialized before creating agents."
            ) from e
    
    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        # Check if explicitly provided
        if 'tool_manager' in self._config_overrides:
            return self._config_overrides['tool_manager']
        
        # Create new tool manager for this agent
        return ToolManager(agent_name=self.name)
    
    @cached_property
    def call_tracker(self) -> CallTracker:
        """Get call tracker, lazy-loaded."""
        # Check if explicitly provided
        if 'call_tracker' in self._config_overrides:
            return self._config_overrides['call_tracker']
        
        # Try to get from registry, but make it optional for testing
        try:
            return ServiceRegistry.get('call_tracker', CallTracker)
        except ValueError:
            # If no call tracker available, create a minimal mock for testing
            logger.warning(
                f"No call tracker available for agent '{self.name}'. "
                "Creating minimal mock for testing. This is fine for tests but "
                "should not happen in production."
            )
            
            # Create a minimal mock call tracker
            class MinimalCallTracker:
                def track_call(self, call_id: str, metadata=None):
                    logger.debug(f"Mock call tracker: tracking call {call_id}")
                
                def get_calls(self):
                    return []
            
            return MinimalCallTracker()
    
    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        try:
            decorator_config = getattr(self.__class__, '_agent_config', {})
            
            # Extract only config-related overrides (not service instances)
            config_keys = {
                'description', 'icon', 'llm_config', 'system_prompt',
                'custom_instructions', 'additional_context', 'examples',
                'enable_planning', 'enable_reflection', 'enable_reasoning', 
                'enable_retrieval', 'max_reflection_attempts', 'knowledge_bases'
            }
            config_overrides = {
                k: v for k, v in self._config_overrides.items() 
                if k in config_keys
            }
            
            config_data = {
                'name': self.name,
                **decorator_config,  # Start with decorator values
                **config_overrides,  # Override with constructor values
            }
            
            # Handle knowledge bases config
            if config_data.get('knowledge_bases'):
                from framework.models.agent_models import KnowledgeConfig  # Local import
                knowledge_bases = []
                for kb in config_data['knowledge_bases']:
                    if isinstance(kb, KnowledgeConfig):
                        # Already a KnowledgeConfig object, just store the name
                        knowledge_bases.append(kb.name)
                    elif isinstance(kb, dict):
                        # Dictionary - create KnowledgeConfig to validate then store name
                        kb_obj = KnowledgeConfig(**kb)
                        knowledge_bases.append(kb_obj.name)
                    elif isinstance(kb, str):
                        # Already a string name
                        knowledge_bases.append(kb)
                    else:
                        # Unexpected type
                        raise ValueError(f"Invalid knowledge base config type: {type(kb)}")
                config_data['knowledge_bases'] = knowledge_bases
            
            # Build capability configuration objects from decorator values
            from framework.models.agent_models import (
                PlanningConfig, ReasoningConfig, ReflectionConfig, RetrievalConfig
            )
            
            # Build planning config if planning is enabled
            if config_data.get('enable_planning', False):
                planning_config_data = {}
                if config_data.get('planning_llm_config'):
                    planning_config_data['llm_config'] = config_data['planning_llm_config']
                if config_data.get('planning_prompt_template'):
                    planning_config_data['prompt_template'] = config_data['planning_prompt_template']
                if config_data.get('planning_max_thought_steps'):
                    planning_config_data['max_thought_steps'] = config_data['planning_max_thought_steps']
                config_data['planning_config'] = PlanningConfig(**planning_config_data)
            
            # Build reasoning config if reasoning is enabled
            if config_data.get('enable_reasoning', False):
                reasoning_config_data = {}
                if config_data.get('reasoning_llm_config'):
                    reasoning_config_data['llm_config'] = config_data['reasoning_llm_config']
                if config_data.get('reasoning_prompt_template'):
                    reasoning_config_data['prompt_template'] = config_data['reasoning_prompt_template']
                config_data['reasoning_config'] = ReasoningConfig(**reasoning_config_data)
            
            # Build reflection config if reflection is enabled
            if config_data.get('enable_reflection', False):
                reflection_config_data = {}
                if config_data.get('reflection_llm_config'):
                    reflection_config_data['llm_config'] = config_data['reflection_llm_config']
                if config_data.get('reflection_prompt_template'):
                    reflection_config_data['prompt_template'] = config_data['reflection_prompt_template']
                if config_data.get('max_reflection_attempts'):
                    reflection_config_data['max_attempts'] = config_data['max_reflection_attempts']
                config_data['reflection_config'] = ReflectionConfig(**reflection_config_data)
            
            # Build retrieval config if retrieval is enabled
            if config_data.get('enable_retrieval', False):
                retrieval_config_data = config_data.get('retrieval_config', {})
                if isinstance(retrieval_config_data, dict):
                    config_data['retrieval_config'] = RetrievalConfig(**retrieval_config_data)
            
            return AgentConfig(**config_data)
        except Exception as e:
            # Provide better error message for configuration issues
            raise RuntimeError(
                f"Failed to build configuration for agent '{self.name}'. "
                f"Error: {e}. "
                f"Available config keys: {list(config_keys)}. "
                f"Provided overrides: {list(self._config_overrides.keys())}"
            ) from e
    
    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        # Check if user provided a custom system prompt
        if self.config.system_prompt:
            return self.config.system_prompt
        
        # Lazy import to avoid circular dependency
        from prompts import get_system_prompt
        
        # Otherwise generate with current tool list
        return get_system_prompt(
            agent_name=self.name,
            tool_manager=self.tool_manager,
            examples=self.config.examples,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context
        )
    
    @property
    def description(self) -> str:
        """Get agent description."""
        return self.config.description
    
    @property
    def icon(self) -> Optional[str]:
        """Get agent icon."""
        return self.config.icon
    
    @property
    def llm_config(self) -> Dict[str, Any]:
        """Get LLM configuration."""
        return self.config.llm_config
    
    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, logs details once."""
        if not self._initialized:
            _ = self.llm_service
            _ = self.tool_manager
            _ = self.call_tracker
            _ = self.config
            
            # Log full initialization
            self._log_initialization()
            self._initialized = True
    
    def _log_initialization(self) -> None:
        """Log agent initialization with essential details only."""
        logger.info(
            f"Agent '{self.name}' ready - {len(self.tool_manager.list_tools())} tools available",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            extra={
                "llm_model": self.llm_config.get("model"),
                "temperature": self.llm_config.get("temperature"),
                "agents_count": len(self.tool_manager.list_agents()),
                "tools_count": len(self.tool_manager.list_tools()),
                "capabilities": {
                    "retrieval": self.config.enable_retrieval,
                    "planning": self.config.enable_planning,
                    "reflection": self.config.enable_reflection,
                    "reasoning": self.config.enable_reasoning,
                }
            }
        )

    # --- Tool Management ---
    def register_tool(self, tool_instance: BaseTool):
        """Registers a tool by delegating to the ToolManager, adding uniqueness check."""
        if not isinstance(tool_instance, BaseTool):
             raise TypeError("Object to register must be an instance of BaseTool.")

        if self.tool_manager.get_tool(tool_instance.name) is not None:
            # Raise ValueError if the tool name already exists for this agent
            raise ValueError(f"Duplicate tool name: Tool '{tool_instance.name}' is already registered for agent '{self.name}'.")

        # If check passes, delegate to ToolManager's registration
        self.tool_manager.register_tool(tool_instance)


    def register_agent(self, agent_instance: 'BaseAgent'):
        """
        Register a sub-agent as a tool.
        
        Sub-agents are full agents that can be called like tools.
        They maintain their own state and can have predefined workflows.
        
        Args:
            agent_instance: The agent to register as a sub-agent
        """
        # Use the existing decorator pattern to create a sub-agent tool
        from framework.tools.decorators import _create_sub_agent_wrapper_factory, _create_sub_agent_schema
        
        # Get the wrapper factory and create the tool wrapper
        wrapper_factory = _create_sub_agent_wrapper_factory()
        sub_agent_func = wrapper_factory(agent_instance, self)
        
        # Create the tool with the wrapper function
        from framework.tools.base_tool import BaseTool
        
        sub_agent_tool = BaseTool(
            func=sub_agent_func,
            name=agent_instance.name,
            description=agent_instance.description or f"Sub-agent: {agent_instance.name}",
            callable_type=ExecutionType.SUB_AGENT,
            args_schema=_create_sub_agent_schema(agent_instance.name, agent_instance.config.__dict__)
        )
        
        # Register it as a tool
        self.register_tool(sub_agent_tool)
        
        logger.info(f"Registered sub-agent '{agent_instance.name}' with agent '{self.name}'")

    def list_tools(self, format: str = "internal") -> List[Any]:
        """List available tools in the specified format."""
        return self.tool_manager.list_tools(format=format)

    def list_agents(self, format: str = "internal") -> List[Any]:
        """List available sub-agents in the specified format."""
        return self.tool_manager.list_agents(format=format)

    # --- Knowledge Base Management ---
    async def register_knowledge_base(
        self, 
        knowledge_base: Union[str]
    ) -> None:
        """
        Register a knowledge base with this agent.
        
        Args:
            knowledge_base: Name of KB in global registry
        """
        # Import here to avoid circular dependency
        from framework.knowledge.registry import KnowledgeBaseRegistry
        
        # Register by name - KB must exist in global registry
        kb = KnowledgeBaseRegistry.get(knowledge_base)
        if not kb:
            raise ValueError(f"Knowledge base '{knowledge_base}' not found in global registry")
        
        if knowledge_base not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(knowledge_base)
            logger.info(f"Registered knowledge base '{knowledge_base}' with agent '{self.name}'")
    
    def list_knowledge_bases(self) -> List[str]:
        """
        List knowledge bases available to this agent.
        
        Returns:
            List of KB names
        """
        from framework.knowledge.registry import KnowledgeBaseRegistry
        
        # If agent has specific KBs registered, return those
        if self._registered_knowledge_bases:
            return self._registered_knowledge_bases
        
        # Otherwise return all global KBs
        all_kbs = KnowledgeBaseRegistry.list_all()
        return [kb.name for kb in all_kbs]
    
    def get_available_knowledge_managers(self) -> List:
        """
        Get available knowledge managers for this agent.
        
        Returns:
            List of KnowledgeManager instances
        """
        from framework.knowledge.registry import KnowledgeBaseRegistry
        
        kb_names = self.list_knowledge_bases()
        managers = []
        for name in kb_names:
            kb = KnowledgeBaseRegistry.get(name)
            if kb and hasattr(kb, 'manager'):
                managers.append(kb.manager)
        return managers

    async def execute_tools(
        self,
        tool_calls: List[Dict[str, Any]],
        conversation_history: List[Dict[str, Any]],
        context: ExecutionContext,
        llm_config_override: Optional[Dict] = None
    ) -> AsyncGenerator[MessageChunk, None]:
        """Execute tools concurrently and stream results in real-time."""
        tool_names = [tc["function"]["name"] for tc in tool_calls]
        logger.info(f"Executing tools: {tool_names}")
        
        # Enrich tool calls with execution context
        enriched_tool_calls = enrich_tool_calls(
            tool_calls=tool_calls,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            agent_call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            execution_level="sub_agent" if context.parent_call_id else "master_agent",
            agent_instance=self
        )
        
        # Add LLM config override to enriched tool calls if provided
        if llm_config_override:
            for tool_call in enriched_tool_calls:
                if "_context" not in tool_call:
                    tool_call["_context"] = {}
                tool_call["_context"]["llm_config_override"] = llm_config_override
        
        # Real-time streaming setup
        chunk_queue = asyncio.Queue()
        final_results = {}
        
        async def stream_handler(chunk):
            """Stream chunks in real-time"""
            await chunk_queue.put(chunk)
        
        # Create ToolExecutor with our stream handler
        tool_executor = ToolExecutor(tool_manager=self.tool_manager, stream_handler=stream_handler)
        
        # Execute each tool and collect results
        async def execute_tool(tool_call):
            """Execute single tool and store result"""
            tc_id = tool_call["id"]
            try:
                result = await tool_executor.execute_tool(
                    tool_name=tool_call["function"]["name"],
                    llm_tool_call_id=tc_id,
                    args_str=tool_call["function"]["arguments"],
                    conversation_id=context.conversation_id,
                    message_id=context.message_id,
                    agent_call_id=context.call_id,
                    agent_root_call_id=context.root_call_id,
                    invoking_agent_name=self.name
                )
                final_results[tc_id] = {"error": result.error.message, "error_type": result.error.type} if result.error else result.result
            except Exception as e:
                logger.error(f"Tool '{tool_call['function']['name']}' failed: {e}", exc_info=True)
                final_results[tc_id] = {"error": f"Tool execution error: {str(e)}", "error_type": type(e).__name__}
        
        # Execute all tools concurrently
        tool_tasks = [asyncio.create_task(execute_tool(tc)) for tc in enriched_tool_calls]
        
        # Monitor for completion
        async def monitor_completion():
            """Wait for all tools to complete and signal done"""
            try:
                await asyncio.gather(*tool_tasks)
            except Exception as e:
                logger.error(f"Error in tool execution monitoring: {e}")
            finally:
                await chunk_queue.put(None)  # Signal completion
        
        completion_task = asyncio.create_task(monitor_completion())
        
        try:
            # Stream chunks in real-time as they arrive
            while True:
                chunk = await chunk_queue.get()
                if chunk is None:
                    break
                yield chunk
                
        finally:
            # Ensure all tasks complete
            await completion_task
            
            # Add tool results to conversation history
            for tc_id, result_data in final_results.items():
                if isinstance(result_data, dict) and "error" in result_data:
                    content_for_history = json.dumps(result_data)
                else:
                    actual_result = result_data.result if hasattr(result_data, 'result') else result_data
                    content_for_history = json.dumps(actual_result) if not isinstance(actual_result, str) else actual_result
                
                conversation_history.append({
                    "role": MessageRole.TOOL,
                    "tool_call_id": tc_id,
                    "content": content_for_history
                })

    def _normalize_history(self, history: List[Union[dict, Any]]) -> List[Dict[str, Any]]:
        """Normalize history to list of dicts, filtering out invalid items."""
        normalized = []
        for item in history:
            try:
                if isinstance(item, dict):
                    normalized.append(item)
                elif hasattr(item, '__dataclass_fields__'):
                    from dataclasses import asdict
                    normalized.append(asdict(item))
                elif hasattr(item, 'model_dump'):
                    normalized.append(item.model_dump(mode='json', exclude_none=True))
                else:
                    logger.warning(f"Skipping unknown history item type: {type(item)} in agent '{self.name}'")
            except Exception as e:
                logger.warning(f"Error normalizing history item: {e}")
                continue
        return normalized

    async def _call(self, tool_name: str, **kwargs) -> AsyncGenerator[MessageChunk, None]:
        """
        Execute a tool directly with streaming (internal method for agent implementations).
        
        Uses the same pattern as run() method - calls execute_tools and yields all chunks.
        
        Args:
            tool_name: Name of the tool to execute
            **kwargs: Arguments to pass to the tool
            
        Yields:
            MessageChunk objects for streaming updates
        """
        # Ensure agent is initialized
        self._ensure_initialized()
        
        # Get the tool to validate it exists
        tool = self.tool_manager.get_tool(tool_name)
        if not tool:
            raise ToolNotFoundError(f"Tool '{tool_name}' not found")
        
        # Ensure we have execution context
        if not self.current_call_id:
            # We're being called outside of a run() context
            # Create temporary context for standalone execution
            self.current_call_id = f"direct_{uuid.uuid4().hex[:8]}"
            self.current_root_call_id = self.current_call_id
            cleanup_context = True
        else:
            cleanup_context = False
        
        try:
            # Create a unique tool call ID
            tool_call_id = f"direct_{tool_name}_{uuid.uuid4().hex[:8]}"
            
            # For sub-agents, ensure message parameter is provided
            is_sub_agent = tool.callable_type == ExecutionType.SUB_AGENT
            if is_sub_agent and 'message' not in kwargs:
                raise ValueError(f"Sub-agent '{tool_name}' requires a 'message' parameter")
            
            # Create OpenAI-format tool call
            from framework.utils.serialization import json_serialize_fallback
            
            # Normalize conversation_history if present
            if 'conversation_history' in kwargs and kwargs['conversation_history']:
                kwargs['conversation_history'] = self._normalize_history(kwargs['conversation_history'])
            
            tool_call = {
                "id": tool_call_id,
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(kwargs, default=json_serialize_fallback)
                }
            }
            
            # Create execution context
            context = ExecutionContext(
                conversation_id=self.current_conversation_id,
                message_id=self.current_message_id,
                call_id=self.current_call_id,
                root_call_id=self.current_root_call_id,
                parent_call_id=self.current_parent_call_id,
                call_type=self.current_call_type,
                call_name=self.name,
                metadata={}
            )
            
            # Use execute_tools - same pattern as run() method
            conversation_history = []
            
            async for chunk in self.execute_tools(
                tool_calls=[tool_call],
                conversation_history=conversation_history,
                context=context
            ):
                yield chunk
                
        except Exception as e:
            logger.error(f"Error calling tool '{tool_name}': {e}", exc_info=True)
            if isinstance(e, ToolNotFoundError):
                raise
            else:
                raise ToolExecutionError(f"Failed to execute tool '{tool_name}': {str(e)}") from e
        finally:
            # Clean up temporary context if we created it
            if cleanup_context:
                self.current_call_id = None
                self.current_root_call_id = None

    # --- Capability Methods ---
    async def plan(self, query: str, conversation_history: Optional[List[Dict]] = None) -> AsyncGenerator[Union[MessageChunk, ToolResponse], None]:
        """Execute planning capability with streaming."""
        async for chunk in self._call(
            "planning",
            query=query,
            conversation_history=conversation_history or [],
            agent_name=self.name
        ):
            yield chunk
    
    async def reason(self, query: str, conversation_history: Optional[List[Dict]] = None) -> AsyncGenerator[Union[MessageChunk, ToolResponse], None]:
        """Execute reasoning capability with streaming."""
        async for chunk in self._call(
            "reasoning",
            query=query,
            conversation_history=conversation_history or [],
            agent_name=self.name
        ):
            yield chunk
    
    async def reflect(self, response: str, original_query: str = None, conversation_history: Optional[List[Dict]] = None) -> AsyncGenerator[Union[MessageChunk, ToolResponse], None]:
        """Execute reflection capability with streaming."""
        async for chunk in self._call(
            "reflection",
            response=response,
            original_query=original_query,
            conversation_history=conversation_history or [],
            agent_name=self.name
        ):
            yield chunk
    
    async def retrieve(self, query: str, conversation_history: Optional[List[Dict]] = None) -> AsyncGenerator[Union[MessageChunk, ToolResponse], None]:
        """Execute search/retrieval capability with streaming."""
        async for chunk in self._call(
            "retrieval",
            query=query,
            conversation_history=conversation_history or [],
            agent_name=self.name
        ):
            yield chunk
    
    # --- Core Agent Logic ---
    async def run(
        self,
        message: str,
        conversation_id: str,
        message_id: str,
        history: Optional[List[Dict]] = None,
        parent_call_id: Optional[str] = None,
        call_id: Optional[str] = None,  # Allow external specification of call_id
        **kwargs
    ) -> AsyncGenerator[MessageChunk, None]:
        """
        Main agent execution method with full conversation loop.
        
        Handles the complete agent conversation flow including:
        - Automatic retrieval (if enabled)
        - Automatic planning (if enabled) 
        - LLM conversation with tool execution
        - Automatic reasoning (if enabled)
        - Automatic reflection (if enabled)
        
        Args:
            message: The user's message
            conversation_id: ID of the conversation
            message_id: ID of the message
            history: Conversation history
            parent_call_id: Parent call ID for sub-agents
            **kwargs: Additional arguments (model_override, temperature_override, etc.)
        
        Yields:
            MessageChunk objects for streaming updates
        """
        # Ensure agent is initialized
        self._ensure_initialized()
        
        # Set execution context - use provided call_id or generate one
        if not call_id:
            call_id = f"agent_{uuid.uuid4().hex[:8]}"
        self.current_call_id = call_id
        self.current_parent_call_id = parent_call_id
        self.current_root_call_id = parent_call_id or call_id
        self.current_call_type = ExecutionType.SUB_AGENT if parent_call_id else ExecutionType.AGENT
        self.current_conversation_id = conversation_id
        self.current_message_id = message_id
        
        # Create execution context
        context = ExecutionContext(
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
            root_call_id=self.current_root_call_id,
            parent_call_id=parent_call_id,
            call_type=self.current_call_type,
            call_name=self.name,
            metadata={}
        )
        
        # Extract configuration from kwargs - fail fast on missing required config
        enable_retrieval = kwargs.get('enable_retrieval_override', self.config.enable_retrieval)
        enable_planning = kwargs.get('enable_planning_override', self.config.enable_planning)
        enable_reasoning = kwargs.get('enable_reasoning_override', self.config.enable_reasoning)
        enable_reflection = kwargs.get('enable_reflection_override', self.config.enable_reflection)
        model_override = kwargs.get('model_override')
        temperature_override = kwargs.get('temperature_override')
        
        # Initialize conversation history
        conversation_history = history.copy() if history else []
        conversation_history.append({"role": MessageRole.USER, "content": message})
        
        # Track start time for duration calculation
        start_time = datetime.utcnow()
        
        # Emit stream start - check if this is a sub-agent call
        is_sub_agent = parent_call_id is not None
        display_config = {
            "type": "sub_agent_container" if is_sub_agent else "agent",
            "title": self.name,
            "icon": self.icon,
            "show_in_timeline": True,
            "expandable": is_sub_agent,  # Sub-agents should be expandable
            "start_expanded": False  # Start collapsed by default
        }
        
        yield create_message_chunk(
            context=context,
            stage=ChunkStage.START,
            state=ChunkState.ACTIVE,
            content=None,
            display_config=display_config
        )
        
        try:
            # Define internal capability tools to prevent infinite reasoning loops
            INTERNAL_CAPABILITY_TOOLS = {"retrieval", "planning", "reasoning", "reflection"}
            
            # Initialize reflection counter for the entire message (not per-turn!)
            total_reflection_attempts = 0
            max_reflection_attempts = kwargs.get('max_reflection_attempts', DEFAULT_MAX_REFLECTION_ATTEMPTS)
            last_final_response = ""
            
            # 1. CAPABILITY TOOLS PHASE (if enabled) - Run as standard tool calls
            capability_tool_calls = []
            
            # Add retrieval tool call if enabled and knowledge bases available
            available_kbs = self.list_knowledge_bases()
            if enable_retrieval and available_kbs:
                capability_tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": "retrieval",
                        "arguments": json.dumps({
                            "query": message,
                            "conversation_history": self._normalize_history(conversation_history[-10:]),  # Last 10 messages
                            "agent_name": self.name
                        })
                    }
                })
            
            # Add planning tool call if enabled
            if enable_planning:
                capability_tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": "planning",
                        "arguments": json.dumps({
                            "query": message,
                            "conversation_history": self._normalize_history(conversation_history[-10:]),  # Last 10 messages
                            "agent_name": self.name
                        })
                    }
                })
            
            # Execute capability tools if any
            planning_result = None
            if capability_tool_calls:
                # Add assistant message with tool calls to conversation history
                conversation_history.append({
                    "role": MessageRole.ASSISTANT,
                    "content": "",
                    "tool_calls": capability_tool_calls
                })
                
                # Execute capability tools
                async for tool_chunk in self.execute_tools(
                    tool_calls=capability_tool_calls,
                    conversation_history=conversation_history,
                    context=context,
                    llm_config_override={
                        "model": model_override,
                        "temperature": temperature_override
                    } if model_override or temperature_override else None
                ):
                    yield tool_chunk
                
                # Check if planning returned a direct answer
                if enable_planning:
                    # Extract planning result from conversation history
                    normalized_history = self._normalize_history(conversation_history)
                    for message_item in reversed(normalized_history):
                        if (message_item.get("role") == "tool" and 
                            message_item.get("name") == "planning"):
                            try:
                                planning_content = message_item.get("content", "")
                                if isinstance(planning_content, str):
                                    planning_result = json.loads(planning_content)
                                else:
                                    planning_result = planning_content
                                break
                            except (json.JSONDecodeError, TypeError):
                                continue
                
                # Check if planning provides direct answer - skip LLM turn
                if (planning_result and 
                    planning_result.get("requires_plan") is False and 
                    planning_result.get("answer")):
                    
                    logger.info("Planning provided direct answer, streaming response")
                    
                    # Stream the planning answer character by character
                    answer = planning_result["answer"]
                    for char in answer:
                        yield create_message_chunk(
                            context=context,
                            stage=ChunkStage.RESULT,
                            state=ChunkState.ACTIVE,
                            content={"content": char},
                            display_config={
                                "type": "text",
                                "show_in_timeline": True,
                                "show_header": False
                            }
                        )
                    
                    # Add planning answer to conversation history
                    conversation_history.append({
                        "role": MessageRole.ASSISTANT,
                        "content": answer
                    })
                    
                    # Run reflection on planning answer if enabled
                    if enable_reflection:
                        logger.info("Starting reflection phase on planning answer")
                        reflection_tool_calls = [{
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "type": "function",
                            "function": {
                                "name": "reflection",
                                "arguments": json.dumps({
                                    "response": answer,
                                    "original_query": message,
                                    "conversation_history": self._normalize_history(conversation_history[-10:]),
                                    "agent_name": self.name
                                })
                            }
                        }]
                        
                        # Add assistant message with reflection tool call
                        conversation_history.append({
                            "role": MessageRole.ASSISTANT,
                            "content": "",
                            "tool_calls": reflection_tool_calls
                        })
                        
                        # Execute reflection tool
                        async for tool_chunk in self.execute_tools(
                            tool_calls=reflection_tool_calls,
                            conversation_history=conversation_history,
                            context=context
                        ):
                            yield tool_chunk
                    
                    # Skip LLM turn entirely
                    return
            
            # 2. MAIN CONVERSATION LOOP
            llm_turn = 1
            max_turns = kwargs.get('max_turns', DEFAULT_MAX_TURNS)
            
            while llm_turn <= max_turns:
                logger.info(f"LLM Turn {llm_turn}/{max_turns} for agent '{self.name}'")
                
                # Process LLM turn with streaming
                llm_result = None
                async for chunk in self._process_llm_turn(
                    messages=conversation_history,
                    context=context,
                    llm_turn=llm_turn,
                    model_override=model_override,
                    temperature_override=temperature_override
                ):
                    # Check if this is the final result
                    if isinstance(chunk, dict) and chunk.get("_is_final_result"):
                        llm_result = chunk
                    else:
                        # It's a streaming chunk, yield it
                        yield chunk
                
                if not llm_result:
                    logger.warning(f"No result from LLM turn {llm_turn}")
                    break
                
                assistant_content = llm_result.get("content", "")
                tool_calls = llm_result.get("tool_calls", [])
                
                # Scenario 1: LLM requests tool calls
                if tool_calls:
                    logger.info(f"Processing {len(tool_calls)} tool calls")
                    
                    # Add assistant message with tool calls to history
                    assistant_message = {
                        "role": MessageRole.ASSISTANT,
                        "content": assistant_content,
                        "tool_calls": tool_calls
                    }
                    conversation_history.append(assistant_message)
                    
                    # Execute tools with streaming
                    async for tool_chunk in self.execute_tools(
                        tool_calls=tool_calls,
                        conversation_history=conversation_history,
                        context=context,
                        llm_config_override={
                            "model": model_override,
                            "temperature": temperature_override
                        } if model_override or temperature_override else None
                    ):
                        yield tool_chunk
                    
                    # Post-tool reasoning (if enabled) - Only run after external tools
                    external_tools = [tc for tc in tool_calls if tc["function"]["name"] not in INTERNAL_CAPABILITY_TOOLS]
                    if enable_reasoning and external_tools:
                        logger.info(f"Starting reasoning phase after external tools")
                        reasoning_tool_calls = [{
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "type": "function",
                            "function": {
                                "name": "reasoning",
                                "arguments": json.dumps({
                                    "query": message,
                                    "conversation_history": self._normalize_history(conversation_history[-10:]),  # Last 10 messages
                                    "agent_name": self.name
                                })
                            }
                        }]
                        
                        # Add assistant message with reasoning tool call
                        conversation_history.append({
                            "role": MessageRole.ASSISTANT,
                            "content": "",
                            "tool_calls": reasoning_tool_calls
                        })
                        
                        # Execute reasoning tool
                        async for tool_chunk in self.execute_tools(
                            tool_calls=reasoning_tool_calls,
                            conversation_history=conversation_history,
                            context=context
                        ):
                            yield tool_chunk
                    
                    # Continue to next turn
                    llm_turn += 1
                    continue
                
                # Scenario 2: Direct response (no tool calls) - this is an _is_final_response
                logger.info(f"LLM provided direct response (is_final_response)")
                
                # Store as potential final response
                if assistant_content:
                    last_final_response = assistant_content
                
                # Add assistant response to history
                if assistant_content:
                    conversation_history.append({
                        "role": MessageRole.ASSISTANT,
                        "content": assistant_content
                    })
                
                # Reflection phase (if enabled) - only on _is_final_response
                reflection_passed = True
                if enable_reflection and assistant_content:
                    # Check if we've already hit max reflection attempts across the entire message
                    if total_reflection_attempts >= max_reflection_attempts:
                        logger.warning(f"Max reflection attempts ({max_reflection_attempts}) already reached for this message, skipping reflection")
                        break
                    
                    logger.info(f"Starting reflection phase on final response (total attempts so far: {total_reflection_attempts}/{max_reflection_attempts})")
                    reflection_tool_calls = [{
                        "id": f"call_{uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {
                            "name": "reflection",
                            "arguments": json.dumps({
                                "response": assistant_content,
                                "original_query": message,
                                "conversation_history": self._normalize_history(conversation_history[-10:]),  # Last 10 messages
                                "agent_name": self.name
                            })
                        }
                    }]
                    
                    # Add assistant message with reflection tool call
                    conversation_history.append({
                        "role": MessageRole.ASSISTANT,
                        "content": "",
                        "tool_calls": reflection_tool_calls
                    })
                    
                    # Execute reflection tool
                    reflection_result = None
                    async for tool_chunk in self.execute_tools(
                        tool_calls=reflection_tool_calls,
                        conversation_history=conversation_history,
                        context=context
                    ):
                        yield tool_chunk
                    
                    # Extract reflection result from conversation history
                    normalized_history = self._normalize_history(conversation_history)
                    for message_item in reversed(normalized_history):
                        if (message_item.get("role") == "tool" and 
                            message_item.get("name") == "reflection"):
                            try:
                                reflection_content = message_item.get("content", "")
                                if isinstance(reflection_content, str):
                                    reflection_result = json.loads(reflection_content)
                                else:
                                    reflection_result = reflection_content
                                break
                            except (json.JSONDecodeError, TypeError):
                                continue
                    
                    if reflection_result:
                        reflection_passed = reflection_result.get('adequate', True)
                        
                        if not reflection_passed:
                            # Increment total attempts counter
                            total_reflection_attempts += 1
                            
                            # Add critique to conversation if reflection failed
                            if reflection_result.get('critique'):
                                conversation_history.append({
                                    "role": MessageRole.SYSTEM,
                                    "content": f"[Reflection]: {reflection_result['critique']}"
                                })
                
                # If reflection passed or was disabled, we're done
                if reflection_passed:
                    break
                
                # Check if we've exceeded max reflection attempts
                if total_reflection_attempts >= max_reflection_attempts:
                    logger.warning(f"Max reflection attempts ({max_reflection_attempts}) reached, proceeding with current response")
                    break
                
                # Otherwise continue for another attempt
                llm_turn += 1
                total_reflection_attempts += 1
                
                yield create_message_chunk(
                    context=context,
                    stage=ChunkStage.RESULT,
                    state=ChunkState.ACTIVE,
                    status=ChunkStatus.NEUTRAL,
                    content={
                        "content": "Response was deemed inadequate. Generating improved response..."
                    },
                    display_config={
                        "type": "text"
                    }
                )
            
        except Exception as e:
            logger.error(f"Error in agent run: {e}", exc_info=True)
            yield create_error_chunk(
                context=context,
                error_message=f"Agent execution failed: {str(e)}",
                error_type="AgentExecutionError"
            )
        
        finally:
            # Emit stream end with final response metadata
            final_response = last_final_response or ""
            
            # Fallback: extract from conversation history if no tracked response
            if not final_response and conversation_history:
                normalized_history = self._normalize_history(conversation_history)
                for msg in reversed(normalized_history):
                    if msg.get("role") == "assistant" and msg.get("content"):
                        final_response = msg["content"]
                        break
            
            # Calculate duration
            duration_ms = int((datetime.utcnow() - start_time).total_seconds() * 1000)
            
            yield create_message_chunk(
                context=context,
                stage=ChunkStage.END,
                state=ChunkState.COMPLETE,
                status=ChunkStatus.SUCCESS,
                content={
                    "_is_final_response": True,
                    "final_response": final_response
                },
                display_config={
                    "type": "system",
                    "show_in_timeline": False,  # Always hidden
                    "duration_ms": duration_ms
                }
            )
    
    def _format_retrieval_results(self, documents: List[Dict]) -> str:
        """Format retrieval results for inclusion in conversation."""
        if not documents:
            return ""
        
        return "\n\n".join(
            f"{i}. [Source: {doc.get('source', 'Unknown')}, Relevance: {doc.get('score', 0.0):.2f}]\n{doc.get('content', '')}"
            for i, doc in enumerate(documents[:5], 1)  # Limit to top 5 results
        )
    
    def _format_plan_message(self, planning_result: Dict) -> str:
        """Format planning result into a message for conversation history."""
        thoughts = planning_result.get('thoughts', '')
        steps = planning_result.get('plan_steps', [])
        
        if not steps:
            return ""
        
        parts = []
        if thoughts:
            parts.append(f"Based on my analysis: {thoughts}")
        
        parts.append("I'll proceed with the following plan:")
        parts.extend(f"{i}. {step}" for i, step in enumerate(steps, 1))
        
        return "\n".join(parts)
    
    def _format_reasoning_result(self, reasoning_result: Dict) -> str:
        """Format reasoning result into a message for conversation history."""
        parts = []
        
        # Add reasoning steps
        if reasoning_steps := reasoning_result.get('reasoning_steps', []):
            parts.append("My step-by-step analysis:")
            parts.extend(f"{i}. {step}" for i, step in enumerate(reasoning_steps, 1))
        
        # Add key insights
        if key_insights := reasoning_result.get('key_insights', []):
            parts.append("\nKey insights:")
            parts.extend(f"- {insight}" for insight in key_insights)
        
        # Add conclusions
        if conclusions := reasoning_result.get('conclusions', ''):
            parts.append(f"\nConclusion: {conclusions}")
        
        return "\n".join(parts) if parts else ""

    async def _process_llm_turn(
        self,
        messages: List[Dict],
        context: ExecutionContext,
        llm_turn: int,
        model_override: Optional[str] = None,
        temperature_override: Optional[float] = None
    ) -> AsyncGenerator[Union[MessageChunk, Dict], None]:
        """Process a single LLM turn with streaming - always streams tokens internally."""
        try:
            # Convert messages to OpenAI format
            openai_messages = convert_to_openai_messages(messages)
            
            # Get LLM config with overrides
            llm_config = self.llm_config.copy()
            if model_override:
                llm_config['model'] = model_override
            if temperature_override is not None:
                llm_config['temperature'] = temperature_override
                
            # Get tools for this turn
            tools = self.list_tools(format="openai")
            
            # Always use streaming internally for consistent behavior
            logger.debug(f"Using streaming LLM call for turn {llm_turn}")
            
            # Use create_chat_completion with streaming for real-time token streaming
            stream_generator = await self.llm_service.create_chat_completion(
                messages=openai_messages,
                model=llm_config["model"],
                temperature=llm_config["temperature"],
                stream=True,
                tools=tools if tools else None,
                tool_choice="auto" if tools else "none",
                response_format=None
            )
            
            # Process streaming chunks and emit them IMMEDIATELY
            content_buffer = ""
            tool_calls_buffer = {}
            finish_reason = None
            
            async for chunk in stream_generator:
                if not chunk.choices:
                    continue
                    
                choice = chunk.choices[0]
                delta = choice.delta
                
                # Handle content streaming
                if delta.content:
                    content_buffer += delta.content
                    
                    # Always show streaming chunks in timeline so UI can progressively render
                    show_in_timeline = True
                    
                    # Create streaming content chunk with timestamp at creation
                    content_chunk = create_message_chunk(
                        context=context,
                        stage=ChunkStage.RESULT,
                        state=ChunkState.ACTIVE,
                        content=delta.content,  # Stream tokens directly, not wrapped in object
                        display_config={
                            "type": "text",
                            "show_in_timeline": show_in_timeline,
                            "show_header": True  # Show header only on first result chunk for sub-agents
                        }
                    )
                    
                    yield content_chunk
                
                # Handle tool calls streaming
                if delta.tool_calls:
                    self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)
                
                # Handle finish reason
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
                    break
            
            # Convert tool calls buffer to list
            tool_calls = list(tool_calls_buffer.values()) if tool_calls_buffer else []
            
            if tool_calls:
                tool_details = [f"{tc['function']['name']}({tc['function']['arguments'][:100]}{'...' if len(tc['function']['arguments']) > 100 else ''})" for tc in tool_calls]
                logger.info(f"LLM requested tools (streaming): {tool_details}")
            elif content_buffer:
                logger.info(f"LLM response (streaming): {content_buffer[:100]}{'...' if len(content_buffer) > 100 else ''}")
            
            # Yield final result for conversation logic
            yield {
                "content": content_buffer,
                "tool_calls": tool_calls,  # OpenAI format directly
                "finish_reason": finish_reason,
                "_is_final_result": True  # Flag to identify the result vs streaming chunks
            }
            
        except Exception as e:
            logger.error(f"Error processing LLM turn {llm_turn}: {e}", exc_info=True)
            # Yield error result
            yield {
                "content": "",
                "tool_calls": [],  # Should be empty list, not empty dict
                "finish_reason": "error",
                "_is_final_result": True,
                "error": str(e)
            }

    def _process_tool_call_deltas(self, tool_call_deltas, tool_calls_buffer: Dict[str, Dict]) -> None:
        """
        Process tool call deltas from OpenAI streaming response.
        
        Args:
            tool_call_deltas: List of tool call delta objects from OpenAI
            tool_calls_buffer: Dictionary to accumulate complete tool calls
        """
        if not tool_call_deltas:
            return
            
        for delta in tool_call_deltas:
            try:
                # Handle deltas with null IDs by appending to the last tool call
                if not delta.id and delta.function and delta.function.arguments and tool_calls_buffer:
                    last_id = list(tool_calls_buffer.keys())[-1]
                    tool_calls_buffer[last_id]["function"]["arguments"] += delta.function.arguments
                    continue
                
                # Initialize or update tool call entry
                if delta.id not in tool_calls_buffer:
                    tool_calls_buffer[delta.id] = {
                        "id": delta.id,
                        "type": "function",
                        "function": {
                            "name": "",
                            "arguments": ""
                        }
                    }
                
                # Update function details
                if delta.function:
                    if delta.function.name:
                        tool_calls_buffer[delta.id]["function"]["name"] += delta.function.name
                    if delta.function.arguments:
                        tool_calls_buffer[delta.id]["function"]["arguments"] += delta.function.arguments
                        
            except Exception as e:
                logger.warning(f"Error processing tool call delta: {e}. Skipping delta.")
                continue
        
        # Remove only invalid tool calls (missing function name)
        invalid_ids = [
            tc_id for tc_id, tc_data in tool_calls_buffer.items()
            if not tc_data.get("function", {}).get("name")
        ]
        for tc_id in invalid_ids:
            logger.warning(f"Tool call {tc_id} missing function name. Removing from buffer.")
            del tool_calls_buffer[tc_id]


