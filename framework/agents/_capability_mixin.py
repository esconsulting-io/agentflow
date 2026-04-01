"""Agent capability methods — plan, retrieve, reflect, call_tool, knowledge bases."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.models.executable import Event, ExecutionContext, annotate_llmobs_span, start_llmobs_span
from framework.utils.kwargs_utils import build_call_id, build_llm_overrides_simple

if TYPE_CHECKING:
    from framework.tools.tool import Tool


class CapabilityMixin:
    """Mixin providing plan/retrieve/reflect/call_tool and knowledge base methods."""

    async def register_knowledge_base(self, knowledge_base) -> None:
        """Register a knowledge base."""
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(f"Expected KnowledgeBase instance, got {type(knowledge_base)}")
        if knowledge_base.name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(knowledge_base.name)

    def list_knowledge_bases(self) -> list[str]:
        """List available knowledge bases."""
        return self._registered_knowledge_bases.copy()

    async def _run_capability(
        self,
        capability_name: str,
        arguments: dict[str, Any],
        *,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """Execute a capability tool by name with standard argument threading."""
        tool = self.tool_manager.get_tool(capability_name)
        if tool is None:
            raise ValueError(f"{capability_name.capitalize()} tool not found")

        llm_config_override = build_llm_overrides_simple(
            model=model_override,
            temperature=temperature_override,
        )

        async for event in tool.run(
            input=json.dumps(arguments),
            call_id=call_id or build_call_id(capability_name),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=({"llm_config_override": llm_config_override} if llm_config_override else {}),
        ):
            yield event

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
        """Execute planning capability."""
        _plan_handle = start_llmobs_span(
            "task",
            name="agent.plan",
            ml_app=os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or getattr(self, "name", "agent"),
            session_id=conversation_id or root_call_id or call_id,
            input_data=query,
            tags={"capability": "planning", "agent.name": getattr(self, "name", "unknown")},
        )
        try:
            async for event in self._run_capability(
                "planning",
                {"query": query, "conversation_history": conversation_history or [], "agent_name": self.name},
                call_id=call_id,
                verbose=verbose,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=conversation_history,
                model_override=model_override,
                temperature_override=temperature_override,
            ):
                yield event
        except Exception:
            _plan_handle.close(exc_info=(None, None, None))
            raise
        else:
            annotate_llmobs_span(span=_plan_handle.span, tags={"capability": "planning", "status": "completed"})
            _plan_handle.close()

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
        """Execute retrieval capability."""
        _retrieve_handle = start_llmobs_span(
            "retrieval",
            name="agent.retrieve",
            ml_app=os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or getattr(self, "name", "agent"),
            session_id=conversation_id or root_call_id or call_id,
            input_data=query,
            tags={"capability": "retrieval", "agent.name": getattr(self, "name", "unknown")},
        )
        try:
            async for event in self._run_capability(
                "retrieval",
                {"query": query, "conversation_history": conversation_history or [], "agent_name": self.name},
                call_id=call_id,
                verbose=verbose,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=conversation_history,
            ):
                yield event
        except Exception:
            _retrieve_handle.close(exc_info=(None, None, None))
            raise
        else:
            annotate_llmobs_span(span=_retrieve_handle.span, tags={"capability": "retrieval", "status": "completed"})
            _retrieve_handle.close()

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
        """Execute reflection capability."""
        _reflect_handle = start_llmobs_span(
            "task",
            name="agent.reflect",
            ml_app=os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or getattr(self, "name", "agent"),
            session_id=conversation_id or root_call_id or call_id,
            input_data=f"query={original_query}",
            tags={"capability": "reflection", "agent.name": getattr(self, "name", "unknown")},
        )
        try:
            async for event in self._run_capability(
                "reflection",
                {
                    "response": response,
                    "original_query": original_query,
                    "conversation_history": conversation_history or [],
                    "agent_name": self.name,
                },
                call_id=call_id,
                verbose=verbose,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=conversation_history,
                model_override=model_override,
                temperature_override=temperature_override,
            ):
                yield event
        except Exception:
            _reflect_handle.close(exc_info=(None, None, None))
            raise
        else:
            annotate_llmobs_span(span=_reflect_handle.span, tags={"capability": "reflection", "status": "completed"})
            _reflect_handle.close()

    async def call_tool(
        self, tool_or_name: str | Tool, arguments: dict[str, Any], context: ExecutionContext | None = None
    ) -> AsyncIterator[Event]:
        """Call a tool and stream its events."""
        self._ensure_initialized()
        if isinstance(tool_or_name, str):
            tool = self.tool_manager.get_tool(tool_or_name)
            if tool is None:
                raise ValueError(f"Tool '{tool_or_name}' not found. Available tools: {self.list_tools()}")
        else:
            tool = tool_or_name
        tool_name = tool.name
        if context is None:
            context = ExecutionContext(
                call_id=build_call_id(f"tool_{tool_name}"),
                stream=True,
                verbose=False,
                conversation_history=[],
            )

        async for event in tool.run(
            input=json.dumps(arguments),
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=getattr(context, "conversation_history", []),
        ):
            yield event
