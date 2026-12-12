from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from html import escape
from typing import Any, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from framework.context.tool_context import get_auth_principal
from framework.database.base import EXPERIMENT_ORIGIN_TYPE, PromptBlockDefinition
from framework.database.proposed_assignments import active_proposed_setup
from framework.domain_errors import DomainOperationError
from framework.evals.context import active_eval_environment
from framework.evals.reference import eval_environment_now
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.scoped_runtime import merge_runtime_effective_settings
from framework.extensions.request_profiles import (
    RequestUserProfile,
    request_user_profile_provider_registry,
)
from framework.identity.principal import AuthenticatedPrincipal
from framework.logging.enhanced_logger import get_logger
from framework.models.inline_prompt_block import InlinePromptBlock
from framework.personalization import extract_personalization
from framework.prompts.catalog import append_prompt_block_ids, build_agent_prompt_block_catalog
from framework.services.conversation_service import ConversationService
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.settings_service import get_settings_service

logger = get_logger()


async def load_user_settings(user_id: str, *, session: AsyncSession | None = None) -> dict[str, Any]:
    """Load the canonical merged user settings document."""
    settings_service = await get_settings_service()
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
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise ValueError(f"Conversation '{conversation_id}' does not exist")
    if conversation.origin_type == EXPERIMENT_ORIGIN_TYPE or active_eval_environment() is not None:
        return {"memory_enabled": False, "chat_search_enabled": False}
    return await load_run_memory_capabilities(user_id, get_auth_principal())


def _extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract personalization data from user settings, or None if absent."""
    return extract_personalization(user_settings)


async def fetch_user_profile() -> RequestUserProfile | None:
    """Best-effort request enrichment through the configured extension provider."""
    provider = request_user_profile_provider_registry.get()
    if provider is None:
        return None
    try:
        profile = await provider()
        if profile is not None and not isinstance(profile, RequestUserProfile):
            raise TypeError("request user-profile providers must return RequestUserProfile or None")
    except Exception:  # noqa: BLE001 - request profile enrichment is optional and provider failures are logged
        logger.debug("Failed to load user profile", exc_info=True)
        return None
    return profile


async def load_prompt_configs(user_id: str | None) -> dict[str, Any]:
    """Load effective prompt configs (defaults + user overrides) for a user."""
    prompt_config_service = await get_prompt_config_service()
    return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)


def build_request_context(
    *,
    current_user,
    user_settings: dict[str, Any],
    user_timezone: str | None,
    user_profile: RequestUserProfile | None = None,
    prompt_configs: dict[str, Any] | None = None,
    session_context: dict[str, Any] | None = None,
) -> RuntimeContext:
    """Build per-request context used for system prompt injection."""
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_company=current_user.tenant_name,
        user_timezone=user_timezone,
        memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        chat_search_enabled=user_settings["capabilities"]["chatSearchEnabled"],
        budget_context=current_user.runtime_budget_context,
    )
    if current_user.name:
        request_context.user_name = current_user.name
    if current_user.email:
        request_context.user_email = current_user.email

    if user_profile is not None:
        if user_profile.title:
            request_context.user_title = user_profile.title
        if user_profile.department:
            request_context.user_department = user_profile.department
        if user_profile.is_manager:
            request_context.user_is_manager = True

    # Personalization hydrates the direct invocation's ``current_user`` block.
    # ``RuntimeContext.for_child_agent`` removes it before delegated execution.
    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        request_context.personalization = personalization_data

    if prompt_configs:
        request_context.prompt_configs = prompt_configs

    if isinstance(session_context, dict) and session_context:
        request_context.artifact_viewer_id = session_context.get("artifact_viewer_id")
        for namespace, raw in session_context.items():
            if not isinstance(raw, dict):
                continue
            renderer = _SESSION_CONTEXT_RENDERERS.get(namespace)
            if renderer is None:
                # Unknown namespace from the SPA; skip but log once per key
                # so operators notice new fields that aren't wired into a
                # renderer yet. Can't raise — that would break rollout when
                # the SPA ships a new key before agentflow knows about it.
                logger.debug(f"session_context: no renderer for namespace '{namespace}'; skipping")
                continue
            rendered = renderer(raw)
            if rendered:
                request_context.add_runtime_prompt_block(namespace, rendered)

    return request_context


def render_local_date_context(timezone_name: str, *, eval_environment: str | None) -> str | None:
    """The user's calendar date when this turn was sent, for the turn's own user message.

    Turn anchors are UTC (``<sent_at utc>``), so late evening in the Americas already reads as tomorrow; relative
    dates ("tomorrow", "Friday") must be worked out from this local date instead. The block is persisted with the
    turn, so every later rebuild of that turn renders the same date.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown client timezone; no local date on the turn", event="prompt.local_date.unknown_zone")
        return None
    today = eval_environment_now(eval_environment).astimezone(zone).date()
    return f'<local_date timezone="{escape(timezone_name)}">{today.strftime("%A")}, {today.isoformat()}</local_date>'


