"""
Planning capability mixin for agents.

This module provides planning functionality that can be mixed into BaseAgent.
It handles both streaming and non-streaming planning operations.
"""

import json
import asyncio
from typing import Any, Dict, List, Optional, AsyncGenerator, Union, Coroutine
from functools import cached_property

from prompts import DEFAULT_PLANNING_PROMPT
from .models import (
    LLMCallParams, LLMCallType, 
    ChunkType, MessageRole, CallResult, 
    PlanningOutcome, StreamChunk
)
from .enhanced_logger import get_logger

logger = get_logger()


class PlanningMixin:
    """Mixin providing planning capabilities for agents."""
    
    async def _stream_planning(
        self,
        user_query: str,
        history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Internal method to handle the streaming logic for planning, yielding StreamChunk objects.
        Uses the agent's main system prompt.
        """
        if not self.config.enable_planning:
            yield StreamChunk(
                type=ChunkType.SYSTEM,
                content="Planning not enabled.",
                role=MessageRole.SYSTEM,
                **execution_context
            )
            return

        if not self.config.planning_config or not self.planning_llm_config:
            logger.error(f"Planning is enabled for agent '{self.name}' but planning_config or LLM config is missing.")
            yield StreamChunk(
                type=ChunkType.ERROR,
                error={"message": "Planning configuration or LLM config missing.", "type": "ConfigurationError"},
                role=MessageRole.SYSTEM,
                **execution_context
            )
            return

        yield StreamChunk(type=ChunkType.PLANNING_START, role=MessageRole.SYSTEM, **execution_context)
        
        accumulated_json_str = ""
        planning_outcome: Optional[PlanningOutcome] = None
        llm_call_id_for_tracking = None

        try:
            # Normalize history from HistoryMessage objects to dictionaries
            normalized_history = self._normalize_history(history)
            conversation_history_text = self._format_conversation_history(normalized_history)
            planning_task_description = f"User Query to plan for:\\n{user_query}\\n\\nConversation History:\\n{conversation_history_text}"
            
            agent_system_prompt = self.system_prompt 

            planning_messages = [
                {"role": "system", "content": agent_system_prompt},
                {"role": "user", "content": planning_task_description + "\\n\\n" + self.get_planning_prompt_template()}
            ]

            # Apply overrides to LLM config for this specific call
            final_llm_config = self.planning_llm_config.copy()
            if llm_config_override:
                final_llm_config.update(llm_config_override)

            params = LLMCallParams.create(
                messages=planning_messages,
                call_type=LLMCallType.PLANNING_PHASE,
                llm_config=final_llm_config,
                parent_call_id=execution_context.get('call_id'),
                response_format={"type": "json_object"},
                stream=True,
                agent_name=self.name,
                conversation_id=execution_context.get('conversation_id'),
                message_id=execution_context.get('message_id')
            )
            
            # Add timeout specifically for planning LLM calls
            timeout_seconds = 600.0  # 10 minutes timeout for planning (extended for deep research)
            logger.debug(f"Starting planning LLM call with {timeout_seconds}s timeout")
            
            try:
                llm_stream, llm_call_id_for_tracking = await asyncio.wait_for(
                    self._execute_llm_call(params), 
                    timeout=timeout_seconds
                )

                async for llm_chunk in llm_stream:
                    if llm_chunk.choices and llm_chunk.choices[0].delta and llm_chunk.choices[0].delta.content:
                        content_part = llm_chunk.choices[0].delta.content
                        accumulated_json_str += content_part
                        yield StreamChunk(
                            type=ChunkType.PLANNING_DATA,
                            content=content_part,
                            role=MessageRole.ASSISTANT,
                            **execution_context
                        )
            
            except asyncio.TimeoutError:
                error_msg = f"Planning phase timed out after {timeout_seconds} seconds"
                logger.error(f"Agent '{self.name}': {error_msg}")
                planning_outcome = PlanningOutcome(
                    requires_plan=False,
                    thoughts=None,
                    plan_steps=[],
                    error=error_msg
                )
                yield StreamChunk(
                    type=ChunkType.ERROR, 
                    error={"message": error_msg, "type": "TimeoutError"}, 
                    role=MessageRole.SYSTEM, 
                    **execution_context
                )
                if llm_call_id_for_tracking:
                    self.call_tracker.end_call(call_id=llm_call_id_for_tracking, error=error_msg)
                yield StreamChunk(type=ChunkType.PLANNING_END, role=MessageRole.SYSTEM, **execution_context)
                return

            if not accumulated_json_str:
                raise ValueError("Planning LLM stream returned no content.")

            cleaned_json_str = self._cleanup_json_response(accumulated_json_str)
            parsed_data = json.loads(cleaned_json_str)
            planning_outcome = PlanningOutcome(
                requires_plan=parsed_data.get("requires_plan", False),
                thoughts=parsed_data.get("thoughts"),
                plan_steps=parsed_data.get("plan", [])
            )
            yield StreamChunk(
                type=ChunkType.PLANNING_RESULT, 
                result=planning_outcome.model_dump(),
                role=MessageRole.SYSTEM, 
                **execution_context
            )
            if llm_call_id_for_tracking:
                 self.call_tracker.end_call(call_id=llm_call_id_for_tracking, result=CallResult.success("Planning LLM stream processed"))


        except json.JSONDecodeError as e:
            logger.error(f"Agent '{self.name}': Failed to parse JSON from planning LLM stream: {e}. Response: {accumulated_json_str[:200]}", exc_info=True)
            planning_outcome = PlanningOutcome(error=f"Failed to parse planning JSON: {e}", requires_plan=False)
            yield StreamChunk(type=ChunkType.ERROR, error=planning_outcome.model_dump(), role=MessageRole.SYSTEM, **execution_context)
            if llm_call_id_for_tracking: self.call_tracker.end_call(call_id=llm_call_id_for_tracking, error=str(e))

        except Exception as e:
            logger.error(f"Agent '{self.name}': Error in streaming planning execution: {e}", exc_info=True)
            planning_outcome = PlanningOutcome(error=f"Streaming planning failed: {str(e)}", requires_plan=False)
            yield StreamChunk(type=ChunkType.ERROR, error=planning_outcome.model_dump(), role=MessageRole.SYSTEM, **execution_context)
            if llm_call_id_for_tracking: self.call_tracker.end_call(call_id=llm_call_id_for_tracking, error=str(e))
        
        yield StreamChunk(type=ChunkType.PLANNING_END, role=MessageRole.SYSTEM, **execution_context)

    async def _process_planning(
        self,
        user_query: str,
        history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        llm_config_override: Optional[Dict] = None
    ) -> PlanningOutcome:
        """
        Processes planning in a non-streaming way by aggregating results from _stream_planning.
        Returns a single PlanningOutcome.
        """
        final_outcome: Optional[PlanningOutcome] = None
        async for chunk in self._stream_planning(user_query, history, execution_context, llm_config_override=llm_config_override):
            if chunk.type == ChunkType.PLANNING_RESULT and chunk.result:
                final_outcome = PlanningOutcome(**chunk.result) 
                break
            elif chunk.type == ChunkType.ERROR and chunk.error:
                if isinstance(chunk.error, dict):
                    final_outcome = PlanningOutcome(**chunk.error)
                else:
                    final_outcome = PlanningOutcome(error=str(chunk.error), requires_plan=False)
                break 
            elif chunk.type == ChunkType.SYSTEM and chunk.content == "Planning not enabled.":
                 final_outcome = PlanningOutcome(requires_plan=False, thoughts="Planning not enabled.", plan_steps=[])
                 break


        if final_outcome:
            return final_outcome
        else:
            logger.error(f"Agent '{self.name}': _stream_planning did not yield a final outcome/error for non-streaming plan.")
            return PlanningOutcome(error="Internal error: Failed to retrieve planning outcome.", requires_plan=False)

    def plan(
        self,
        user_query: str,
        history: List[Dict[str, Any]],
        execution_context: Dict[str, Any],
        stream: bool = True,
        llm_config_override: Optional[Dict] = None
    ) -> Union[AsyncGenerator[StreamChunk, None], Coroutine[Any, Any, PlanningOutcome]]:
        """
        Public API method for planning.
        If stream=True, returns an AsyncGenerator of StreamChunk objects from _stream_planning.
        If stream=False, returns a coroutine that when awaited gives a single PlanningOutcome object.
        """
        self._ensure_initialized()

        if not self.config.enable_planning:
            outcome = PlanningOutcome(requires_plan=False, thoughts="Planning not enabled.", plan_steps=[])
            if not stream:
                # Return a coroutine that returns the outcome
                async def return_outcome():
                    return outcome
                return return_outcome()
            # Return async generator
            return self._create_skip_planning_stream(outcome, execution_context)

        if stream:
            # Return the async generator directly
            return self._stream_planning(user_query, history, execution_context, llm_config_override=llm_config_override)
        else:
            # Return a coroutine for the non-streaming result
            return self._process_planning(user_query, history, execution_context, llm_config_override=llm_config_override)

    async def _create_skip_planning_stream(self, outcome: PlanningOutcome, execution_context: Dict[str, Any]) -> AsyncGenerator[StreamChunk, None]:
        """Create a simple async generator for when planning is skipped."""
        yield StreamChunk(type=ChunkType.SYSTEM, content="Planning not enabled.", role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.PLANNING_RESULT, result=outcome.model_dump(), role=MessageRole.SYSTEM, **execution_context)
        yield StreamChunk(type=ChunkType.PLANNING_END, role=MessageRole.SYSTEM, **execution_context)

    @cached_property
    def planning_llm_config(self) -> Optional[Dict[str, Any]]:
        """Get planning LLM config if planning is enabled."""
        if self.config.enable_planning:
            if not self.config.planning_config or not self.config.planning_config.llm_config:
                logger.error(f"Planning enabled for agent '{self.name}' but planning_config.llm_config is missing.")
                return None
            return self.config.planning_config.llm_config
        return None

    def get_planning_prompt_template(self) -> str:
        """
        Get the planning prompt template.
        """
        if not self.config.enable_planning:
            logger.warning(f"Attempted to get planning prompt template, but planning is not enabled for agent '{self.name}'. Returning default.")
        if not self.config.planning_config:
            logger.warning(f"Planning enabled for agent '{self.name}' but planning_config is missing. Returning default prompt.")
        
        base_template = (self.config.planning_config.prompt_template 
                         if self.config.planning_config and self.config.planning_config.prompt_template 
                         else DEFAULT_PLANNING_PROMPT)
        return base_template

    def _create_planning_summary(self, full_text: str) -> str:
        """Create a planning summary from the full planning text."""
        planning_summary = "Planning complete."
        try:
            parsed_planning = json.loads(full_text.strip())
            if "thoughts" in parsed_planning and parsed_planning["thoughts"]:
                summary_text = str(parsed_planning["thoughts"])
                planning_summary = summary_text[:200] + "..." if len(summary_text) > 200 else summary_text
            elif "plan" in parsed_planning and parsed_planning["plan"]:
                planning_summary = f"Plan generated with {len(parsed_planning['plan'])} steps."
        except json.JSONDecodeError:
            logger.warning(f"Could not parse JSON for planning summary for '{self.name}'. Raw: {full_text[:100]}...")
            planning_summary = "Planning output generated (unable to parse for summary)."
        return planning_summary 