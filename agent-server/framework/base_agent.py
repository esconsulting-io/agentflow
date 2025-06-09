"""
This module defines the BaseAgent class, the foundational building block for
all autonomous agents within the framework. It orchestrates core agent behaviors
including initialization, tool management, and agent interaction.

The BaseAgent uses capability mixins for planning, thinking, and reflection,
and delegates orchestration to the conversation manager for simplicity.
"""

import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any, TypedDict, Optional, Dict, List, Union, Callable, Tuple, Awaitable
from functools import cached_property
from datetime import datetime
# import asyncio

# Import prompts
from prompts import (
    get_system_prompt, 
)

# Use direct import from the top-level package ('agent-server')
from error_handling import ToolRetryFailedError
from .base_tool import BaseTool
from .call_tracker import CallTracker
from .conversation.tool_executor import ToolExecutor

# Framework imports
from .enhanced_logger import LogEventType, get_logger
from .llm_service import LLMService
from .models import (
    AgentConfig,
    ChunkType, 
    create_error_chunk, 
    MessageRole, 
    ExecutionLevel,
    HistoryMessage,
    PlanningConfig,
    ReflectionConfig,
    ThinkingConfig,
    ToolResponse,
    LLMCallType,
    LLMCallParams,
    PlanningOutcome,
    ReflectionOutcome,
    ThinkingOutcome,
    CallResult,
    StreamChunk
)
from .tool_manager import ToolManager
from .services import ServiceRegistry

# Import capability mixins
from .planning import PlanningMixin
from .thinking import ThinkingMixin
from .reflection import ReflectionMixin

# --- Knowledge Base Imports ---
from .knowledge.base import Document
from .knowledge.manager import KnowledgeManager
from .knowledge.sources.file import FileKnowledgeSource
from .knowledge.embedders.sentence_transformer import SentenceTransformerEmbedder
from .knowledge.vectordb.faiss_db import FaissVectorDB

# Get the enhanced logger
logger = get_logger()

class OpenAIToolDefinition(TypedDict, total=False):
    type: str
    function: Dict[str, Any]