def _prompt_escape(value: Any) -> str:
    """Escape client-provided scalar values before rendering XML-ish prompt context."""
    return escape(str(value))


def _render_page_context(data: dict[str, Any]) -> str | None:
    """Render the 'page' session context key into an XML-ish prompt block."""
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id.strip():
        return None

    page_label = data.get("page_label", page_id)
    lines: list[str] = ["<page_context>"]
    lines.append(f"  page: {_prompt_escape(page_label)} ({_prompt_escape(page_id)})")

    route = data.get("route")
    if isinstance(route, dict):
        path = route.get("path", "")
        query = route.get("query")
        if isinstance(query, dict) and query:
            qs = "&amp;".join(f"{_prompt_escape(k)}={_prompt_escape(v)}" for k, v in query.items())
            lines.append(f"  route: {_prompt_escape(path)}?{qs}")
        elif path:
            lines.append(f"  route: {_prompt_escape(path)}")

    docs_url = data.get("docs_url")
    if isinstance(docs_url, str) and docs_url.strip():
        lines.append(f"  docs: {_prompt_escape(docs_url.strip())}")

    llm_context = data.get("llm_context")
    if isinstance(llm_context, str) and llm_context.strip():
        lines.append("")
        lines.append(f"  {_prompt_escape(llm_context.strip())}")

    visible_data = data.get("data")
    if isinstance(visible_data, dict) and visible_data:
        lines.append("")
        lines.append("  <visible_data>")
        for key, value in visible_data.items():
            if isinstance(value, list):
                lines.append(f"    {_prompt_escape(key)}: {', '.join(_prompt_escape(v) for v in value)}")
            else:
                lines.append(f"    {_prompt_escape(key)}: {_prompt_escape(value)}")
        lines.append("  </visible_data>")

    lines.append("</page_context>")
    return "\n".join(lines)


def _render_selection_context(data: dict[str, Any]) -> str | None:
    """Render a 'selection' session context key (e.g. selected record/row).

    Expected shape (all fields optional except one identifier):
        {
            "type": "account" | "opportunity" | ...,
            "id": "...",
            "name": "...",
            "fields": {extra key/values to surface},
        }
    """
    type_ = data.get("type")
    id_ = data.get("id")
    if not isinstance(id_, str) or not id_.strip():
        return None
    lines = ["<selection_context>"]
    if isinstance(type_, str) and type_.strip():
        lines.append(f"  type: {_prompt_escape(type_.strip())}")
    lines.append(f"  id: {_prompt_escape(id_.strip())}")
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        lines.append(f"  name: {_prompt_escape(name.strip())}")
    fields = data.get("fields")
    if isinstance(fields, dict) and fields:
        lines.append("  <fields>")
        for k, v in fields.items():
            lines.append(f"    {_prompt_escape(k)}: {_prompt_escape(v)}")
        lines.append("  </fields>")
    lines.append("</selection_context>")
    return "\n".join(lines)


