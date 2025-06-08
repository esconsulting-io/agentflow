"""
Reflection capability mixin for agents.

This module provides reflection functionality that can be mixed into BaseAgent.
It handles both streaming and non-streaming reflection operations, including refinement cycles.
"""

import json
import asyncio
from typing import Any, Dict, List, Optional, AsyncGenerator, Union, Coroutine
from functools import cached_property

from prompts import DEFAULT_SELF_REFLECTION_PROMPT, DEFAULT_REFINEMENT_PROMPT
from .models import (
    LLMCallParams, LLMCallType, 
    ChunkType, MessageRole, CallResult, 
    ReflectionOutcome, StreamChunk
)
from .enhanced_logger import get_logger

logger = get_logger()


class ReflectionMixin:
    """Mixin providing reflection and refinement capabilities for agents."""
    
    async def _stream_reflection(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        agent_answer_to_reflect_on: str,
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Internal method for streaming reflection process, yielding StreamChunk objects.
        Uses the agent's main system prompt for its LLM calls.
        """
        if not self.is_reflection_enabled(): # check full config readiness
            yield StreamChunk(type=ChunkType.ERROR, error={"message": "Reflection not enabled or not configured properly.", "type": "ConfigurationError"}, role=MessageRole.SYSTEM, **execution_context)
            return

        ctx = {**execution_context}
        yield StreamChunk(type=ChunkType.REFLECTION_START, role=MessageRole.SYSTEM, **ctx)

        is_adequate = False
        critique_text: Optional[str] = None
        refined_response_text: Optional[str] = agent_answer_to_reflect_on 
        final_error_message: Optional[str] = None
        agent_system_prompt = self.system_prompt # Get agent's main system prompt
        
        # --- Initial Critique Phase ---
        yield StreamChunk(type=ChunkType.SYSTEM, content="Critique phase started.", role=MessageRole.SYSTEM, **ctx)
        accumulated_critique_json = ""
        critique_llm_call_id = None
        try:
            # Normalize history from HistoryMessage objects to dictionaries  
            normalized_history = self._normalize_history(conversation_history)
            conversation_history_text = self._format_conversation_history(normalized_history)
            critique_prompt_template_content = self.reflection_prompt_template # This is DEFAULT_SELF_REFLECTION_PROMPT or custom
            formatted_critique_user_message = critique_prompt_template_content.format(
                original_user_query=original_user_query,
                conversation_history_text=conversation_history_text,
                agent_answer=agent_answer_to_reflect_on
            )
            critique_messages = [
                {"role": "system", "content": agent_system_prompt},
                {"role": "user", "content": formatted_critique_user_message}
            ]

            # Apply LLM config overrides for this specific call
            final_critique_llm_config = self.reflection_llm_config.copy()
            if llm_config_override:
                final_critique_llm_config.update(llm_config_override)

            params_critique = LLMCallParams.create(
                messages=critique_messages, call_type=LLMCallType.REFLECTION_PHASE, 
                llm_config=final_critique_llm_config, parent_call_id=ctx.get('call_id'), 
                response_format={"type": "json_object"}, stream=True, agent_name=self.name,
                conversation_id=ctx.get('conversation_id'),
                message_id=ctx.get('message_id')
            )
            
            # Add timeout specifically for reflection LLM calls
            timeout_seconds = 30.0  # 2 minutes timeout for reflection
            logger.debug(f"Starting reflection critique LLM call with {timeout_seconds}s timeout")
            
            try:
                critique_stream, critique_llm_call_id = await asyncio.wait_for(
                    self._execute_llm_call(params_critique), 
                    timeout=timeout_seconds
                )

                async for llm_chunk in critique_stream:
                    if llm_chunk.choices and llm_chunk.choices[0].delta and llm_chunk.choices[0].delta.content:
                        content_part = llm_chunk.choices[0].delta.content
                        accumulated_critique_json += content_part
                        yield StreamChunk(type=ChunkType.REFLECTION_CRITIQUE_DATA, content=content_part, role=MessageRole.ASSISTANT, **ctx)
                        
            except asyncio.TimeoutError:
                error_msg = f"Reflection critique phase timed out after {timeout_seconds} seconds"
                logger.error(f"Agent '{self.name}': {error_msg}")
                final_error_message = error_msg
                if critique_llm_call_id:
                    self.call_tracker.end_call(call_id=critique_llm_call_id, error=error_msg)
                # Set to adequate to avoid infinite loops on timeout
                is_adequate = True
                yield StreamChunk(type=ChunkType.SYSTEM, content=f"Critique phase timed out. Marking as adequate to proceed.", role=MessageRole.SYSTEM, **ctx)
            
            if not final_error_message:
                if not accumulated_critique_json: raise ValueError("Critique LLM stream returned no content.")
                cleaned_json_str = self._cleanup_json_response(accumulated_critique_json)
                critique_data = json.loads(cleaned_json_str)
                is_adequate = critique_data.get("adequate", False)
                critique_text = critique_data.get("critique")
                if critique_llm_call_id: self.call_tracker.end_call(call_id=critique_llm_call_id, result=CallResult.success("Critique LLM stream processed"))
                yield StreamChunk(type=ChunkType.SYSTEM, content=f"Critique phase ended. Adequate: {is_adequate}. Critique: {critique_text}", role=MessageRole.SYSTEM, **ctx)
        except Exception as e_crit:
            final_error_message = f"Error in critique phase: {str(e_crit)}"
            if critique_llm_call_id: self.call_tracker.end_call(call_id=critique_llm_call_id, error=str(e_crit))

        # --- Refinement Phase --- 
        if not final_error_message and not is_adequate:
            max_attempts = self.get_max_reflection_attempts()
            for attempt in range(max_attempts):
                yield StreamChunk(type=ChunkType.SYSTEM, content=f"Refinement attempt {attempt + 1}/{max_attempts} started.", role=MessageRole.SYSTEM, **ctx)
                if not critique_text: final_error_message = "Refinement cannot proceed without critique."; break 

                accumulated_refinement_text = ""
                refinement_llm_call_id = None
                current_answer_for_refinement = refined_response_text
                try:
                    refinement_instruction = self.create_refinement_message(critique_text)
                    normalized_history = self._normalize_history(conversation_history)
                    full_refinement_user_message = (
                        f"Original User Query:\n{original_user_query}\n\n"
                        f"Conversation History:\n{self._format_conversation_history(normalized_history)}\n\n"
                        f"My Previous Answer (which was critiqued):\n{current_answer_for_refinement}\n\n"
                        f"{refinement_instruction}"
                    )
                    refinement_messages = [
                        {"role": "system", "content": agent_system_prompt}, # Use main system prompt
                        {"role": "user", "content": full_refinement_user_message}
                    ]
                    
                    # Apply overrides for refinement LLM call
                    final_refinement_llm_config = self.reflection_llm_config.copy()
                    if llm_config_override:
                        final_refinement_llm_config.update(llm_config_override)

                    params_refine = LLMCallParams.create(
                        messages=refinement_messages, 
                        call_type=LLMCallType.REFINEMENT_PHASE, 
                        llm_config=final_refinement_llm_config, 
                        parent_call_id=ctx.get('call_id'), 
                        stream=True, 
                        agent_name=self.name,
                        conversation_id=ctx.get('conversation_id'),
                        message_id=ctx.get('message_id')
                    )
                    
                    # Add timeout for refinement LLM calls
                    refinement_timeout = 600.0  # 10 minutes timeout for refinement (extended for deep research)
                    logger.debug(f"Starting refinement LLM call with {refinement_timeout}s timeout")
                    
                    try:
                        refinement_stream, refinement_llm_call_id = await asyncio.wait_for(
                            self._execute_llm_call(params_refine), 
                            timeout=refinement_timeout
                        )

                        async for llm_chunk in refinement_stream:
                            if llm_chunk.choices and llm_chunk.choices[0].delta and llm_chunk.choices[0].delta.content:
                                content_part = llm_chunk.choices[0].delta.content
                                accumulated_refinement_text += content_part
                                yield StreamChunk(type=ChunkType.REFLECTION_REFINEMENT_DATA, content=content_part, role=MessageRole.ASSISTANT, **ctx)
                                
                    except asyncio.TimeoutError:
                        error_msg = f"Refinement attempt {attempt+1} timed out after {refinement_timeout} seconds"
                        logger.error(f"Agent '{self.name}': {error_msg}")
                        if refinement_llm_call_id:
                            self.call_tracker.end_call(call_id=refinement_llm_call_id, error=error_msg)
                        continue  # Try next attempt if available
                    
                    if refinement_llm_call_id: self.call_tracker.end_call(call_id=refinement_llm_call_id, result=CallResult.success(f"Refinement LLM attempt {attempt+1} processed"))
                    if not accumulated_refinement_text: logger.warning(f"Refinement attempt {attempt+1} produced no content."); continue # Try next attempt if no content
                        
                    refined_response_text = accumulated_refinement_text.strip()
                    
                    # Re-critique the refined answer
                    yield StreamChunk(type=ChunkType.SYSTEM, content="Re-critiquing refined answer...", role=MessageRole.SYSTEM, **ctx)
                    accumulated_recritique_json = ""
                    recritique_llm_call_id = None
                    try:
                        recritique_prompt_template = self.reflection_prompt_template
                        # Normalize history from HistoryMessage objects to dictionaries
                        normalized_history_recrit = self._normalize_history(conversation_history)
                        formatted_recritique_user_message = recritique_prompt_template.format(original_user_query=original_user_query, conversation_history_text=self._format_conversation_history(normalized_history_recrit), agent_answer=refined_response_text)
                        recritique_messages = [
                            {"role": "system", "content": agent_system_prompt}, # Use main system prompt
                            {"role": "user", "content": formatted_recritique_user_message}
                        ]
                        
                        # Apply overrides for re-critique LLM call
                        final_recritique_llm_config = self.reflection_llm_config.copy()
                        if llm_config_override:
                            final_recritique_llm_config.update(llm_config_override)

                        params_recrit = LLMCallParams.create(
                            messages=recritique_messages, 
                            call_type=LLMCallType.REFLECTION_PHASE, 
                            llm_config=final_recritique_llm_config, 
                            parent_call_id=ctx.get('call_id'), 
                            response_format={"type": "json_object"}, 
                            stream=True, 
                            agent_name=self.name,
                            conversation_id=ctx.get('conversation_id'),
                            message_id=ctx.get('message_id')
                        )
                        
                        # Add timeout for re-critique LLM calls  
                        recritique_timeout = 600.0  # 10 minutes timeout for re-critique (extended for deep research)
                        logger.debug(f"Starting re-critique LLM call with {recritique_timeout}s timeout")
                        
                        try:
                            recritique_stream, recritique_llm_call_id = await asyncio.wait_for(
                                self._execute_llm_call(params_recrit), 
                                timeout=recritique_timeout
                            )
                            
                            async for recrit_chunk in recritique_stream:
                                if recrit_chunk.choices and recrit_chunk.choices[0].delta and recrit_chunk.choices[0].delta.content:
                                    accumulated_recritique_json += recrit_chunk.choices[0].delta.content
                                    # Optionally stream RELECTION_CRITIQUE_DATA here for the re-critique
                                    
                        except asyncio.TimeoutError:
                            error_msg = f"Re-critique timed out after {recritique_timeout} seconds"
                            logger.error(f"Agent '{self.name}': {error_msg}")
                            if recritique_llm_call_id:
                                self.call_tracker.end_call(call_id=recritique_llm_call_id, error=error_msg)
                            # Mark as adequate to avoid infinite loops on timeout
                            is_adequate = True
                            yield StreamChunk(type=ChunkType.SYSTEM, content="Re-critique timed out. Marking refined answer as adequate.", role=MessageRole.SYSTEM, **ctx)
                            continue  # Skip to next iteration or end
                            
                        if not accumulated_recritique_json: raise ValueError("Re-critique LLM stream returned no content.")
                        cleaned_recrit_json = self._cleanup_json_response(accumulated_recritique_json)
                        recritique_data = json.loads(cleaned_recrit_json)
                        is_adequate = recritique_data.get("adequate", False)
                        critique_text = recritique_data.get("critique", critique_text)
                        if recritique_llm_call_id: self.call_tracker.end_call(call_id=recritique_llm_call_id, result=CallResult.success("Re-critique LLM stream processed"))
                        yield StreamChunk(type=ChunkType.SYSTEM, content=f"Re-critique complete. Adequate: {is_adequate}. Critique: {critique_text}", role=MessageRole.SYSTEM, **ctx)
                    except Exception as e_recrit:
                        logger.error(f"Error during re-critique (attempt {attempt+1}): {e_recrit}", exc_info=True)
                        if recritique_llm_call_id: self.call_tracker.end_call(call_id=recritique_llm_call_id, error=str(e_recrit))
                        # If re-critique fails, we might proceed with the current refined_response_text but keep previous adequacy status or mark as error
                        # For now, let's assume if re-critique fails, adequacy remains from before this refinement. Or error out this attempt.
                        final_error_message = final_error_message or f"Failed to re-critique refined answer on attempt {attempt+1}."
                        # Let's break the refinement loop if re-critique itself errors badly to avoid using a possibly bad refined answer.
                        break 
                except Exception as e_refine:
                    logger.error(f"Error during refinement attempt {attempt+1}: {e_refine}", exc_info=True)
                    if refinement_llm_call_id: self.call_tracker.end_call(call_id=refinement_llm_call_id, error=str(e_refine))
                    if attempt == max_attempts - 1: final_error_message = f"Error in final refinement attempt: {str(e_refine)}"
                    continue # Try next attempt
                yield StreamChunk(type=ChunkType.SYSTEM, content=f"Refinement attempt {attempt + 1} ended.", role=MessageRole.SYSTEM, **ctx)
                if is_adequate: break 
        
        reflection_outcome = ReflectionOutcome(is_adequate=is_adequate, critique=critique_text, refined_response=refined_response_text if refined_response_text != agent_answer_to_reflect_on else None, error=final_error_message)
        yield StreamChunk(type=ChunkType.REFLECTION_RESULT, result=reflection_outcome.model_dump(), role=MessageRole.SYSTEM, **ctx)
        yield StreamChunk(type=ChunkType.REFLECTION_END, role=MessageRole.SYSTEM, **ctx)

    async def _process_reflection(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        agent_answer: str,
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> ReflectionOutcome:
        """
        Processes reflection in a non-streaming way by aggregating from _stream_reflection.
        """
        final_outcome: Optional[ReflectionOutcome] = None
        async for chunk in self._stream_reflection(
            original_user_query, 
            conversation_history, 
            agent_answer, 
            execution_context, 
            llm_config_override=llm_config_override
        ):
            if chunk.type == ChunkType.REFLECTION_RESULT and chunk.result:
                if isinstance(chunk.result, dict):
                    final_outcome = ReflectionOutcome(**chunk.result)
                else:
                    logger.error("REFLECTION_RESULT chunk.result was not a dict")
                    final_outcome = ReflectionOutcome(is_adequate=False, error="Internal: REFLECTION_RESULT format error.")
                break
            elif chunk.type == ChunkType.ERROR and chunk.error: # Generic error from stream
                err_msg = chunk.error.get("message") if isinstance(chunk.error, dict) else str(chunk.error)
                final_outcome = ReflectionOutcome(is_adequate=False, error=err_msg)
                break
            # Handle cases where config was missing from _stream_reflection
            elif chunk.type == ChunkType.ERROR and chunk.error and chunk.error.get("message") == "Reflection configuration missing.":
                final_outcome = ReflectionOutcome(is_adequate=True, error="Reflection configuration missing.") # Treat as adequate if cannot reflect
                break
            elif chunk.type == ChunkType.SYSTEM and chunk.content == "Reflection not enabled.": # From public reflect method
                final_outcome = ReflectionOutcome(is_adequate=True, error="Reflection not enabled.")
                break

        if final_outcome:
            return final_outcome
        else:
            logger.error(f"Agent '{self.name}': _stream_reflection did not yield a final outcome/error.")
            return ReflectionOutcome(is_adequate=False, error="Internal error: Failed to retrieve reflection outcome.")

    def reflect(
        self,
        original_user_query: str,
        conversation_history: List[Dict[str, Any]],
        agent_answer: str,
        execution_context: Dict[str, Any],
        stream: bool = True,
        llm_config_override: Optional[Dict] = None
    ) -> Union[AsyncGenerator[StreamChunk, None], Coroutine[Any, Any, ReflectionOutcome]]:
        """
        Public API method for reflection.
        If stream=True, returns an AsyncGenerator of StreamChunk objects from _stream_reflection.
        If stream=False, returns a coroutine that when awaited gives a single ReflectionOutcome object.
        """
        self._ensure_initialized()

        if not self.is_reflection_enabled(): 
            outcome = ReflectionOutcome(is_adequate=True, error="Reflection not enabled.") 
            if not stream:
                # Return a coroutine that returns the outcome
                async def return_outcome():
                    return outcome
                return return_outcome()
            # Return async generator
            return self._create_skip_reflection_stream(outcome, execution_context)

        if stream:
            # Return the async generator directly
            return self._stream_reflection(
                original_user_query, 
                conversation_history, 
                agent_answer, 
                execution_context,
                llm_config_override=llm_config_override
            )
        else:
            # Return a coroutine for the non-streaming result
            return self._process_reflection(
                original_user_query, 
                conversation_history, 
                agent_answer, 
                execution_context,
                llm_config_override=llm_config_override
            )

    async def _create_skip_reflection_stream(self, outcome: ReflectionOutcome, execution_context: Dict[str, Any]) -> AsyncGenerator[StreamChunk, None]:
        """Create a simple async generator for when reflection is skipped."""
        yield StreamChunk(type=ChunkType.SYSTEM, content="Reflection not enabled.", role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.REFLECTION_RESULT, result=outcome.model_dump(), role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.REFLECTION_END, role=MessageRole.SYSTEM, **execution_context) # Ensure END chunk

    # --- Helper methods from before --- 
    # _get_critique and _get_refined_answer are now effectively superseded by _stream_reflection's logic
    # but create_refinement_message, get_max_reflection_attempts, is_reflection_enabled are still useful.

    def create_refinement_message(self, critique: str) -> str:
        return DEFAULT_REFINEMENT_PROMPT.format(critique=critique)
    
    def get_max_reflection_attempts(self) -> int:
        if not self.config.enable_self_reflection or not self.config.reflection_config:
            return 0 # If not configured, 0 attempts
        return self.config.reflection_config.max_reflection_attempts or 0 # Default to 0 if None
    
    def is_reflection_enabled(self) -> bool:
        return (
            self.config.enable_self_reflection and 
            self.config.reflection_config is not None and
            self.config.reflection_config.llm_config is not None # Also check llm_config exists
        )

    @cached_property
    def reflection_llm_config(self) -> Optional[Dict[str, Any]]:
        if self.config.enable_self_reflection:
            if not self.config.reflection_config or not self.config.reflection_config.llm_config:
                logger.error(f"Reflection enabled for agent '{self.name}' but reflection_config.llm_config is missing.")
                return None
            return self.config.reflection_config.llm_config
        return None

    @cached_property
    def reflection_prompt_template(self) -> str:
        if not self.config.enable_self_reflection:
            logger.warning(f"Attempted to get reflection_prompt_template, but reflection not enabled for agent '{self.name}'.")
        elif not self.config.reflection_config:
            logger.warning(f"Reflection enabled for agent '{self.name}' but reflection_config is missing. Returning default.")
            
        template = (
            self.config.reflection_config.prompt_template 
            if self.config.reflection_config and self.config.reflection_config.prompt_template 
            else DEFAULT_SELF_REFLECTION_PROMPT
        )
        return template

    # _cleanup_json_response and _format_conversation_history are assumed to be available from BaseAgent via self.
    # _ensure_initialized from BaseAgent.
    # Remove _create_reflection_summary if not used by streaming path yielding individual step summaries.
    # The new _stream_reflection focuses on data and final outcome.

    # --- Refinement Methods ---
    
    def create_refinement_message(self, critique: str) -> str:
        """
        Create a refinement message from a critique.
        
        Args:
            critique: The critique from reflection
            
        Returns:
            Formatted refinement message to inject into conversation
        """
        return DEFAULT_REFINEMENT_PROMPT.format(critique=critique)
    
    def should_continue_refinement(self, attempt: int, max_attempts: int) -> bool:
        """
        Determine if we should continue the refinement process.
        
        Args:
            attempt: Current refinement attempt number (1-based)
            max_attempts: Maximum allowed refinement attempts
            
        Returns:
            True if we should continue refining, False if we should stop
        """
        return attempt < max_attempts
    
    def get_max_reflection_attempts(self) -> int:
        """
        Get the maximum number of reflection attempts configured for this agent.
        
        Returns:
            Maximum reflection attempts from config, defaults to 1
        """
        if not self.config.enable_self_reflection or not self.config.reflection_config:
            return 1
        return self.config.reflection_config.max_reflection_attempts or 1
    
    def is_reflection_enabled(self) -> bool:
        """Check if reflection is enabled and properly configured."""
        return (
            self.config.enable_self_reflection and 
            self.config.reflection_config is not None
        )

    @cached_property
    def reflection_llm_config(self) -> Optional[Dict[str, Any]]:
        """Get reflection LLM config if reflection is enabled."""
        if self.config.enable_self_reflection:
            if not self.config.reflection_config or not self.config.reflection_config.llm_config:
                raise ValueError(f"Reflection enabled for agent '{self.name}' but reflection_config.llm_config is missing.")
            return self.config.reflection_config.llm_config
        return None

    @cached_property
    def reflection_prompt_template(self) -> str:
        """Get reflection prompt template. Raises error if reflection not configured."""
        if not self.config.enable_self_reflection:
            raise RuntimeError(f"Attempted to get reflection_prompt_template, but reflection is not enabled for agent '{self.name}'.")
        if not self.config.reflection_config:
            raise ValueError(f"Reflection enabled for agent '{self.name}' but reflection_config is missing.")
            
        template = self.config.reflection_config.prompt_template
        if template:
            return template
        return DEFAULT_SELF_REFLECTION_PROMPT

    def _create_reflection_summary(self, full_text: str) -> str:
        """Create a reflection summary from the full thinking text."""
        reflection_summary = "Reflection complete."
        if full_text:
            # Create a brief summary from the reflection content
            summary_text = full_text.strip()
            reflection_summary = summary_text[:100] + "..." if len(summary_text) > 100 else summary_text
        try:
            parsed_data = json.loads(full_text)
            is_adequate = parsed_data.get("adequate", False)
            critique = parsed_data.get("critique")
            reflection_summary = f"Adequate: {is_adequate}" + (f" - {critique}" if critique else "")
        except json.JSONDecodeError:
            logger.warning(f"Could not parse reflection JSON for summary for '{self.name}'")
        return reflection_summary 