# pyright: reportAttributeAccessIssue=false
"""The tool definitions and resource catalog a turn offers the agent's model."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.context.tool_context import get_runtime_resources, get_user_id, set_runtime_resources, set_tools
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.retrieval_mode import RetrievalMode, validate_retrieval_tool_access
from framework.tools.catalog import ARTIFACT_CREATOR_TOOL_NAME, MCP_RESOURCE_TOOL_NAMES


@dataclass(frozen=True, slots=True)
class TurnTools:
    """The function definitions a turn sends to the model, their names, and the artifact types the turn binds."""

    definitions: list[dict[str, Any]]
    names: set[str]
    artifact_types: frozenset[str]


class TurnToolsMixin:
    """Mixin resolving the callable catalog of one agent turn."""

    async def resolve_turn_tools(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext,
        response_format: dict[str, Any] | None,
        retrieval_mode: RetrievalMode,
    ) -> TurnTools:
        """Resolve the turn's tool definitions and bind its runtime resources and tool names.

        Binds the run's own resource composition (a delegated run otherwise inherits its parent's), drops MCP tools
        the user cannot see, offers ``create_artifact`` to a structured-output run that may author artifacts, drops
        tools whose required resources are unavailable, and binds the resulting names for prompt blocks.
        """
        set_runtime_resources(None)
        definitions = self._resolve_selected_tool_definitions(selected_tools, request_context=request_context)
        validate_retrieval_tool_access(
            retrieval_mode,
            request_context.knowledge_bases,
            self._tool_names_from_definitions(definitions),
        )
        visible_mcp_tool_names = await self._resolve_user_visible_mcp_tool_names(definitions, user_id=get_user_id())
        from framework.mcp.runtime_tool import McpTool

        definitions = self._filter_mcp_tool_definitions_by_name(
            definitions, visible_mcp_tool_names=visible_mcp_tool_names
        )
        if not any(
            isinstance(self.tool_manager.get_tool(name), McpTool)
            for name in self._tool_names_from_definitions(definitions)
        ):
            definitions = [
                definition
                for definition in definitions
                if not self._tool_names_from_definitions([definition]).intersection(set(MCP_RESOURCE_TOOL_NAMES))
            ]
        names = self._tool_names_from_definitions(definitions)
        artifact_types = await self.bind_runtime_artifact_types(
            request_context,
            tool_names=frozenset(names),
            omit_unavailable_producers=selected_tools is None,
        )
        # Structured output bypasses inline artifact tags, so a run that may author artifacts and made no
        # explicit tool selection is offered create_artifact as its only creation path.
        if (
            selected_tools is None
            and artifact_types
            and self._structured_output(response_format)
            and ARTIFACT_CREATOR_TOOL_NAME not in names
            and self._run_tool_candidates
            and ARTIFACT_CREATOR_TOOL_NAME in self._run_tool_candidates
        ):
            definitions = [
                *definitions,
                *self.tool_manager.get_filtered_tool_definitions(tool_filter=[ARTIFACT_CREATOR_TOOL_NAME]),
            ]
            names = self._tool_names_from_definitions(definitions)
        runtime_resources = get_runtime_resources()
        if runtime_resources is not None and runtime_resources.unavailable_tool_names:
            definitions = [
                definition
                for definition in definitions
                if not self._tool_names_from_definitions([definition]).intersection(
                    runtime_resources.unavailable_tool_names
                )
            ]
            names = self._tool_names_from_definitions(definitions)
        set_tools(names)
        return TurnTools(definitions=definitions, names=names, artifact_types=artifact_types)
