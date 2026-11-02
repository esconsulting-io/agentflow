"""Ephemeral Standard tools derived from a run's resources and active workflow."""

from collections.abc import Mapping
import hashlib
import json
from typing import Any

from sqlalchemy import text

from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.retrieval_mode import KB_RETRIEVAL_TOOL_NAMES, RetrievalMode, resolve_retrieval_mode
from framework.registry import tool_registry
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
from framework.services.tool_service import ToolData, ToolService
from framework.tools.catalog import RUN_RESOURCE_TOOL_LABELS
from framework.utils.db_session import session_scope


def run_tool_names(context: RuntimeContext | None, *, configured_retrieval_mode: RetrievalMode) -> set[str]:
    if context is None:
        return set()
    labels = set()
    if context.goal_mode_active:
        labels.add("Active goal")
    if context.knowledge_bases:
        labels.add("Run knowledge bases")
    if context.skills:
        labels.add("Run skills")
    if context.artifacts:
        labels.add("Run artifacts")
    names = {name for name, reasons in RUN_RESOURCE_TOOL_LABELS.items() if labels.intersection(reasons)}
    if resolve_retrieval_mode(configured_retrieval_mode, context.retrieval_mode) == "automatic":
        names.difference_update(KB_RETRIEVAL_TOOL_NAMES)
    return names


def run_tool_fingerprint(tool: ToolData) -> str:
    """Pin code identity and tenant execution policy, excluding display metadata."""
    payload = {
        "id": tool.id,
        "name": tool.name,
        "source": tool.source,
        "description": tool.description,
        "function_code": tool.function_code,
        "configuration": {key: value for key, value in tool.configuration.items() if key != "display_name"},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def load_run_tool_catalog() -> dict[str, ToolData]:
    """One read, no persisted grants and no external provisioning."""
    return {
        tool.name: tool
        for tool in await ToolService.list_tools_by_names(sorted(RUN_RESOURCE_TOOL_LABELS))
        if tool.source == "system" and tool_registry.get_tool(tool.name) is not None
    }


async def require_active_run_tools(
    db: Any,
    agent_id: str,
    expected: Mapping[str, str],
    *,
    session: Any | None = None,
) -> None:
    """Recheck a trusted run grant under the same locks as assigned tools."""
    if not expected:
        return
    async with session_scope(db, session) as scoped:
        active_agent = await scoped.scalar(
            text("SELECT id FROM agents WHERE id = :id AND is_active = true"), {"id": agent_id}
        )
        tools = await ToolService.list_tools_by_names(sorted(expected), session=scoped)
    live = {
        tool.name: run_tool_fingerprint(tool)
        for tool in tools
        if tool.name in RUN_RESOURCE_TOOL_LABELS and tool.source == "system"
    }
    unavailable = {name for name, fingerprint in expected.items() if live.get(name) != fingerprint}
    if not active_agent:
        unavailable.update(expected)
    if unavailable:
        raise AgentToolAuthorityError(unavailable)
