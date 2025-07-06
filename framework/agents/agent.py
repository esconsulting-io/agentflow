"""
Base Agent Framework

This module provides the foundational Agent class that all agents inherit from.
It provides core agent capabilities while following the Executable protocol.

Key Features:
1. **Tool Management**: Register and execute tools with proper event streaming
2. **Sub-Agent Support**: Register and call other agents as sub-agents  
3. **LLM Integration**: Direct integration with language models
4. **Clean Event System**: Uses Event objects instead of complex MessageChunk system

- Agents orchestrate tools and other agents
- All execution follows the Executable protocol (run() → _do() → events)
"""

import uuid
import asyncio
import json
from typing import Any, Dict, List, Optional, AsyncIterator, Union
from abc import abstractmethod
from functools import cached_property

from ..models.executable import Executable, Event, EventType, ExecutionContext, EventMetadata
from ..models.enums import ExecutionType, MessageRole
from ..models.agent_models import AgentConfig
from ..tools.tool import Tool
from ..tools.tool_manager import ToolManager
from ..llm.llm_service import LLMService, OpenAICompletionService
from ..services import ServiceRegistry

from core.config import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_MAX_TURNS, settings


class Agent(Executable):
    """
    Base Agent class that provides core agent capabilities.
    
    Agents can:
    - Register and execute tools
    - Register and call sub-agents
    - Maintain conversations with LLMs
    - Stream events for real-time updates
    
    All execution follows the Executable protocol with proper event streaming.
    """
    
    # Default icon for all agents
    _default_icon = "user"
    
    def __init__(self, 
                 name: Optional[str] = None, 
                 description: Optional[str] = None,
                 icon: Optional[str] = None,
                 llm_service: Optional[Any] = None,
                 llm_config: Optional[Dict[str, Any]] = None,
                 system_prompt: Optional[str] = None,
                 enable_retrieval: bool = False,
                 enable_planning: bool = False,
                 enable_reasoning: bool = False,
                 enable_reflection: bool = False,
                 **config_overrides):
        """
        Initialize the Agent.
        
        Args:
            name: Agent name (uses class name if not provided)
            description: Agent description  
            icon: Optional icon for UI
            llm_service: LLM service for conversation
            llm_config: LLM configuration (model, temperature, etc.)
            system_prompt: Custom system prompt
            enable_retrieval: Enable retrieval capabilities
            enable_planning: Enable planning capabilities
            enable_reasoning: Enable reasoning capabilities
            enable_reflection: Enable reflection capabilities
            **config_overrides: Additional configuration overrides
        """
        # Let Executable handle name, description, icon
        super().__init__(name=name, description=description, icon=icon)
        
        # Store overrides for configuration building
        self._config_overrides = {
            'description': description,
            'icon': icon,
            'llm_config': llm_config or DEFAULT_AGENT_LLM_CONFIG.copy(),
            'system_prompt': system_prompt,
            'enable_retrieval': enable_retrieval,
            'enable_planning': enable_planning,
            'enable_reasoning': enable_reasoning,
            'enable_reflection': enable_reflection,
            **config_overrides
        }
        
        # Service overrides
        self._llm_service = llm_service
        
        # Initialization tracking
        self._initialized = False
        
        # Sub-agent registry (tools now managed by ToolManager only)
        self._sub_agents: Dict[str, 'Agent'] = {}
        
        # Knowledge base management
        self._registered_knowledge_bases: List[str] = []
        
        # NOTE: Conversation history now managed via ExecutionContext for thread safety
    
    @property
    def role(self) -> ExecutionType:
        """Agents have AGENT role."""
        return ExecutionType.AGENT

    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, but don't require LLM service for basic operations."""
        if not self._initialized:
            # Initialize components that don't require LLM service
            _ = self.tool_manager
            _ = self.config
            
            # LLM service is optional for basic operations - only initialize when needed
            # Mark as initialized
            self._initialized = True

    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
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
        
        return AgentConfig(**config_data)

    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        return ToolManager(agent_name=self.name)
    
    @cached_property
    def llm_service(self) -> LLMService:
        """Get LLM service, lazy-loaded with auto-initialization."""
        # Check if explicitly provided in constructor
        if self._llm_service is not None:
            return self._llm_service
        
        # Try to get from registry first
        try:
            return ServiceRegistry.get('llm_service', LLMService)
        except ValueError:
            # Service not found - auto-initialize it
            return self._auto_initialize_llm_service()
    
    def _auto_initialize_llm_service(self) -> LLMService:
        """Auto-initialize LLM service if not already available."""
        from openai import AsyncOpenAI
        
        # Check if settings are available
        if not settings or not settings.OPENAI_API_KEY:
            raise RuntimeError(
                f"Cannot auto-initialize LLM service for agent '{self.name}': "
                "OpenAI API key not configured. Please set OPENAI_API_KEY in your .env file."
            )
        
        # Create OpenAI client and service
        openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        llm_service = OpenAICompletionService(client=openai_client)
        
        # Register it in ServiceRegistry for future use
        ServiceRegistry.register('llm_service', llm_service)
        
        return llm_service
    
    def _has_llm_service(self) -> bool:
        """Check if LLM service is available without triggering initialization."""
        if self._llm_service is not None:
            return True
        try:
            ServiceRegistry.get('llm_service', LLMService)
            return True
        except ValueError:
            return False
    
    @property
    def llm_config(self) -> Dict[str, Any]:
        """Get LLM configuration."""
        return self.config.llm_config
    
    @property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        # Check if user provided a custom system prompt
        if self.config.system_prompt:
            return self.config.system_prompt
        
        # Use the sophisticated prompt builder
        from prompts.system_prompts import get_system_prompt
        
        return get_system_prompt(
            agent_name=self.name,
            tool_manager=self.tool_manager,
            examples=self.config.examples,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context
        )
    
    def register_tool(self, tool) -> None:
        """
        Register a tool for this agent to use.
        
        Args:
            tool: Tool instance to register
        """
        # Ensure initialized before tool operations
        self._ensure_initialized()
        
        if not hasattr(tool, 'name') or not tool.name:
            raise ValueError(f"Tool must have a name: {tool}")
        
        # Check for duplicates in ToolManager
        if self.tool_manager.get_tool(tool.name) is not None:
            raise ValueError(f"Duplicate tool name: Tool '{tool.name}' is already registered for agent '{self.name}'.")
        
        # Register in ToolManager only (consolidated registry)
        self.tool_manager.register_tool(tool)
    
    def register_sub_agent(self, agent: 'Agent') -> None:
        """
        Register a sub-agent that this agent can call.
        
        For @agent decorated sub-agents, we store them directly and call them via run().
        
        Args:
            agent: Agent instance to register as sub-agent
        """
        # Ensure initialized before agent operations
        self._ensure_initialized()
        
        if not hasattr(agent, 'name') or not agent.name:
            raise ValueError(f"Agent must have a name: {agent}")
        
        # Check for duplicates
        if agent.name in self._sub_agents:
            raise ValueError(f"Duplicate sub-agent name: Agent '{agent.name}' is already registered for agent '{self.name}'.")
        
        # Store in local registry for direct access
        self._sub_agents[agent.name] = agent
    
    def list_tools(self) -> List[str]:
        """List all registered tool names."""
        return self.tool_manager.list_tools(format="names")
    
    def list_sub_agents(self) -> List[str]:
        """List all registered sub-agent names."""
        return list(self._sub_agents.keys())
    
    def get_tool_definitions(self) -> List[Dict[str, Any]]:
        """Get OpenAI-compatible tool definitions for registered tools."""
        return self.tool_manager.get_openai_tools()

    # --- Knowledge Base Management ---
    async def register_knowledge_base(self, knowledge_base) -> None:
        """
        Register a knowledge base with this agent.
        
        Args:
            knowledge_base: KnowledgeBase instance to register with this agent
        """
        # Import here to avoid circular dependency
        from ..knowledge.knowledge_base import KnowledgeBase
        
        # Validate that it's a KnowledgeBase instance
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(f"Expected KnowledgeBase instance, got {type(knowledge_base)}")
        
        # Register by name
        name = knowledge_base.name
        if name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(name)
    
    def list_knowledge_bases(self) -> List[str]:
        """
        List knowledge bases available to this agent.
        
        Returns:
            List of KB names
        """
        # If agent has specific KBs registered, return those
        if self._registered_knowledge_bases:
            return self._registered_knowledge_bases
        
        # Otherwise return all global KBs
        try:
            from ..knowledge.knowledge_base import KnowledgeBase
            all_kbs = KnowledgeBase.list()
            return [kb.name for kb in all_kbs]
        except ImportError:
            return []

    async def call_sub_agent(self, 
                            agent_name: str,
                            message: str,
                            context: ExecutionContext) -> AsyncIterator[Event]:
        """
        Call a registered sub-agent and stream its events.
        
        Args:
            agent_name: Name of the sub-agent to call
            message: Message to send to the sub-agent
            context: Execution context
            
        Yields:
            Events from sub-agent execution
        """
        # Get sub-agent from local registry
        if agent_name not in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent_name}' not found")
        
        sub_agent = self._sub_agents[agent_name]
        
        # Call the sub-agent directly via run() - let errors bubble up
        async for event in sub_agent.run(
            input=message,
            call_id=f"subagent_{uuid.uuid4().hex[:8]}",
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id
        ):
            yield event
    
    async def chat(self, 
                   messages: List[Dict[str, Any]], 
                   context: ExecutionContext,
                   model_override: Optional[str] = None,
                   temperature_override: Optional[float] = None) -> AsyncIterator[Event]:
        """
        Have a conversation with the LLM and stream the response.
        
        Args:
            messages: List of messages in OpenAI format
            context: Execution context
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request
            
        Yields:
            Events with LLM response tokens
        """
        # Get tools if available
        tools = self.get_tool_definitions()
        
        # Add system prompt if not already present
        if not messages or messages[0].get("role") != MessageRole.SYSTEM:
            messages.insert(0, {"role": MessageRole.SYSTEM, "content": self.system_prompt})
        
        # Get LLM config with overrides
        llm_config = self.llm_config.copy()
        if model_override:
            llm_config["model"] = model_override
        if temperature_override is not None:
            llm_config["temperature"] = temperature_override
        
        # Create streaming chat completion
        stream_generator = await self.llm_service.create_chat_completion(
            messages=messages,
            model=llm_config["model"],
            temperature=llm_config["temperature"],
            stream=True,
            tools=tools,
            tool_choice="auto" if tools else "none"
        )
        
        # Stream the response
        content_buffer = ""
        tool_calls_buffer = {}
        
        # Handle the stream generator - let errors bubble up naturally
        async for chunk in stream_generator:  # type: ignore
            if not chunk.choices:
                continue
            
            choice = chunk.choices[0]
            delta = choice.delta
            
            # Handle content streaming
            if delta.content:
                content_buffer += delta.content
                yield Event.delta(
                    call_id=context.call_id,
                    content=delta.content
                )
            
            # Handle tool calls streaming
            if delta.tool_calls:
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)
            
            # Handle completion
            if choice.finish_reason:
                break
        
        # Return the final response
        yield Event.delta(
            call_id=context.call_id,
            content={"final_response": content_buffer, "tool_calls": list(tool_calls_buffer.values())},
            metadata=EventMetadata(
                description="LLM Complete"
            )
        )
    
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
                # Log but don't fail the whole process
                import logging
                logging.warning(f"Error processing tool call delta: {e}. Skipping delta.")
                continue
        
        # Remove only invalid tool calls (missing function name)
        invalid_ids = [
            tc_id for tc_id, tc_data in tool_calls_buffer.items()
            if not tc_data.get("function", {}).get("name")
        ]
        for tc_id in invalid_ids:
            del tool_calls_buffer[tc_id]
    
    async def _execute_tool_calls(self, 
                                 tool_calls: List[Dict[str, Any]], 
                                 context: ExecutionContext) -> AsyncIterator[Event]:
        """
        Execute tool calls and add results to conversation history.
        
        Args:
            tool_calls: List of tool calls in OpenAI format
            context: Execution context
            
        Yields:
            Events from tool execution
        """
        for tool_call in tool_calls:
            tool_name = tool_call["function"]["name"]
            tool_call_id = tool_call["id"]
            
            # Check if it's a regular tool
            tool = self.tool_manager.get_tool(tool_name)
            if tool is not None:
                
                # Call tool.run() and stream events
                tool_result = ""
                async for event in tool.run(
                    input=tool_call["function"]["arguments"],
                    call_id=f"tool_{tool_call_id}",
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    stream=context.stream,
                    conversation_id=context.conversation_id,
                    message_id=context.message_id
                ):
                    yield event  # Stream tool events
                    
                    # Collect final result for conversation history
                    if event.type == EventType.DELTA and event.content is not None:
                        tool_result = str(event.content)
                    elif event.type == EventType.ERROR:
                        # Let Executable handle errors
                        tool_result = f"Tool {tool_name} failed with error (see event stream)"
                
                # Add tool result to conversation history
                context.conversation_history.append({
                    "role": MessageRole.TOOL,
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": tool_result
                })
            
            # Check if it's a sub-agent
            elif tool_name in self._sub_agents:
                # Parse arguments and call sub-agent
                args = json.loads(tool_call["function"]["arguments"])
                message = args.get("message", "")
                
                # Call the sub-agent and collect the final result
                sub_agent_result = ""
                async for event in self.call_sub_agent(tool_name, message, context):
                    yield event
                    # Collect the final response content for conversation history
                    if (event.type == EventType.DELTA and 
                        isinstance(event.content, str) and
                        event.content.strip()):
                        sub_agent_result += event.content
                    elif event.type == EventType.ERROR:
                        # Let Executable handle errors - no manual error handling
                        sub_agent_result = f"Sub-agent {tool_name} failed with error (see event stream)"
                
                # Add sub-agent result to conversation history
                if sub_agent_result:
                    context.conversation_history.append({
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": tool_name,
                        "content": sub_agent_result
                    })
            
            else:
                # Unknown tool - add error to conversation history  
                error_msg = f"Unknown tool or sub-agent: {tool_name}"
                
                # Add error to conversation history
                context.conversation_history.append({
                    "role": MessageRole.TOOL,
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": error_msg
                })
                
                # Raise error to let Executable handle it properly
                raise ValueError(f"Unknown tool or sub-agent: {tool_name}")
    
    async def _do(self, 
                 input: str, 
                 context: ExecutionContext,
                 max_turns: Optional[int] = None,
                 model_override: Optional[str] = None,
                 temperature_override: Optional[float] = None,
                 **kwargs) -> AsyncIterator[Event]:
        """
        Main agent logic - orchestrates conversation with LLM and tool execution.
        
        This method serves as the conductor, coordinating between:
        - LLM conversation (chat_with_llm)
        - Tool execution (_execute_tool_calls)  
        - Sub-agent calls (call_sub_agent)
        - Conversation history management
        
        Args:
            input: The user input to process
            context: Execution context with call IDs and settings
            max_turns: Maximum conversation turns (uses DEFAULT_MAX_TURNS if not provided)
            model_override: Override LLM model for this conversation
            temperature_override: Override LLM temperature for this conversation
            **kwargs: Additional arguments
            
        Yields:
            Event.delta(...) for progress updates and results
        """
        # Ensure agent is fully initialized
        self._ensure_initialized()
        
        # Check if LLM service is available for conversation
        if not self._has_llm_service():
            yield Event.error(
                call_id=context.call_id,
                error_message=f"LLM service not available for agent '{self.name}'. "
                             "Cannot process conversations. Ensure services are initialized.",
                error_type="ServiceUnavailableError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata
            )
            return
        
        # Add user message to conversation history
        context.conversation_history.append({
            "role": MessageRole.USER,
            "content": input
        })
        
        # Configuration
        max_turns = max_turns or DEFAULT_MAX_TURNS
        turn = 0

        if self.config.enable_planning:
            pass

        if self.config.enable_retrieval:
            pass
        
        while turn < max_turns:
            turn += 1
            
            # Stream LLM response and collect final result
            content_buffer = ""
            tool_calls = []
            
            async for event in self.chat(
                messages=context.conversation_history.copy(),
                context=context,
                model_override=model_override,
                temperature_override=temperature_override
            ):
                if event.type == EventType.DELTA:
                    # Check if it's the final response with tool calls
                    if isinstance(event.content, dict) and "tool_calls" in event.content:
                        # This is the final response from chat_with_llm
                        content_buffer = event.content.get("final_response", "")
                        tool_calls = event.content.get("tool_calls", [])
                        break
                    elif isinstance(event.content, str):
                        # Regular streaming content - pass through and accumulate
                        content_buffer += event.content
                        yield event  # Let Executable handle stream control
                
                elif event.type == EventType.ERROR:
                    # Pass through error events
                    yield event
                    return
            
            # Decide what to do based on LLM response
            if tool_calls:
                # LLM wants to use tools
                await self._handle_tool_calls({
                    "content": content_buffer,
                    "tool_calls": tool_calls
                }, context)
                
                # Stream tool execution events
                async for tool_event in self._execute_tool_calls(tool_calls, context):
                    yield tool_event
                
                if self.config.enable_reasoning:
                    pass
                
                # Continue conversation loop with tool results
                continue
                
            elif content_buffer:
                # LLM provided final response
                context.conversation_history.append({
                    "role": MessageRole.ASSISTANT,
                    "content": content_buffer
                })

                if self.config.enable_reasoning:
                    # input = {}
                    # result = self._execute_tool_calls(
                    #     tool_name="reasoning",
                    #     input=input,
                    #     stream=context.stream,
                    #     verbose=context.verbose
                    # )
                    pass
                
                # Conversation complete
                break
                
            else:
                # No content or tool calls - something went wrong
                raise ValueError("LLM returned no content or tool calls")
        
        # Check termination conditions
        if turn >= max_turns:
            raise ValueError(f"Maximum conversation turns ({max_turns}) reached")
    
    
    async def _handle_tool_calls(self, llm_response: Dict[str, Any], context: ExecutionContext) -> None:
        """
        Handle tool calls by adding them to conversation history.
        
        Args:
            llm_response: LLM response containing tool calls
            context: Execution context
        """
        tool_calls = llm_response.get("tool_calls", [])
        content = llm_response.get("content", "")
        
        if tool_calls:
            # Add assistant message with tool calls to history
            context.conversation_history.append({
                "role": MessageRole.ASSISTANT,
                "content": content,
                "tool_calls": tool_calls
            }) 