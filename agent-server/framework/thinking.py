"""
Thinking capability mixin for agents.

This module provides thinking functionality that can be mixed into BaseAgent.
It handles both streaming and non-streaming thinking operations.
"""

import json # Keep for consistency, though not parsing JSON from thinking response
from typing import Any, Dict, List, Optional, AsyncGenerator, Union, Coroutine # Added Union and Coroutine
from functools import cached_property
import asyncio

from prompts import DEFAULT_THINKING_PROMPT
from .models import (
    LLMCallParams, LLMCallType, 
    ChunkType, MessageRole, CallResult, 
    ThinkingOutcome, StreamChunk
)
from .enhanced_logger import get_logger

logger = get_logger()


class ThinkingMixin:
    """Mixin providing thinking capabilities for agents."""
    
    async def _stream_thinking(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Internal method for streaming thinking process, yielding StreamChunk objects.
        Uses the agent's main system prompt.
        """
        # _ensure_initialized() should be called by the public method before this.
        logger.info(f"Agent '{self.name}': Starting thinking phase")
        logger.debug(f"Agent '{self.name}': Thinking config enabled={self.config.enable_thinking}, config exists={self.config.thinking_config is not None}")

        if not self.config.enable_thinking:
            yield StreamChunk(type=ChunkType.SYSTEM, content="Thinking not enabled.", role=MessageRole.SYSTEM, **execution_context)
            return
        if not self.config.thinking_config or not self.thinking_llm_config:
            yield StreamChunk(type=ChunkType.ERROR, error={"message": "Thinking configuration or LLM config missing.", "type": "ConfigurationError"}, role=MessageRole.SYSTEM, **execution_context)
            return

        yield StreamChunk(type=ChunkType.THINKING_START, role=MessageRole.SYSTEM, **execution_context)
        
        accumulated_text_str = ""
        thinking_outcome: Optional[ThinkingOutcome] = None
        llm_call_id_for_tracking = None

        try:
            # Normalize history from HistoryMessage objects to dictionaries
            normalized_history = self._normalize_history(conversation_history)
            conversation_history_text = self._format_conversation_history(normalized_history)
            prompt_template_to_use = self.thinking_prompt_template
            
            thinking_task_description = f"Original User Query:\n{original_user_query}\n\nConversation History (including recent tool calls and other phases):\n{conversation_history_text}"
            
            # Use agent's main system prompt
            agent_system_prompt = self.system_prompt

            thinking_messages = [
                {"role": "system", "content": agent_system_prompt},
                # The user message gives context AND specific instructions for this thinking step
                {"role": "user", "content": thinking_task_description + "\n\nTASK INSTRUCTIONS (respond in scratchpad style):\n" + prompt_template_to_use}
            ]

            # Apply overrides to LLM config
            final_llm_config = self.thinking_llm_config.copy()
            if llm_config_override:
                final_llm_config.update(llm_config_override)

            params = LLMCallParams.create(
                messages=thinking_messages,
                call_type=LLMCallType.THINKING_PHASE,
                llm_config=final_llm_config,
                parent_call_id=execution_context.get('call_id'),
                stream=True,
                agent_name=self.name,
                conversation_id=execution_context.get('conversation_id'),
                message_id=execution_context.get('message_id')
            )
            
            # Add timeout specifically for thinking LLM calls
            timeout_seconds = 600.0  # 10 minutes timeout for thinking (extended for deep research)
            logger.debug(f"Starting thinking LLM call with {timeout_seconds}s timeout")
            
            try:
                llm_stream, llm_call_id_for_tracking = await asyncio.wait_for(
                    self._execute_llm_call(params), 
                    timeout=timeout_seconds
                )
                
                async for llm_chunk in llm_stream:
                    if llm_chunk.choices and llm_chunk.choices[0].delta and llm_chunk.choices[0].delta.content:
                        content_part = llm_chunk.choices[0].delta.content
                        accumulated_text_str += content_part
                        yield StreamChunk(
                            type=ChunkType.THINKING_DATA,
                            content=content_part,
                            role=MessageRole.ASSISTANT,
                            **execution_context
                        )
                
            except asyncio.TimeoutError:
                error_msg = f"Thinking phase timed out after {timeout_seconds} seconds"
                logger.error(f"Agent '{self.name}': {error_msg}")
                thinking_outcome = ThinkingOutcome(thoughts=None, error=error_msg)
                yield StreamChunk(
                    type=ChunkType.ERROR, 
                    error={"message": error_msg, "type": "TimeoutError"}, 
                    role=MessageRole.SYSTEM, 
                    **execution_context
                )
                if llm_call_id_for_tracking:
                    self.call_tracker.end_call(call_id=llm_call_id_for_tracking, error=error_msg)
                yield StreamChunk(type=ChunkType.THINKING_END, role=MessageRole.SYSTEM, **execution_context)
                return
            
            thinking_outcome = ThinkingOutcome(thoughts=accumulated_text_str.strip())
            yield StreamChunk(
                type=ChunkType.THINKING_RESULT, 
                result=thinking_outcome.model_dump(), 
                role=MessageRole.SYSTEM, 
                **execution_context
            )
            if llm_call_id_for_tracking:
                 self.call_tracker.end_call(call_id=llm_call_id_for_tracking, result=CallResult.success("Thinking LLM stream processed"))

        except Exception as e:
            logger.error(f"Agent '{self.name}': Error in streaming thinking execution: {e}", exc_info=True)
            thinking_outcome_error = ThinkingOutcome(thoughts=None, error=f"Streaming thinking failed: {str(e)}")
            yield StreamChunk(type=ChunkType.ERROR, error=thinking_outcome_error.model_dump(), role=MessageRole.SYSTEM, **execution_context)
            if llm_call_id_for_tracking: self.call_tracker.end_call(call_id=llm_call_id_for_tracking, error=str(e))
        
        yield StreamChunk(type=ChunkType.THINKING_END, role=MessageRole.SYSTEM, **execution_context)

    async def _process_thinking(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> ThinkingOutcome:
        """
        Processes thinking in a non-streaming way by aggregating from _stream_thinking.
        """
        final_outcome: Optional[ThinkingOutcome] = None
        async for chunk in self._stream_thinking(original_user_query, conversation_history, execution_context, llm_config_override=llm_config_override):
            if chunk.type == ChunkType.THINKING_RESULT and chunk.result:
                if isinstance(chunk.result, dict):
                    final_outcome = ThinkingOutcome(**chunk.result)
                else: 
                    logger.error("THINKING_RESULT chunk.result was not a dict")
                    final_outcome = ThinkingOutcome(error="Internal: THINKING_RESULT format error.")
                break
            elif chunk.type == ChunkType.ERROR and chunk.error:
                if isinstance(chunk.error, dict):
                    final_outcome = ThinkingOutcome(**chunk.error) 
                else:
                    final_outcome = ThinkingOutcome(error=str(chunk.error))
                break
            elif chunk.type == ChunkType.SYSTEM and chunk.content == "Thinking not enabled.":
                 final_outcome = ThinkingOutcome(thoughts=None, error="Thinking not enabled.")
                 break
            # Check for specific configuration error message from _stream_thinking
            elif chunk.type == ChunkType.ERROR and chunk.error and (
                chunk.error.get("message") == "Thinking configuration missing or incomplete." or 
                chunk.error.get("message") == "Thinking LLM configuration missing."
            ):
                 final_outcome = ThinkingOutcome(thoughts=None, error=chunk.error.get("message"))
                 break
        
        if final_outcome:
            return final_outcome
        else:
            logger.error(f"Agent '{self.name}': _stream_thinking did not yield a final outcome/error for non-streaming think.")
            return ThinkingOutcome(thoughts=None, error="Internal error: Failed to retrieve thinking outcome.")

    def think(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        stream: bool = True,
        llm_config_override: Optional[Dict] = None
    ) -> Union[AsyncGenerator[StreamChunk, None], Coroutine[Any, Any, ThinkingOutcome]]:
        """
        Public API method for thinking.
        If stream=True, returns an AsyncGenerator of StreamChunk objects from _stream_thinking.
        If stream=False, returns a coroutine that when awaited gives a single ThinkingOutcome object.
        """
        self._ensure_initialized() 

        if not self.config.enable_thinking:
            outcome = ThinkingOutcome(thoughts=None, error="Thinking not enabled.")
            if not stream:
                # Return a coroutine that returns the outcome
                async def return_outcome():
                    return outcome
                return return_outcome()
            # Return async generator
            return self._create_skip_thinking_stream(outcome, execution_context)

        if stream:
            # Return the async generator directly
            return self._stream_thinking(original_user_query, conversation_history, execution_context, llm_config_override=llm_config_override)
        else:
            # Return a coroutine for the non-streaming result
            return self._process_thinking(original_user_query, conversation_history, execution_context, llm_config_override=llm_config_override)

    async def _create_skip_thinking_stream(self, outcome: ThinkingOutcome, execution_context: Dict[str, Any]) -> AsyncGenerator[StreamChunk, None]:
        """Create a simple async generator for when thinking is skipped."""
        yield StreamChunk(type=ChunkType.SYSTEM, content="Thinking not enabled.", role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.THINKING_RESULT, result=outcome.model_dump(), role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.THINKING_END, role=MessageRole.SYSTEM, **execution_context)

    @cached_property
    def thinking_llm_config(self) -> Optional[Dict[str, Any]]:
        """Get thinking LLM config if thinking is enabled."""
        if self.config.enable_thinking:
            if not self.config.thinking_config or not self.config.thinking_config.llm_config:
                logger.error(f"Thinking enabled for agent '{self.name}' but thinking_config.llm_config is missing.")
                return None
            return self.config.thinking_config.llm_config
        return None

    @cached_property
    def thinking_prompt_template(self) -> str:
        """Get thinking prompt template."""
        if not self.config.enable_thinking:
            logger.warning(f"Attempted to get thinking_prompt_template, but thinking is not enabled for agent '{self.name}'. Returning default.")
        elif not self.config.thinking_config:
            logger.warning(f"Thinking enabled for agent '{self.name}' but thinking_config is missing. Returning default prompt.")
            
        template = (
            self.config.thinking_config.prompt_template 
            if self.config.thinking_config and self.config.thinking_config.prompt_template 
            else DEFAULT_THINKING_PROMPT
        )
        return template
    
    # _ensure_initialized, _format_conversation_history are available from BaseAgent via self.
    # Removed ThinkingResponse model import as ThinkingOutcome is used.
    # Removed _create_thinking_summary as it's not directly used for ThinkingOutcome construction.

    # _create_thinking_summary(self, full_text: str) -> str:
    #     """Create a thinking summary from the full thinking text."""
    #     thinking_summary = "Thinking complete."
    #     if full_text:
    #         # Create a brief summary from the thinking content
    #         summary_text = full_text.strip()
    #         thinking_summary = summary_text[:100] + "..." if len(summary_text) > 100 else summary_text
    #     return thinking_summary 