# Namespace → renderer registry for session_context. Frontends can attach
# arbitrary dict-shaped context under a namespace key; the renderer here
# decides how (and whether) it enters the prompt. Unknown namespaces are
# silently skipped with a debug log so adding new fields on the SPA side
# doesn't break agentflow — but operators see them in the logs when they
# forget to register a renderer.
_SESSION_CONTEXT_RENDERERS: dict[str, Any] = {
    "page": _render_page_context,
    "selection": _render_selection_context,
}


def _isolate_evaluation_settings(
    request: Any,
    user_settings: dict[str, Any],
    *,
    is_evaluation: bool,
) -> dict[str, Any]:
    """Exclude the initiator's private context before evaluation prompt preparation."""
    if not is_evaluation:
        return user_settings
    request.session_context = None
    return {
        **user_settings,
        "personalization": None,
        "capabilities": {
            **user_settings["capabilities"],
            "memoryEnabled": False,
            "memoryLearningEnabled": False,
            "chatSearchEnabled": False,
        },
    }


def _prompt_config_for_agent(prompt_configs: Any, agent: Any) -> dict[str, Any] | None:
    if not isinstance(prompt_configs, dict):
        return None
    agent_id = getattr(agent, "_db_agent_id", None)
    if not isinstance(agent_id, str) or not agent_id:
        return None
    config = prompt_configs.get(agent_id)
    return config if isinstance(config, dict) else None


async def load_turn_prompt_configs(user_id: str | None, agent: Any, removals: list[str] | None) -> dict[str, Any]:
    """Load a turn's prompt configs with its removed block IDs dropped from the root agent's composition.

    Every removal must name a block the agent composes; otherwise the turn is refused as invalid.
    """
    prompt_configs = await load_prompt_configs(user_id)
    if not removals:
        return prompt_configs
    config = _prompt_config_for_agent(prompt_configs, agent)
    if config is None:
        raise DomainOperationError("validation", "Prompt block removals require the agent's saved prompt composition")
    missing = sorted(set(removals) - set(config["block_ids"]))
    if missing:
        raise DomainOperationError("validation", f"Cannot remove prompt blocks the agent does not compose: {missing}")
    return {
        **prompt_configs,
        agent._db_agent_id: {
            **config,
            "block_ids": [block_id for block_id in config["block_ids"] if block_id not in removals],
        },
    }


async def compose_candidate_blocks(
    agent: Any,
    prompt_configs_task: Awaitable[dict[str, Any]],
    rows_task: Awaitable[list[PromptBlockDefinition]],
    added: list[InlinePromptBlock],
) -> tuple[dict[str, Any], list[PromptBlockDefinition]]:
    """Place a candidate's added blocks, inline and saved, in the root agent's composition as a save would."""
    prompt_configs, rows = await asyncio.gather(prompt_configs_task, rows_task)
    setup = active_proposed_setup(agent._db_agent_id)
    added_ids = set() if setup is None else set(setup.prompt_block_ids)
    if not added and not added_ids:
        return prompt_configs, rows
    config = _prompt_config_for_agent(prompt_configs, agent)
    if config is None:
        raise DomainOperationError("validation", "Added prompt blocks require the agent's saved prompt composition")
    names = {block.name for block in added}
    if len(names) != len(added) or names.intersection(config["block_ids"]):
        raise DomainOperationError("validation", f"Added prompt blocks need new, distinct names: {sorted(names)}")
    agent_id = agent._db_agent_id
    composed_rows = [row for row in rows if not (row.name in names and row.owner_agent_id == agent_id)]
    composed_rows.extend(
        PromptBlockDefinition(
            **block.model_dump(exclude={"description", "enabled"}),
            description=block.description or "",
            agents=[],
            owner_agent_id=agent_id,
            owner_scope=None,
            available=True,
            revision=1,
        )
        for block in added
    )
    catalog = build_agent_prompt_block_catalog(
        agent_name=agent.name, owner_agent_id=agent_id, role=agent.role, db_prompt_blocks=composed_rows
    )
    block_ids = append_prompt_block_ids(catalog, config["block_ids"], names | added_ids)
    return {**prompt_configs, agent_id: {**config, "block_ids": block_ids}}, composed_rows
