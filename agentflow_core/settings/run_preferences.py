"""Resolve chat preferences and follow-up memory permissions in the current runtime scope."""

from __future__ import annotations

from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.evals.context import active_eval_environment
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_settings
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.settings.reader import SettingsReader


async def load_user_settings(user_id: str, *, session: AsyncSession | None = None) -> dict[str, Any]:
    """Load the canonical merged user settings document."""
    settings_service = SettingsReader()
    if session is None:
        return await settings_service.get_settings(user_id=user_id)
    return await settings_service.get_settings(user_id=user_id, session=session)


class RunMemoryCapabilities(TypedDict):
    memory_enabled: bool
    chat_search_enabled: bool


async def load_run_memory_capabilities(user_id: str, principal: AuthenticatedPrincipal | None) -> RunMemoryCapabilities:
    """Resolve independent saved-memory and history permissions in one settings read."""
    user_settings = merge_runtime_effective_settings(await load_user_settings(user_id), principal)
    return {
        "memory_enabled": user_settings["capabilities"]["memoryEnabled"],
        "chat_search_enabled": user_settings["capabilities"]["chatSearchEnabled"],
    }


async def load_follow_up_memory_capabilities(conversation_id: str, user_id: str | None) -> RunMemoryCapabilities:
    """Refresh current permissions for a wake; evaluation conversations have neither permission."""
    if not user_id:
        raise ValueError("A follow-up turn requires the user it runs as to resolve memory")
    conversation = await ConversationStore(await get_database()).get_conversation(
        conversation_id, scope_partition_key=current_runtime_scope_partition()
    )
    if conversation is None:
        raise ValueError(f"Conversation '{conversation_id}' does not exist")
    if conversation.origin_type == EXPERIMENT_ORIGIN_TYPE or active_eval_environment() is not None:
        return {"memory_enabled": False, "chat_search_enabled": False}
    return await load_run_memory_capabilities(user_id, get_auth_principal())
