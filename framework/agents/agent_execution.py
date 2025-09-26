"""
Agent Execution Module - Main Execution Engine

This module provides the core execution engine for agents, including:
- LLM chat conversations with streaming
- Tool call processing and execution
- Event handling and streaming
- Memory management integration
- Main conversation loop

Key Responsibilities:
- Chat method for LLM conversations
- Tool call execution and streaming
- Event processing and management
- Memory integration and pruning
- Main _do method for agent execution
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext

logger = get_logger()


class AgentExecution:
    """
    Mixin class providing execution engine functionality for agents.

    This class handles:
    - LLM chat conversations with streaming
    - Tool call processing and execution
    - Event handling and streaming
    - Memory management and conversation pruning
    - Main agent execution loop
    """

    async def chat(
        self,
        messages: list[dict[str, Any]],
        context: ExecutionContext,
        model_override: str | None = None,
        temperature_override: float | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Have a conversation with the LLM and stream the response.

        Args:
            messages: List of messages in OpenAI format
            context: Execution context
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request
            effective_capabilities: Effective capability settings
            max_tokens_override: Override max tokens for this request
            top_p_override: Override top_p for this request
            frequency_penalty_override: Override frequency penalty
            presence_penalty_override: Override presence penalty

        Yields:
            Events with LLM response tokens
        """
        # Get tools if available
        tools = self.get_tool_definitions()
        # Debug: Log tools count and first few tools
        logger.info(
            f"Agent {self.name} has {len(tools) if tools else 0} tools available"
        )
        if tools and len(tools) > 0:
            logger.info(
                f"First tool: {tools[0].get('function', {}).get('name', 'unknown')}"
            )
        # IMPORTANT: Capability tools always remain available for LLM tool-calling.
        # The capability flags only control automatic execution phases elsewhere.

        # Add system prompt if not already present
        if not messages or messages[0].get("role") != MessageRole.SYSTEM:
            messages.insert(
                0, {"role": MessageRole.SYSTEM, "content": self.system_prompt}
            )

        # Get LLM config with overrides
        llm_config = self.llm_config.copy()
        original_model = llm_config["model"]
        original_temp = llm_config["temperature"]

        if model_override:
            llm_config["model"] = model_override
        if temperature_override is not None:
            llm_config["temperature"] = temperature_override

        # Log model selection for debugging
        logger.debug(
            f"Agent {self.name} using model '{llm_config['model']}' (override: {model_override}, default: {original_model}) with temperature {llm_config['temperature']} (override: {temperature_override}, default: {original_temp})"
        )

        # Validate required configuration keys exist
        self._validate_llm_config(llm_config)

        # Debug: Log tools being passed to LLM
        logger.info(
            f"Agent {self.name} passing {len(tools) if tools else 0} tools to LLM"
        )
        logger.info(f"Tool choice: {'auto' if tools else 'none'}")
        if tools and len(tools) > 0:
            logger.info(f"Sample tool: {tools[0]}")

        # Create streaming chat completion with timeout (LLM service has its own retry)
        stream_generator = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=messages,
                model=llm_config["model"],
                temperature=llm_config["temperature"],
                stream=True,
                tools=tools,
                tool_choice="auto" if tools else "none",
                context=context,
                max_tokens=max_tokens_override,
                top_p=top_p_override,
                frequency_penalty=frequency_penalty_override,
                presence_penalty=presence_penalty_override,
            ),
            timeout=self._llm_timeout,
        )

        # Stream the response with buffering for small chunks
        content_buffer = ""
        tool_calls_buffer = {}

        # Buffering configuration
        output_buffer = ""
        buffer_flush_chars = 20  # Flush after this many characters
        buffer_flush_delay = 0.1  # Flush after this many seconds
        last_flush_time = asyncio.get_event_loop().time()

        # Handle the stream generator - let errors bubble up naturally
        async for chunk in stream_generator:  # type: ignore
            if not getattr(chunk, "choices", None):
                continue

            choice = chunk.choices[0]
            delta = (
                getattr(choice, "delta", None)
                or getattr(choice, "message", None)
                or type("D", (), {})()
            )

            # Handle content streaming with buffering
            delta_content = getattr(delta, "content", None)
            if delta_content is not None:
                content_buffer += delta_content
                output_buffer += delta_content
                current_time = asyncio.get_event_loop().time()

                # Flush buffer if it's large enough or enough time has passed
                should_flush = (
                    len(output_buffer) >= buffer_flush_chars
                    or (current_time - last_flush_time) >= buffer_flush_delay
                    or "\n" in output_buffer
                    and len(output_buffer)
                    > 1  # Flush on newline if buffer has other content
                )

                if should_flush and output_buffer:
                    yield Event.delta(
                        call_id=context.call_id,
                        content=output_buffer,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                    )
                    output_buffer = ""
                    last_flush_time = current_time

            # Handle tool calls streaming
            if getattr(delta, "tool_calls", None):
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)

            # Check if streaming finished
            if getattr(choice, "finish_reason", None):
                # Flush any remaining content before breaking
                if output_buffer:
                    yield Event.delta(
                        call_id=context.call_id,
                        content=output_buffer,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                    )
                    output_buffer = ""
                break

        # Debug: Log tool calls buffer content
        logger.info(f"Agent {self.name} tool_calls_buffer: {tool_calls_buffer}")

        # Return the final response with tool calls for the main conversation loop to handle
        yield Event.delta(
            call_id=context.call_id,
            content={
                "final_response": content_buffer,
                "tool_calls": (
                    list(tool_calls_buffer.values()) if tool_calls_buffer else []
                ),
            },
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )

    async def _do(
        self,
        input: str,
        context: ExecutionContext,
        **kwargs,
    ) -> AsyncIterator[Event]:
        """
        Main agent execution method that handles the full conversation flow.

        This method implements the core agent conversation loop:
        1. Initialize conversation history
        2. Execute pre-conversation capabilities (planning, retrieval)
        3. Main conversation loop with LLM
        4. Handle tool calls and sub-agent calls
        5. Execute post-conversation capabilities (reflection)
        6. Manage memory and conversation pruning

        Args:
            input: User input message
            context: Execution context with conversation state
            **kwargs: Additional context arguments including:
                - model_override: Override LLM model
                - temperature_override: Override temperature
                - enable_retrieval: Enable/disable retrieval capability
                - enable_planning: Enable/disable planning capability
                - enable_reasoning: Enable/disable reasoning capability
                - enable_reflection: Enable/disable reflection capability
                - max_reflection_attempts: Maximum reflection attempts
                - max_turns: Maximum conversation turns
                - reset_conversation_history: Whether to reset conversation history

        Yields:
            Events from the full conversation flow
        """
        # Extract parameters from kwargs
        model_override = kwargs.get("model_override")
        temperature_override = kwargs.get("temperature_override")
        enable_retrieval = kwargs.get("enable_retrieval")
        enable_planning = kwargs.get("enable_planning")
        enable_reasoning = kwargs.get("enable_reasoning")
        enable_reflection = kwargs.get("enable_reflection")
        max_reflection_attempts = kwargs.get("max_reflection_attempts")
        max_turns = kwargs.get("max_turns")
        reset_conversation_history = kwargs.get("reset_conversation_history", False)
        # Ensure agent is initialized
        self._ensure_initialized()

        # Get effective configuration with overrides
        max_turns = max_turns or getattr(self.config, "max_turns", 10)
        max_reflection_attempts = max_reflection_attempts or getattr(
            self.config, "max_reflection_attempts", 3
        )

        # Get effective capabilities (UI overrides take precedence)
        capabilities = self.get_capabilities()
        effective_capabilities = {
            "retrieval": (
                enable_retrieval
                if enable_retrieval is not None
                else capabilities.get("retrieval", False)
            ),
            "planning": (
                enable_planning
                if enable_planning is not None
                else capabilities.get("planning", False)
            ),
            "reasoning": (
                enable_reasoning
                if enable_reasoning is not None
                else capabilities.get("reasoning", False)
            ),
            "reflection": (
                enable_reflection
                if enable_reflection is not None
                else capabilities.get("reflection", False)
            ),
        }

        # Initialize or reset conversation history
        if reset_conversation_history or not context.conversation_history:
            context.conversation_history = []

        # Add user message to conversation
        context.conversation_history.append(
            {"role": MessageRole.USER, "content": input}
        )

        # --- PRE-CONVERSATION CAPABILITIES ---

        # Execute planning if enabled
        if effective_capabilities.get("planning", False):
            async for event in self.plan(
                query=input,
                conversation_history=context.conversation_history,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                verbose=context.verbose,
                conversation_id=context.conversation_id,
                message_id=context.message_id,
                model_override=model_override,
                temperature_override=temperature_override,
            ):
                yield event

        # Execute retrieval if enabled
        if effective_capabilities.get("retrieval", False):
            async for event in self.retrieve(
                query=input,
                conversation_history=context.conversation_history,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                verbose=context.verbose,
                conversation_id=context.conversation_id,
                message_id=context.message_id,
            ):
                yield event

        # --- MAIN CONVERSATION LOOP ---

        turn = 0
        final_response = ""

        while turn < max_turns:
            # Prune conversation history if needed
            if hasattr(self, "memory_manager"):
                context.conversation_history = (
                    self.memory_manager.manage_conversation_history(
                        context.conversation_history
                    )
                )

            # Have conversation with LLM
            # Track tool calls for this turn
            tool_calls_to_execute = []

            async for event in self.chat(
                messages=context.conversation_history,
                context=context,
                model_override=model_override,
                temperature_override=temperature_override,
                effective_capabilities=effective_capabilities,
            ):
                # Capture final response content
                if event.type == EventType.DELTA and isinstance(event.content, str):
                    final_response += event.content
                elif event.type == EventType.DELTA and isinstance(event.content, dict):
                    # Handle the final delta event with tool_calls
                    if "final_response" in event.content:
                        final_response += event.content["final_response"]
                    if "tool_calls" in event.content and event.content["tool_calls"]:
                        tool_calls_to_execute = event.content["tool_calls"]

                yield event

            # --- TOOL EXECUTION ---

            # Execute any tool calls that were requested
            if tool_calls_to_execute:
                # Execute tool calls using the existing method (it handles conversation history)
                try:
                    async for event in self._execute_tool_calls(
                        tool_calls_to_execute,
                        context,
                        final_response or "",
                        model_override,
                        temperature_override,
                        effective_capabilities.get("retrieval", False),
                        effective_capabilities.get("planning", False),
                        effective_capabilities.get("reasoning", False),
                        effective_capabilities.get("reflection", False),
                    ):
                        yield event
                except Exception as e:
                    logger.error(f"Error executing tool calls: {e}")
                    # Yield error event
                    yield Event.error(
                        call_id=f"tool_execution_error_{context.call_id}",
                        content=f"Tool execution failed: {str(e)}",
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                    )

                # Continue conversation loop to process tool results
                continue
            else:
                # No tool calls - add final assistant message and break
                if final_response:
                    context.conversation_history.append(
                        {"role": MessageRole.ASSISTANT, "content": final_response}
                    )

            # --- POST-TOOL REASONING ---

            # Execute reasoning after tool calls if enabled
            if effective_capabilities.get("reasoning", False):
                async for event in self.reason(
                    query=input,
                    conversation_history=context.conversation_history,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    verbose=context.verbose,
                    conversation_id=context.conversation_id,
                    message_id=context.message_id,
                    model_override=model_override,
                    temperature_override=temperature_override,
                ):
                    yield event

            turn += 1

            # Check if conversation should continue
            # This is a simplified check - the real implementation would be more complex
            if not self._should_continue_conversation(context.conversation_history):
                break

        # --- POST-CONVERSATION REFLECTION ---

        # Execute reflection if enabled
        if effective_capabilities.get("reflection", False) and final_response:
            reflection_attempts = 0
            while reflection_attempts < max_reflection_attempts:
                async for event in self.reflect(
                    response=final_response,
                    original_query=input,
                    conversation_history=context.conversation_history,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    verbose=context.verbose,
                    conversation_id=context.conversation_id,
                    message_id=context.message_id,
                    model_override=model_override,
                    temperature_override=temperature_override,
                ):
                    yield event

                reflection_attempts += 1
                break  # Simplified - would normally check reflection result

        # Check termination conditions
        if turn >= max_turns:
            raise ValueError(f"Maximum conversation turns ({max_turns}) reached")

    def _should_continue_conversation(
        self, conversation_history: list[dict[str, Any]]
    ) -> bool:
        """
        Determine if the conversation should continue.

        Args:
            conversation_history: Current conversation history

        Returns:
            True if conversation should continue, False otherwise
        """
        if not conversation_history:
            return False

        # Look for completed tool execution cycles that need agent interpretation
        # Pattern: assistant with tool_calls -> tool result -> assistant response = STOP
        if len(conversation_history) >= 3:
            last_three = conversation_history[-3:]

            # Check if we have: assistant with tool_calls -> tool result -> assistant response
            if (
                last_three[0].get("tool_calls")
                and last_three[1].get("role") == MessageRole.TOOL
                and last_three[2].get("role") == MessageRole.ASSISTANT
                and not last_three[2].get("tool_calls")
            ):
                # Complete cycle: tool call -> result -> interpretation = STOP
                return False

        # Continue if the last message has tool calls (tool execution pending)
        last_message = conversation_history[-1]
        if last_message.get("tool_calls"):
            return True

        # Otherwise, stop the conversation (normal assistant response)
        return False
