"""
Agent Capabilities Module - AI Capabilities and Knowledge Base Management

This module provides AI capabilities and knowledge base management for agents.

Key Responsibilities:
- Core AI capabilities (plan, retrieve, reason, reflect)
- Capability configuration and management
- Knowledge base registration and management
- Direct capability execution with streaming
"""

import json
from collections.abc import AsyncIterator
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.utils.kwargs_utils import build_call_id, build_llm_overrides_simple
from framework.utils.serialization import json_serialize_fallback

logger = get_logger()


class AgentCapabilities:
    """
    Mixin class providing AI capabilities and knowledge base management for agents.

    This class handles:
    - Core AI capabilities (planning, retrieval, reasoning, reflection)
    - Capability configuration and status
    - Knowledge base registration and listing
    - Direct capability execution with proper streaming
    """

    def get_capabilities(self) -> dict[str, bool]:
        """
        Get agent capabilities with safe fallback.

        Returns:
            Dictionary of capability flags
        """
        try:
            return {
                "retrieval": getattr(self.config, "enable_retrieval", False),
                "planning": getattr(self.config, "enable_planning", False),
                "reasoning": getattr(self.config, "enable_reasoning", False),
                "reflection": getattr(self.config, "enable_reflection", False),
            }
        except Exception as e:
            logger.warning(f"Failed to get capabilities for agent '{self.name}': {e}")
            return {
                "retrieval": False,
                "planning": False,
                "reasoning": False,
                "reflection": False,
            }

    async def plan(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute planning capability directly.

        Args:
            query: The user query to plan for
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the planning execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request

        Yields:
            Events from planning execution
        """
        # Get the planning tool directly and call it
        tool = self.tool_manager.get_tool("planning")
        if tool is None:
            raise ValueError("Planning tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        # Pass UI overrides into tool context for LLM config
        llm_config_override = build_llm_overrides_simple(
            model=model_override, temperature=temperature_override
        )

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("planning"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=(
                {"llm_config_override": llm_config_override}
                if llm_config_override
                else {}
            ),
        ):
            yield event

    async def retrieve(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute retrieval capability directly.

        Args:
            query: The user query to retrieve information for
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the retrieval execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)

        Yields:
            Events from retrieval execution
        """
        # Get the retrieval tool directly and call it
        tool = self.tool_manager.get_tool("retrieval")
        if tool is None:
            raise ValueError("Retrieval tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("retrieval"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
        ):
            yield event

    async def reason(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute reasoning capability directly.

        Args:
            query: The user query to reason about
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the reasoning execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request

        Yields:
            Events from reasoning execution
        """
        # Get the reasoning tool directly and call it
        tool = self.tool_manager.get_tool("reasoning")
        if tool is None:
            raise ValueError("Reasoning tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        # Pass UI overrides into tool context for LLM config
        llm_config_override = build_llm_overrides_simple(
            model=model_override, temperature=temperature_override
        )

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("reasoning"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=(
                {"llm_config_override": llm_config_override}
                if llm_config_override
                else {}
            ),
        ):
            yield event

    async def reflect(
        self,
        response: str,
        original_query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute reflection capability directly.

        Args:
            response: The response to reflect on
            original_query: The original user query
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the reflection execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request

        Yields:
            Events from reflection execution
        """
        # Get the reflection tool directly and call it
        tool = self.tool_manager.get_tool("reflection")
        if tool is None:
            raise ValueError("Reflection tool not found")

        arguments = {
            "response": response,
            "original_query": original_query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        # Pass UI overrides into tool context for LLM config
        llm_config_override = build_llm_overrides_simple(
            model=model_override, temperature=temperature_override
        )

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("reflection"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=(
                {"llm_config_override": llm_config_override}
                if llm_config_override
                else {}
            ),
        ):
            yield event

    # --- Knowledge Base Management ---

    async def register_knowledge_base(self, knowledge_base) -> None:
        """
        Register a knowledge base with this agent.

        Args:
            knowledge_base: KnowledgeBase instance to register with this agent
        """
        # Import here to avoid circular dependency
        from framework.knowledge.knowledge_base import KnowledgeBase

        # Validate that it's a KnowledgeBase instance
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(
                f"Expected KnowledgeBase instance, got {type(knowledge_base)}"
            )

        # Register by name
        name = knowledge_base.name
        if name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(name)

    def list_knowledge_bases(self) -> list[str]:
        """
        List knowledge bases available to this agent.

        Returns:
            List of KB names
        """
        try:
            # If agent has specific KBs registered, return those
            if self._registered_knowledge_bases:
                return self._registered_knowledge_bases.copy()

            # Otherwise return all global KBs
            try:
                from framework.knowledge.knowledge_base import KnowledgeBase

                all_kbs = KnowledgeBase.list()
                return [kb.name for kb in all_kbs if hasattr(kb, "name")]
            except ImportError:
                logger.debug("KnowledgeBase module not available")
                return []
            except Exception as e:
                logger.warning(f"Failed to retrieve global knowledge bases: {e}")
                return []
        except Exception as e:
            logger.warning(
                f"Failed to list knowledge bases for agent '{self.name}': {e}"
            )
            return []