class BaseAgent(PlanningMixin, ThinkingMixin, ReflectionMixin):
    """
    Base class for modular agents with planning, thinking, and reflection capabilities.
    Uses capability mixins for clean separation of concerns and delegates orchestration
    to the conversation manager for simplicity.
    
    Inherits capabilities from:
    - PlanningMixin: provides plan() method and planning functionality
    - ThinkingMixin: provides think() method and thinking functionality  
    - ReflectionMixin: provides reflect() method and reflection functionality
    """

    # Configuration constants
    MAX_TURNS = 10  # Maximum LLM turns per conversation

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
        self._knowledge_initialized = False
        
        # Initialize callback attributes
        self.on_tool_start: Optional[Callable] = None
        self.on_tool_end: Optional[Callable] = None
        
        # Knowledge base managers
        self.knowledge_managers: Dict[str, KnowledgeManager] = {}
        
        # === ZERO MIDDLEWARE STREAMING SUPPORT ===
        self._stream_handler: Optional[Callable[[StreamChunk], Awaitable[None]]] = None
        self._sequence_counter = 0
        
        # === Current Run Context IDs (set at the start of each run) ===
        self.current_call_id: Optional[str] = None
        self.current_parent_call_id: Optional[str] = None
        self.current_root_call_id: Optional[str] = None
        self.current_execution_level: Optional[ExecutionLevel] = None
        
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
        
        # Get from registry
        try:
            return ServiceRegistry.get('call_tracker', CallTracker)
        except ValueError as e:
            raise RuntimeError(
                f"Call tracker not available for agent '{self.name}'. "
                "Ensure services are initialized before creating agents."
            ) from e
    
    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        decorator_config = getattr(self.__class__, '_agent_config', {})
        
        # Extract only config-related overrides (not service instances)
        config_keys = {
            'description', 'icon', 'llm_config', 'system_prompt',
            'custom_instructions', 'additional_context', 'examples',
            'enable_planning', 'planning_config', 'planning_llm_config',
            'enable_self_reflection', 'reflection_config', 'reflection_llm_config',
            'enable_thinking', 'thinking_config', 'thinking_llm_config',
            'max_reflection_attempts', 'knowledge_bases'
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
        
        # Handle reflection config if enabled  
        if config_data.get('enable_self_reflection'):
            if 'reflection_config' not in config_data:
                reflection_config_kwargs = {}
                
                # Add LLM config if provided
                if config_data.get('reflection_llm_config'):
                    reflection_config_kwargs['llm_config'] = config_data['reflection_llm_config']
                
                # Add max_reflection_attempts if provided
                if config_data.get('max_reflection_attempts') is not None:
                    reflection_config_kwargs['max_reflection_attempts'] = config_data['max_reflection_attempts']
                
                # Create reflection config with decorator settings
                config_data['reflection_config'] = ReflectionConfig(**reflection_config_kwargs)
        
        # Handle thinking config if enabled
        if config_data.get('enable_thinking'):
            if 'thinking_config' not in config_data:
                if config_data.get('thinking_llm_config'):
                    # Build from decorator settings
                    config_data['thinking_config'] = ThinkingConfig(
                        llm_config=config_data['thinking_llm_config']
                    )
                else:
                    # Create default thinking config
                    config_data['thinking_config'] = ThinkingConfig()
        
        # Handle planning config if enabled
        if config_data.get('enable_planning'):
            if 'planning_config' not in config_data:
                if config_data.get('planning_llm_config'):
                    # Build from decorator settings
                    config_data['planning_config'] = PlanningConfig(
                        llm_config=config_data['planning_llm_config']
                    )
                else:
                    # Create default planning config
                    config_data['planning_config'] = PlanningConfig()
        
        # Handle knowledge bases config
        if config_data.get('knowledge_bases'):
            from .models import KnowledgeConfig  # Local import
            config_data['knowledge_bases'] = [
                KnowledgeConfig(**kb) for kb in config_data['knowledge_bases']
            ]
        
        return AgentConfig(**config_data)
    
    @cached_property
    def system_prompt(self) -> str:
        """Generate system prompt when needed, with current tools."""
        # If explicitly set in config, use that
        if self.config.system_prompt:
            return self.config.system_prompt
        
        # Otherwise generate with current tool list
        return get_system_prompt(
            agent_name=self.name,
            tool_manager=self.tool_manager,  # Will have current tools registered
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
    
    async def _ensure_knowledge_initialized(self) -> None:
        """Asynchronously initializes knowledge bases if not already done."""
        if self._knowledge_initialized:
            return
        
        logger.info("--- Starting Knowledge Base Initialization ---")
        if self.config.knowledge_bases:
            logger.info(f"Found {len(self.config.knowledge_bases)} knowledge base(s) to configure.")
            for kb_config in self.config.knowledge_bases:
                logger.info(f"Setting up knowledge base: '{kb_config.name}'")
                manager = KnowledgeManager(config=kb_config)
                
                logger.info(f"Building/loading index for '{kb_config.name}'...")
                await manager.build_or_load()
                logger.info(f"Index for '{kb_config.name}' ready.")

                self.knowledge_managers[kb_config.name] = manager
            
            if self.knowledge_managers:
                logger.info("Registering dynamic knowledge tools...")
                self._register_knowledge_search_tool()
                logger.info("Dynamic knowledge tools registered.")
        
        self._knowledge_initialized = True
        logger.info("--- Knowledge Base Initialization Complete ---")
    
    def _log_initialization(self) -> None:
        """Log agent initialization with essential details only."""
        logger.info(
            f"Agent '{self.name}' ready - {len(self.tool_manager.list_tools())} tools available",
            event=LogEventType.SYSTEM_INFO,
            agent=self.name,
            extra={
                "llm_model": self.llm_config.get("model"),
                "tools_count": len(self.tool_manager.list_tools()),
                "knowledge_bases": list(self.knowledge_managers.keys()),
                "capabilities": {
                    "planning": self.config.enable_planning,
                    "reflection": self.config.enable_self_reflection,
                    "thinking": self.config.enable_thinking
                }
            }
        )

    # --- Tool Management (Delegated) ---
    def register_tool(self, tool_instance: BaseTool):
        """Registers a tool by delegating to the ToolManager, adding uniqueness check."""
        if not isinstance(tool_instance, BaseTool):
             raise TypeError("Object to register must be an instance of BaseTool.")

        if self.tool_manager.get_tool(tool_instance.name) is not None:
            # Raise ValueError if the tool name already exists for this agent
            raise ValueError(f"Duplicate tool name: Tool '{tool_instance.name}' is already registered for agent '{self.name}'.")

        # If check passes, delegate to ToolManager's registration
        self.tool_manager.register_tool(tool_instance)

    def list_tools(self, format: str = "openai") -> Union[List[str], List[OpenAIToolDefinition]]:
        """List available tools in the specified format."""
        return self.tool_manager.list_tools(format=format)
    
    def _register_knowledge_search_tool(self):
        """Register the dynamic knowledge_search tool for this agent."""
        from pydantic import Field
        
        async def knowledge_search(query: str, knowledge_base_name: Optional[str] = None) -> str:
            """Search configured knowledge bases for relevant information."""
            all_docs = []
            managers_to_search = []
            
            if knowledge_base_name:
                manager = self.knowledge_managers.get(knowledge_base_name)
                if manager:
                    managers_to_search.append(manager)
                else:
                    return f"Error: Knowledge base '{knowledge_base_name}' not found."
            else:
                managers_to_search = list(self.knowledge_managers.values())
            
            # Create a dummy context for the tool call
            tool_context = {
                "conversation_id": self.current_call_id,  # Use agent call ID as a stand-in
                "message_id": str(uuid.uuid4()),
                "agent_name": self.name,
                "execution_level": ExecutionLevel.STANDARD_TOOL,
                "call_id": str(uuid.uuid4()),
                "root_call_id": self.current_root_call_id
            }

            for manager in managers_to_search:
                docs = await self._consume_search_generator(
                    manager.search(query, agent_chunk_context=tool_context)
                )
                if docs:
                    all_docs.extend(docs)
            
            if not all_docs:
                return "No relevant information found in the knowledge base."
            
            return "\n\n".join([
                f"Source: {doc.metadata.get('source_file', 'N/A')}\nContent: {doc.content}" 
                for doc in all_docs
            ])

        from .decorators import ToolRegistrationBuilder
        builder = ToolRegistrationBuilder(knowledge_search)
        builder.with_name("knowledge_search").with_description(
            "Searches configured knowledge bases for relevant information."
        )
        registration = builder.build()
        tool_instance = BaseTool(
            name=registration['name'], 
            description=registration['description'], 
            func=registration['func'], 
            args_schema=registration['args_schema']
        )
        self.register_tool(tool_instance)
        logger.info(f"Dynamically registered 'knowledge_search' tool for agent '{self.name}'.")

    async def _consume_search_generator(self, generator: AsyncGenerator) -> List[Document]:
        """Consume search generator and collect documents while emitting chunks."""
        final_result = []
        async for item in generator:
            if isinstance(item, StreamChunk):
                await self._emit_chunk(item)
            elif isinstance(item, list):
                final_result = item
        return final_result
    
    # --- Core Agent Logic ---
    async def run(
        self,
        message: str,
        conversation_id: str,
        message_id: str,
        history: Optional[List[Dict]] = None,
        stream: bool = True,
        parent_call_id: Optional[str] = None,  # Only for sub-agents
    ) -> AsyncGenerator[StreamChunk, None]:
        """Main run method - simple parameter passing, no context object"""
        
        # Ensure fully initialized before running
        self._ensure_initialized()
        await self._ensure_knowledge_initialized()
        
        # Generate fresh call_id for this agent run
        run_call_id = str(uuid.uuid4())
        
        # Determine execution level and root_call_id
        if parent_call_id:
            run_execution_level = ExecutionLevel.SUB_AGENT
            # For a sub-agent, its parent_call_id is the call_id of the agent that invoked it (passed as parent_call_id to this run method).
            # The root_call_id needs to be traced back. If the parent is the master, parent_call_id is the root.
            # This logic might need refinement if deeply nested agents need to pass root_call_id explicitly.
            # For now, assume parent_call_id acts as root_call_id if it's the master agent's call_id.
            # This is simplified; a robust solution would pass root_call_id down.
            # For now, let's assume the design doc's self._run_conversation receives root_call_id.
            # The design doc for BaseAgent.run indicates:
            # root_call_id = parent_call_id if parent_call_id else call_id
            # This implies sub-agent's parent_call_id might not be the true root if deeply nested.
            # For simplicity, we'll assume _run_conversation gets the correct root_call_id passed in.
            # The current _run_conversation signature expects root_call_id.
            # The design's run method example directly computes root_call_id
            run_root_call_id = parent_call_id # This is potentially incorrect for deep nesting.
                                            # A proper root_call_id should be passed down or determined more robustly.
                                            # Let's assume for now, if a sub-agent, it gets its root from its parent context.
                                            # If this run method is for a Master, its parent_call_id is None.
        else:
            run_execution_level = ExecutionLevel.MASTER_AGENT  
            run_root_call_id = run_call_id  # Master agent is its own root
        
        # Set current run context
        self.current_call_id = run_call_id
        self.current_parent_call_id = parent_call_id # This is the ID of the agent/sub-agent that called this agent
        self.current_root_call_id = run_root_call_id
        self.current_execution_level = run_execution_level
        self._sequence_counter = 0 # Reset for this run
        
        logger.info(f"Processing: '{message[:150]}{'...' if len(message) > 150 else ''}')")
        logger.debug(f"Agent '{self.name}' run context: parent_call_id={parent_call_id}, execution_level={run_execution_level}, call_id={run_call_id}")

        # For a sub-agent, its root_call_id should ideally be passed by its caller.
        # If parent_call_id is present, but root_call_id is NOT explicitly passed to a sub-agent's run,
        # this basic logic will not correctly identify the true master agent's root_call_id in deep nesting.
        # The _run_conversation signature in the design includes root_call_id, so we'll assume it's passed correctly there.
        # For this top-level `run` method, the root_call_id calculation is as above.

        async for chunk in self._run_conversation(
            message=message,
            history=history or [],
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=self.current_call_id,    # This agent's current run ID
            parent_call_id=self.current_parent_call_id, # The ID of the entity that invoked this agent
            root_call_id=self.current_root_call_id, # The ultimate root call_id for this interaction tree
            execution_level=self.current_execution_level
        ):
            # _emit_chunk will use self.current_... if chunk fields are not set
            # and will enrich with sequence numbers, timestamp, etc.
            await self._emit_chunk(chunk) 
            
            # Only yield chunks if no stream handler is set (master agent)
            # Sub-agents send chunks through stream handler to avoid duplication
            # BUT they still need to yield for tool executor to collect results
            if not self._stream_handler:
                yield chunk
            else:
                # Sub-agent: only yield content chunks for tool executor result collection
                # Don't yield display chunks to avoid duplication in stream
                if chunk.type == ChunkType.CONTENT and chunk.role == MessageRole.ASSISTANT:
                    yield chunk

    async def _run_conversation(
        self,
        message: str,
        history: List[Dict],
        conversation_id: str,
        message_id: str,
        call_id: str,                 # This agent's current call_id (from self.current_call_id)
        parent_call_id: Optional[str],# This agent's parent_call_id (from self.current_parent_call_id)
        root_call_id: str,            # The root call_id (from self.current_root_call_id)
        execution_level: ExecutionLevel # This agent's execution_level (from self.current_execution_level)
    ) -> AsyncGenerator[StreamChunk, None]:
        """Run conversation with explicit parameter passing. IDs are for THIS agent's context."""
        
        # Normalize history from HistoryMessage objects to dictionaries before proceeding
        normalized_history = self._normalize_history(history)
        current_messages_for_turn = normalized_history + [{"role": "user", "content": message}]
        llm_turn = 1
        reflection_attempt = 0  # counts how many candidate answers we've produced
        
        # Agent's own call context for emitting chunks consistently
        agent_chunk_context = {
            "conversation_id": conversation_id, 
            "message_id": message_id,
            "call_id": call_id, 
            "parent_call_id": parent_call_id, 
            "root_call_id": root_call_id,
            "execution_level": execution_level,
            "agent_name": self.name # Ensure agent_name is part of the shared context for mixins
            # agent_name will also be reinforced by _emit_chunk for chunks it processes
        }

        # Emit stream start - uses current agent's context set in `run`
        yield StreamChunk(
            type=ChunkType.STREAM_START,
            role=MessageRole.SYSTEM,
            **agent_chunk_context
        )

        # 1. KNOWLEDGE SEARCH PHASE (moved before planning so agent can plan with context)
        retrieved_knowledge_str = None
        auto_search_managers = [mgr for mgr in self.knowledge_managers.values() if mgr.config.auto_search]
        if auto_search_managers:
            all_docs = []
            for manager in auto_search_managers:
                docs = await self._consume_search_generator(
                    manager.search(
                        message,
                        history=current_messages_for_turn,
                        agent_chunk_context=agent_chunk_context
                    )
                )
                if docs:
                    all_docs.extend(docs)
            
            if all_docs:
                retrieved_knowledge_str = "\n\n".join([
                    f"Source: {doc.metadata.get('source_file', 'N/A')}\nContent: {doc.content}" 
                    for doc in all_docs
                ])
                
                # Add retrieved knowledge to the conversation context
                knowledge_message = f"[Retrieved Knowledge]: {retrieved_knowledge_str}"
                current_messages_for_turn.append({"role": MessageRole.SYSTEM.value, "content": knowledge_message})
                logger.info(f"Auto-search completed: Added {len(all_docs)} knowledge chunks to conversation")

        # 2. PLANNING PHASE (now happens after knowledge search so agent can plan with context)
        logger.debug(f"Agent '{self.name}': Checking planning. enable_planning={self.config.enable_planning}, planning_config exists={self.config.planning_config is not None}, has_planning={self.has_planning}")
        if self.has_planning:
            logger.info(f"Agent '{self.name}': Starting planning phase for query: '{message[:100]}{'...' if len(message) > 100 else ''}'")
            accumulated_planning_json_str = "" # To reconstruct full JSON if needed, though PLANNING_RESULT gives the object
            planning_outcome_from_stream: Optional[PlanningOutcome] = None
            planning_error_from_stream: Optional[str] = None

            try:
                async for chunk in self.plan(
                    user_query=message, 
                    history=normalized_history,   
                    execution_context=agent_chunk_context,
                    stream=True 
                ):
                    # Enrich and emit planning chunks through _emit_chunk instead of yielding
                    await self._emit_chunk(chunk)

                    if chunk.type == ChunkType.PLANNING_DATA and isinstance(chunk.content, str):
                        accumulated_planning_json_str += chunk.content # In case direct parsing is needed from raw data
                    elif chunk.type == ChunkType.PLANNING_RESULT and chunk.result:
                        if isinstance(chunk.result, dict): #PLANNING_RESULT has model_dumped dict
                            planning_outcome_from_stream = PlanningOutcome(**chunk.result)
                        elif isinstance(chunk.result, PlanningOutcome): # Should not happen with model_dump
                            planning_outcome_from_stream = chunk.result 
                    elif chunk.type == ChunkType.ERROR and chunk.error:
                        planning_error_from_stream = chunk.error.get("message") if isinstance(chunk.error, dict) else str(chunk.error)
                        # Error already streamed by _emit_chunk

                # After streaming, use the planning_outcome_from_stream or handle error
                if planning_error_from_stream:
                    logger.error(f"Error received from planning stream: {planning_error_from_stream}")
                    # Error already streamed by _emit_chunk

                if planning_outcome_from_stream: # This is the primary source of outcome
                    # BaseAgent no longer needs to yield THINKING/CONTENT for thoughts/steps from outcome,
                    # as plan(stream=True) should have yielded appropriate chunks like PLANNING_DATA, PLANNING_THOUGHTS, PLANNING_STEPS etc.
                    # (Current _stream_planning_internal yields PLANNING_DATA and then PLANNING_RESULT with full outcome).
                    # The main thing BaseAgent needs is to add the plan to current_messages_for_turn.

                    if planning_outcome_from_stream.error:
                        # This error is from the *parsed content*, not a stream error. It was in PLANNING_RESULT.
                        logger.warning(f"Planning completed with an error in its outcome: {planning_outcome_from_stream.error}")
                        # No specific error chunk here, as the error is within the streamed result itself.

                    # Add plan to history if it exists and is required
                    if not planning_outcome_from_stream.error and \
                       planning_outcome_from_stream.requires_plan and \
                       planning_outcome_from_stream.plan_steps:
                        \
                        plan_summary_for_llm = "I have formulated a plan to address your request:"
                        if planning_outcome_from_stream.thoughts:
                             plan_summary_for_llm = f"Based on my initial thoughts ({planning_outcome_from_stream.thoughts}), I've formulated the following plan:"
                        \
                        plan_steps_str_list = []
                        for i, step_text in enumerate(planning_outcome_from_stream.plan_steps):
                            plan_steps_str_list.append(f"{i+1}. {step_text}")
                        \
                        full_plan_message = f"{plan_summary_for_llm}\n" + "\n".join(plan_steps_str_list)
                        current_messages_for_turn.append({"role": MessageRole.ASSISTANT.value, "content": full_plan_message})
                        logger.info(f"Planning phase completed successfully: Plan with {len(planning_outcome_from_stream.plan_steps)} steps added to conversation")
                    elif not planning_outcome_from_stream.error and not planning_outcome_from_stream.requires_plan:
                        logger.info(f"Planning phase completed: No plan required (requires_plan=False). Thoughts: {planning_outcome_from_stream.thoughts}")
                    elif not planning_outcome_from_stream.error and planning_outcome_from_stream.requires_plan and not planning_outcome_from_stream.plan_steps:
                        logger.warning(f"Planning phase completed: Plan was required but no steps generated. Thoughts: {planning_outcome_from_stream.thoughts}")
                elif not planning_error_from_stream: # No outcome and no stream error, e.g. planning skipped
                    logger.info("Planning stream completed without a result object (e.g., skipped or no data).")

            except Exception as e_plan_consume: # Error in BaseAgent while consuming the plan stream
                logger.error(f"Error consuming planning stream in BaseAgent: {e_plan_consume}", exc_info=True)
                yield StreamChunk(type=ChunkType.ERROR, error={"message": f"BaseAgent error processing planning stream: {str(e_plan_consume)}", "type": "InternalError"}, role=MessageRole.SYSTEM, **agent_chunk_context)

        # Main conversation loop
        while llm_turn <= self.MAX_TURNS:
            logger.debug(f"LLM TURN {llm_turn}: Starting turn (max: {self.MAX_TURNS})")
            # Process LLM turn
            llm_result = await self._process_llm_turn(
                current_messages_for_turn,
                conversation_id=conversation_id, 
                message_id=message_id, 
                call_id=call_id, 
                llm_turn=llm_turn
            )
            
            if not llm_result: 
                logger.warning(f"LLM processing returned no result for turn {llm_turn}. Ending conversation.")
                break 

            assistant_content_original = llm_result.get("content")
            openai_tool_calls = llm_result.get("tool_calls")
            
            # Scenario 1: LLM requests tool calls.
            if openai_tool_calls:
                logger.debug(f"SCENARIO 1: Tool execution path with {len(openai_tool_calls)} tool calls")
                
                # Add the assistant message with tool calls to the conversation history
                # This is required by OpenAI's format - the assistant message must include tool_calls
                assistant_message_with_tools = {
                    "role": MessageRole.ASSISTANT.value,
                    "content": assistant_content_original or "",
                    "tool_calls": [
                        {
                            "id": tc_id,
                            "type": "function",
                            "function": {
                                "name": tc_data["name"],
                                "arguments": tc_data["arguments"]
                            }
                        }
                        for tc_id, tc_data in openai_tool_calls.items()
                    ]
                }
                current_messages_for_turn.append(assistant_message_with_tools)
                
                # Stream any intermediate content from LLM before tools
                if assistant_content_original:
                    yield StreamChunk(type=ChunkType.CONTENT, role=MessageRole.ASSISTANT, content=assistant_content_original, **agent_chunk_context)
                
                # Note: openai_tool_calls is already parsed by _process_llm_turn, so no need to parse again
                parsed_tool_calls = openai_tool_calls
                logger.debug(f"Parsed tool calls: {parsed_tool_calls}")
                # No pre-tool thinking announcement here anymore.

                # --- TOOL EXECUTION ---
                tool_results_for_history = await self._execute_tools(
                    tool_calls=parsed_tool_calls,
                    conversation_id=conversation_id,
                    message_id=message_id
                )
                
                # --- PROCESS TOOL RESULTS ---
                for llm_tc_id, result_data in tool_results_for_history.items():
                    content_for_history = json.dumps(result_data) if not isinstance(result_data, str) else result_data
                    current_messages_for_turn.append({"role": MessageRole.TOOL.value, "tool_call_id": llm_tc_id, "content": content_for_history})
                
                # --- POST-TOOL THINKING ---
                if self.has_thinking:
                    logger.info(f"✅ THINKING ENABLED: Starting thinking phase for agent '{self.name}'")
                    thinking_outcome_from_stream: Optional[ThinkingOutcome] = None
                    thinking_error_from_stream: Optional[str] = None
                    try:
                        # Call the refactored think method with stream=True
                        async for chunk in self.think(
                            original_user_query=message, 
                            conversation_history=current_messages_for_turn,
                            execution_context=agent_chunk_context,
                            stream=True 
                        ):
                            # Enrich and emit thinking chunks through _emit_chunk instead of yielding
                            await self._emit_chunk(chunk)

                            if chunk.type == ChunkType.THINKING_RESULT and chunk.result:
                                if isinstance(chunk.result, dict):
                                    thinking_outcome_from_stream = ThinkingOutcome(**chunk.result)
                                # No need for isinstance(chunk.result, ThinkingOutcome) due to model_dump
                            elif chunk.type == ChunkType.ERROR and chunk.error:
                                thinking_error_from_stream = chunk.error.get("message") if isinstance(chunk.error, dict) else str(chunk.error)
                        
                        # Process the outcome after the stream has finished
                        if thinking_error_from_stream:
                            logger.error(f"Error received from thinking stream: {thinking_error_from_stream}")
                            # Error chunk was already streamed by think() via _emit_chunk
                        
                        if thinking_outcome_from_stream: # if we got a result object
                            if thinking_outcome_from_stream.error:
                                 logger.warning(f"Thinking completed with an error in its outcome: {thinking_outcome_from_stream.error}")
                                 # Error within outcome already part of THINKING_RESULT or an ERROR chunk from think()
                            elif thinking_outcome_from_stream.thoughts: # Only add if thoughts are non-empty
                                thinking_message_for_llm = f"[My thoughts on the recent tool activity]: {thinking_outcome_from_stream.thoughts}"
                                current_messages_for_turn.append({"role": MessageRole.ASSISTANT.value, "content": thinking_message_for_llm})
                                logger.info(f"Thinking completed: Added thoughts to conversation for next LLM turn")
                            else:
                                logger.info(f"Thinking completed: No thoughts to add (empty thoughts)")
                        elif not thinking_error_from_stream: # No specific outcome object from THINKING_RESULT and no stream error
                            logger.info("Thinking stream completed without a result object (e.g., skipped, or only yielded data/error and ended abruptly).")

                        logger.debug(f"Post-thinking: Continuing to next LLM turn {llm_turn + 1}")

                    except Exception as e_think_consume: 
                        logger.error(f"Error consuming thinking stream in BaseAgent: {e_think_consume}", exc_info=True)
                        # This error is BaseAgent failing to consume, yield a distinct error
                        base_agent_error_chunk = StreamChunk(
                            type=ChunkType.ERROR, 
                            error={"message": f"BaseAgent error processing thinking stream: {str(e_think_consume)}", "type": "InternalError"}, 
                            role=MessageRole.SYSTEM, 
                            **agent_chunk_context
                        )
                        yield base_agent_error_chunk
                else:
                    logger.info(f"Thinking not enabled for agent '{self.name}' (has_thinking={self.has_thinking})")
                
                # Continue to next LLM turn after thinking (or if thinking disabled)
                # This allows the LLM to process the thinking results and decide next actions
                llm_turn += 1
                continue # Continue conversation loop
            
            # Scenario 2: LLM does NOT request tool calls. It's attempting a direct response.
            # This response needs to be reflected upon if reflection is enabled.
            logger.debug(f"SCENARIO 2: Direct response path - no tool calls. Content length: {len(assistant_content_original) if assistant_content_original else 0}")
            current_candidate_content = assistant_content_original
            reflection_passed_or_not_enabled = True # Default to true, set to false if reflection runs and is inadequate
            final_reflection_outcome: Optional[ReflectionOutcome] = None
            reflection_error_from_stream: Optional[str] = None

            # --- Emit candidate content immediately (attempt N) ---
            if current_candidate_content:
                yield StreamChunk(
                    type=ChunkType.CONTENT,
                    role=MessageRole.ASSISTANT,
                    content=current_candidate_content,
                    reflection_attempt=reflection_attempt,
                    is_final_chunk=False,
                    **agent_chunk_context
                )
                current_messages_for_turn.append({"role": MessageRole.ASSISTANT.value, "content": current_candidate_content})

            if self.has_reflection and current_candidate_content: 
                # START/END chunks are now handled by self.reflect(stream=True)
                history_for_reflection = current_messages_for_turn[:] 
                
                logger.info(f"Starting reflection phase for agent '{self.name}' on response: '{current_candidate_content[:100]}{'...' if len(current_candidate_content) > 100 else ''}'")
                
                try:
                    async for chunk in self.reflect(
                        original_user_query=message, 
                        conversation_history=history_for_reflection,
                        agent_answer=current_candidate_content, 
                        execution_context={**agent_chunk_context, "reflection_attempt": reflection_attempt},
                        stream=True # Ensure we call the streaming version
                    ):
                        # Enrich and emit reflection chunks through _emit_chunk instead of yielding
                        await self._emit_chunk(chunk)

                        if chunk.type == ChunkType.REFLECTION_RESULT and chunk.result:
                            if isinstance(chunk.result, dict):
                                final_reflection_outcome = ReflectionOutcome(**chunk.result)
                            # No need for elif isinstance(chunk.result, ReflectionOutcome) if it's always model_dumped
                        elif chunk.type == ChunkType.ERROR and chunk.error:
                            reflection_error_from_stream = chunk.error.get("message") if isinstance(chunk.error, dict) else str(chunk.error)
                    
                    if reflection_error_from_stream:
                        logger.error(f"Error received from reflection stream: {reflection_error_from_stream}")
                        reflection_passed_or_not_enabled = True # Default to pass if reflection stream itself errors
                    elif final_reflection_outcome:
                        if final_reflection_outcome.error:
                            logger.error(f"Reflection completed with an error in its outcome: {final_reflection_outcome.error}")
                            reflection_passed_or_not_enabled = True # Pass if outcome has error (to avoid loop on reflection internal error)
                        else:
                            reflection_passed_or_not_enabled = final_reflection_outcome.is_adequate
                            if final_reflection_outcome.refined_response:
                                current_candidate_content = final_reflection_outcome.refined_response 
                                logger.info(f"Reflection Completed: Response refined, is_adequate={final_reflection_outcome.is_adequate}")
                            else:
                                logger.info(f"Reflection Completed: No refinement needed, is_adequate={final_reflection_outcome.is_adequate}")
                    # If no outcome and no stream error (e.g. skipped), reflection_passed_or_not_enabled remains True
                    else:
                        logger.info("Reflection Completed: Stream completed without a result object")

                except Exception as e_reflect_consume: 
                    logger.error(f"Error consuming reflection stream in BaseAgent: {e_reflect_consume}", exc_info=True)
                    # Yield a generic error from BaseAgent if consumption itself fails
                    # This error chunk is from BaseAgent, not the mixin.
                    base_agent_error_chunk = StreamChunk(
                        type=ChunkType.ERROR, 
                        error={"message": f"BaseAgent error processing reflection stream: {str(e_reflect_consume)}", "type": "InternalError"}, 
                        role=MessageRole.SYSTEM, 
                        **agent_chunk_context
                    )
                    yield base_agent_error_chunk
                    reflection_passed_or_not_enabled = True # Let agent proceed with original content
            
            # Decision point: stream final content and break, or continue loop if reflection deemed inadequate
            if reflection_passed_or_not_enabled:
                # The last emitted CONTENT chunk is the final answer; mark turn complete.
                break 
            else: # Reflection occurred and deemed content inadequate (final_reflection_outcome exists and is_adequate is False)
                if final_reflection_outcome and final_reflection_outcome.critique: # Add the latest critique to history
                    critique_msg_for_history = f"[Self-Reflection Critique on previous attempt]: {final_reflection_outcome.critique}"
                    current_messages_for_turn.append({"role": MessageRole.SYSTEM.value, "content": critique_msg_for_history})
                
                if llm_turn >= self.MAX_TURNS:
                    logger.warning(f"MAX_TURNS reached. Last response after reflection (is_adequate=False) will be emitted with a warning. Content: {current_candidate_content[:100]}...")
                    yield StreamChunk(type=ChunkType.SYSTEM, content="Warning: Max conversation turns reached; last response did not pass self-reflection. Displaying best available response.", role=MessageRole.SYSTEM, **agent_chunk_context)
                    if current_candidate_content: 
                        yield StreamChunk(type=ChunkType.CONTENT, role=MessageRole.ASSISTANT, content=current_candidate_content, **agent_chunk_context)
                        # Only add to history if it wasn't the original_assistant_content that was already added or if it was refined.
                        # This part can be tricky; current_candidate_content *is* the one to show.
                        # It might already be in current_messages_for_turn if it was the original and no refinement happened.
                        # For simplicity, let's ensure the version being sent to user is what's in history if we break.
                        if not any(msg["role"] == MessageRole.ASSISTANT.value and msg["content"] == current_candidate_content for msg in current_messages_for_turn):
                             current_messages_for_turn.append({"role": MessageRole.ASSISTANT.value, "content": current_candidate_content})
                    break 
                else:
                    reflection_attempt += 1
                    llm_turn += 1
                    yield StreamChunk(type=ChunkType.SYSTEM, content="Attempting to generate a new response based on reflection critique.", role=MessageRole.SYSTEM, **agent_chunk_context)
        
        # Emit stream end
        yield StreamChunk(
            type=ChunkType.STREAM_END,
            role=MessageRole.SYSTEM,
            conversation_id=conversation_id, 
            message_id=message_id,           
            call_id=call_id,                 
            parent_call_id=parent_call_id,   
            root_call_id=root_call_id,       
            execution_level=execution_level, 
            agent_name=self.name,
            is_final_chunk=True 
        )

    async def _process_llm_turn(
        self,
        messages: List[Dict],
        conversation_id: str,
        message_id: str,
        call_id: str,
        llm_turn: int
    ) -> Optional[Dict[str, Any]]:
        """
        Process a single LLM turn.
        This method encapsulates the actual call to the LLM service, 
        including any pre-processing of messages and post-processing of the 
        LLM's response to extract content and tool call requests.
        Returns a dictionary like: {"content": "...", "tool_calls": {...}} or None if an error occurs.
        """
        logger.debug(f"Processing LLM turn {llm_turn} for call {call_id}")
        
        try:
            # Create LLM call parameters for main conversation turn
            # _execute_llm_call will handle tool selection based on call_type
            llm_params = LLMCallParams.create(
                messages=messages,
                call_type=LLMCallType.LLM_CONTENT,
                llm_config=self.llm_config,
                parent_call_id=call_id,
                stream=False, 
                agent_name=self.name,
                conversation_id=conversation_id,
                message_id=message_id
                # tools and tool_choice will be determined by _execute_llm_call
            )
            
            # Execute LLM call
            completion, llm_call_id = await self._execute_llm_call(llm_params)
            
            # Parse the result
            assistant_message = completion.choices[0].message
            
            if assistant_message.tool_calls:
                tool_names = [tc.function.name for tc in assistant_message.tool_calls]
                # Show tool arguments for better debugging
                tool_details = []
                for tc in assistant_message.tool_calls:
                    args_preview = tc.function.arguments[:100] + "..." if len(tc.function.arguments) > 100 else tc.function.arguments
                    tool_details.append(f"{tc.function.name}({args_preview})")
                logger.info(f"LLM requested tools: {tool_details}")
            elif assistant_message.content:
                content_preview = assistant_message.content[:100] + "..." if len(assistant_message.content) > 100 else assistant_message.content
                logger.info(f"LLM response: {content_preview}")
            
            # Return structured result
            return {
                "content": assistant_message.content or "",
                "tool_calls": self._parse_tool_calls(assistant_message.tool_calls),
                "finish_reason": completion.choices[0].finish_reason
            }
            
        except Exception as e:
            logger.error(f"Error processing LLM turn {llm_turn}: {e}", exc_info=True)
            return None
    
    def _parse_tool_calls(self, openai_tool_calls) -> Dict[str, Dict[str, str]]:
        """Parse OpenAI tool calls into a more usable format."""
        if not openai_tool_calls:
            return {}
        
        parsed_calls = {}
        for tc in openai_tool_calls:
            if not hasattr(tc, 'id') or not hasattr(tc, 'function'):
                continue
                
            parsed_calls[tc.id] = {
                "name": tc.function.name,
                "arguments": tc.function.arguments
            }
        
        return parsed_calls
    
    async def _execute_tools(
        self,
        tool_calls: Dict[str, Dict[str, str]], # Parsed: {llm_tool_call_id: {"name": str, "arguments": str}}
        conversation_id: str,
        message_id: str
    ) -> Dict[str, Any]:
        """Execute tools via ToolExecutor, passing current agent context IDs."""
        tool_names = [tc_data.get("name", "unknown") for tc_data in tool_calls.values()]
        logger.info(f"Executing tools: {tool_names}")
        
        if not tool_calls:
            logger.debug("No tool calls to execute, returning empty dict")
            return {}

        logger.debug(f"Agent '{self.name}' (Call ID: {self.current_call_id}) executing tools: {list(tool_calls.keys())}")

        # ToolExecutor needs a stream_handler if this agent run is streaming.
        # The stream_handler for ToolExecutor is the agent's own _stream_handler.
        tool_executor = ToolExecutor(
            tool_manager=self.tool_manager,
            stream_handler=self._stream_handler 
        )
        
        logger.debug(f"Created ToolExecutor, about to call execute_tools_concurrently")
        logger.info(f"🔧 STREAM_HANDLER STATUS: Agent._stream_handler is None: {self._stream_handler is None}")

        try:
            # Execute tools concurrently, passing all necessary IDs
            # ToolExecutor will emit TOOL_START/END chunks via the provided stream_handler.
            # The results returned here are for the agent's internal history.
            final_tool_results = await tool_executor.execute_tools_concurrently(
                tool_calls=tool_calls,
                conversation_id=conversation_id,
                message_id=message_id,
                agent_call_id=self.current_call_id, 
                agent_parent_call_id=self.current_parent_call_id, 
                agent_root_call_id=self.current_root_call_id,
                invoking_agent_name=self.name
            )
            
            # Show tool results for better debugging
            result_summaries = []
            for tool_call_id, result in final_tool_results.items():
                if isinstance(result, dict) and result.get("error"):
                    result_summaries.append(f"{tool_call_id}: ERROR - {result['error']}")
                else:
                    result_str = str(result)
                    result_preview = result_str[:100] + "..." if len(result_str) > 100 else result_str
                    result_summaries.append(f"{tool_call_id}: {result_preview}")
            logger.info(f"Tools completed: {result_summaries}")
            return final_tool_results
            
        except Exception as e:
            logger.error(f"Tool execution failed: {e}", exc_info=True)
            return {}

    # --- Core LLM Execution (Shared Utility) ---
    async def _execute_llm_call(
        self,
        params: LLMCallParams
    ) -> Tuple[Any, str]:
        """
        Unified LLM call handler for both streaming and non-streaming calls.
        Now passes more context to CallTracker and handles tool calling properly.
        """
        call_id = self.call_tracker.start_call(
            call_type=params.call_type.value,
            parent_call_id=params.parent_call_id,
            agent_name=params.agent_name,             # Pass agent_name from LLMCallParams
            conversation_id=params.conversation_id, # Pass conversation_id from LLMCallParams
            message_id=params.message_id,           # Pass message_id from LLMCallParams
            run_id=params.parent_call_id            # Use parent_call_id (agent's run ID) as run_id for this LLM sub-call
        )
        
        with logger.with_context(call_id=call_id, agent=params.agent_name or self.name):
            try:
                llm_kwargs = {}
                if params.response_format:
                    llm_kwargs["response_format"] = params.response_format
                
                # Determine tool calling behavior based on call type and parameters
                should_include_tools = False
                tools_to_use = None
                tool_choice_to_use = None
                
                if params.call_type == LLMCallType.LLM_CONTENT:
                    # Main conversation turns: enable tools if available
                    if params.tools is not None:
                        # Tools explicitly provided
                        tools_to_use = params.tools if params.tools else None
                    else:
                        # Get tools from tool manager
                        available_tools = self.tool_manager.get_openai_tools()
                        tools_to_use = available_tools if available_tools else None
                        logger.debug(f"Retrieved {len(available_tools)} tools from tool manager: {[t.get('function', {}).get('name', 'unnamed') for t in available_tools]}")
                    
                    if tools_to_use:
                        should_include_tools = True
                        tool_choice_to_use = params.tool_choice or "auto"
                
                elif params.call_type in [LLMCallType.PLANNING_PHASE, LLMCallType.REFLECTION_PHASE, LLMCallType.THINKING_PHASE]:
                    # Planning, Reflection, Thinking: disable tools unless explicitly provided
                    if params.tools is not None and params.tools:
                        # Only use tools if explicitly provided and non-empty
                        tools_to_use = params.tools
                        should_include_tools = True
                        tool_choice_to_use = params.tool_choice or "none"  # Default to "none" for these phases
                    # Otherwise, no tools for these phases
                
                else:
                    # Other call types: use explicit parameters only
                    if params.tools is not None and params.tools:
                        tools_to_use = params.tools
                        should_include_tools = True
                        tool_choice_to_use = params.tool_choice or "auto"
                
                # Apply tools to LLM kwargs
                if should_include_tools and tools_to_use:
                    llm_kwargs["tools"] = tools_to_use
                    llm_kwargs["tool_choice"] = tool_choice_to_use
                    logger.debug(f"LLM call with tools enabled. Tool count: {len(tools_to_use)}, tool_choice: {tool_choice_to_use}, call_type: {params.call_type.value}")
                else:
                    logger.debug(f"LLM call without tools. call_type: {params.call_type.value}, should_include_tools: {should_include_tools}, tools_available: {bool(tools_to_use)}")
                
                # Override tool_choice to "none" if we have JSON response format
                if params.response_format and "tools" in llm_kwargs:
                    llm_kwargs["tool_choice"] = "none"
                    logger.debug(f"JSON response format detected - overriding tool_choice to 'none'")

                if params.stream:
                    # Streaming call - caller must handle call tracking end
                    stream = self.llm_service.create_stream(
                        messages=params.messages,
                        model=params.llm_config['model'],
                        temperature=params.llm_config.get('temperature'),
                        **llm_kwargs
                    )
                    return stream, call_id
                else:
                    # Non-streaming call - we handle call tracking end
                    completion = await self.llm_service.create_completion(
                        messages=params.messages,
                        model=params.llm_config['model'],
                        temperature=params.llm_config.get('temperature'),
                        **llm_kwargs
                    )
                    self.call_tracker.end_call(call_id=call_id, result=CallResult.success("LLM completion successful"))
                    return completion, call_id
                    
            except Exception as e:
                self.call_tracker.end_call(call_id=call_id, error=str(e))
                logger.error(f"Agent '{params.agent_name or self.name}': Error during {params.call_type.value}: {e}", exc_info=True)
                raise

    # --- Shared Utilities (Used by Mixins) ---
    
    def _normalize_history(self, history: List[Union[dict, HistoryMessage]]) -> List[Dict[str, Any]]:
        """Normalize history to list of dicts, filtering out invalid items."""
        normalized = []
        for item in history:
            if isinstance(item, dict):
                normalized.append(item)
            elif hasattr(item, '__dataclass_fields__'):
                # Handle dataclass objects (like StreamChunk)
                from dataclasses import asdict
                normalized.append(asdict(item))
            elif hasattr(item, 'model_dump'):
                normalized.append(item.model_dump(mode='json', exclude_none=True))
            else:
                logger.warning(f"Skipping unknown history item type: {type(item)} in agent '{self.name}'")
        return normalized

    def _format_conversation_history(self, history: List[Dict[str, Any]]) -> str:
        """Convert history to formatted text - used by planning, reflection, thinking."""
        history_text_parts = []
        for msg in history:
            role = msg.get("role", "unknown").capitalize()
            content = msg.get("content", "")
            if msg.get("tool_calls"):
                content += f"\nTool Calls: {json.dumps(msg.get('tool_calls'))}"
            history_text_parts.append(f"{role}: {content}")
        return "\n".join(history_text_parts)

    def _cleanup_json_response(self, json_str: str) -> str:
        """Remove markdown formatting from JSON - used by planning, reflection."""
        json_str = json_str.strip()
        if json_str.startswith("```json"):
            json_str = json_str[7:]
        if json_str.endswith("```"):
            json_str = json_str[:-3]
        return json_str.strip()

    async def _create_error_generator(self, error_msg: str, error_type: str, execution_context: Optional[Dict[str, Any]] = None):
        """Create standard error generator - used by all features."""
        yield create_error_chunk(
            error_message=error_msg,
            error_type=error_type,
            execution_context=execution_context
        )

    # --- Properties and Status ---
    
    @property
    def has_planning(self) -> bool:
        """Check if planning is enabled for this agent."""
        return self.config.enable_planning and self.config.planning_config is not None

    @property
    def has_reflection(self) -> bool:
        """Check if self-reflection is enabled for this agent."""
        return self.config.enable_self_reflection and self.config.reflection_config is not None

    @property
    def has_thinking(self) -> bool:
        """Check if thinking is enabled for this agent."""
        return self.config.enable_thinking and self.config.thinking_config is not None

    def __repr__(self) -> str:
        """String representation of the agent."""
        return (f"<{self.__class__.__name__}(name='{self.name}', "
                f"tools={len(self.tool_manager.list_tools()) if self._initialized else 'uninitialized'}, "
                f"planning={self.has_planning if self._initialized else 'uninitialized'}, "
                f"reflection={self.has_reflection if self._initialized else 'uninitialized'}, "
                f"thinking={self.has_thinking if self._initialized else 'uninitialized'})>")

    def set_stream_handler(self, handler: Callable[[StreamChunk], Awaitable[None]]):
        """Set the stream handler for chunk output"""
        self._stream_handler = handler
    
    async def _emit_chunk(self, chunk: StreamChunk):
        """Emit chunk to connected stream, enriching it with current agent context."""
        if not self._stream_handler:
            return
            
        chunk.agent_name = self.name
        chunk.agent_sequence = self._sequence_counter
        chunk.timestamp = datetime.utcnow()  

        if chunk.call_id is None and self.current_call_id is not None:
            chunk.call_id = self.current_call_id
        if chunk.parent_call_id is None and self.current_parent_call_id is not None: 
            chunk.parent_call_id = self.current_parent_call_id
        if chunk.root_call_id is None and self.current_root_call_id is not None:
            chunk.root_call_id = self.current_root_call_id
        if chunk.execution_level is None and self.current_execution_level is not None:
            chunk.execution_level = self.current_execution_level
        
        self._sequence_counter += 1
        
        # Only log important chunk types to avoid noise
        if chunk.type in [ChunkType.CONTENT, ChunkType.TOOL_START, ChunkType.TOOL_END, ChunkType.ERROR]:
            if chunk.type == ChunkType.CONTENT and chunk.content:
                content_preview = str(chunk.content)[:50] + "..." if len(str(chunk.content)) > 50 else str(chunk.content)
                logger.debug(f"📤 Streaming content: {content_preview}")
            elif chunk.type == ChunkType.TOOL_START:
                logger.debug(f"📤 Tool started: {chunk.tool_name}")
            elif chunk.type == ChunkType.TOOL_END:
                logger.debug(f"📤 Tool completed: {chunk.tool_name}")
            elif chunk.type == ChunkType.ERROR:
                err_msg = chunk.error.get("message", "Unknown error") if isinstance(chunk.error, dict) else str(chunk.error)
                logger.debug(f"📤 Error streamed: {err_msg[:50]}...")
        
        await self._stream_handler(chunk)