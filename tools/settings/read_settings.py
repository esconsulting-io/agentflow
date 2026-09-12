"""Context-bounded, read-only access to user and agent settings."""

from __future__ import annotations

import asyncio
from typing import Annotated, Awaitable, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext, tool
from framework.context.tool_context import get_is_tenant_admin, get_knowledge_bases
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.models.agent_models import AgentConfig
from framework.models.prompt_chips import effective_prompt_chips, prompt_chip_source
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.knowledge_base_assignments import runtime_visible_knowledge_base_ids
from framework.services.knowledge_base_scope_service import runtime_visible_knowledge_base_scope
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.settings_service import (
    SETTINGS_SECTION_MODELS,
    SettingsDocument,
    get_settings_service,
)

_TOOL_NAME = "read_settings"
_MAX_SECTION_SELECTORS = 3
_MAX_PATH_SELECTORS = 8
_MAX_SECTION_RESULT_VALUES = 24

SettingsScopeName = Literal["user", "agent"]
UserSettingsSectionName = Literal[
    "general",
    "personalization",
    "appearance",
    "capabilities",
    "model",
    "autocomplete",
]
AgentSettingsSectionName = Literal[
    "profile",
    "response",
    "model",
    "context",
    "prompts",
    "resources",
]
SettingsSectionName = UserSettingsSectionName | AgentSettingsSectionName
AgentId = Annotated[str, Field(strict=True, min_length=1, max_length=128)]
SettingPath = Annotated[
    str,
    Field(strict=True, min_length=3, max_length=128, pattern=r"^[a-z][a-zA-Z0-9]*\.[a-z][a-zA-Z0-9]*$"),
]
SettingsSectionSelectors = Annotated[
    list[SettingsSectionName],
    Field(min_length=1, max_length=_MAX_SECTION_SELECTORS),
]
SettingPathSelectors = Annotated[
    list[SettingPath],
    Field(min_length=1, max_length=_MAX_PATH_SELECTORS),
]

_USER_SETTINGS_SECTIONS: tuple[UserSettingsSectionName, ...] = (
    "general",
    "personalization",
    "appearance",
    "capabilities",
    "model",
    "autocomplete",
)
_USER_SETTING_PATHS_BY_SECTION: dict[UserSettingsSectionName, tuple[str, ...]] = {
    section: tuple(
        f"{section}.{field.alias or field_name}"
        for field_name, field in SETTINGS_SECTION_MODELS[section].model_fields.items()
    )
    for section in _USER_SETTINGS_SECTIONS
}
_USER_SETTING_PATHS = frozenset(path for paths in _USER_SETTING_PATHS_BY_SECTION.values() for path in paths)

_AGENT_SETTINGS_SECTIONS: tuple[AgentSettingsSectionName, ...] = (
    "profile",
    "response",
    "model",
    "context",
    "prompts",
    "resources",
)
_AGENT_SETTING_PATHS_BY_SECTION: dict[AgentSettingsSectionName, tuple[str, ...]] = {
    "profile": (
        "profile.description",
        "profile.icon",
        "profile.iconType",
        "profile.iconColor",
    ),
    "response": (
        "response.voice",
        "response.style",
        "response.verbosity",
    ),
    "model": (
        "model.llmConfig",
        "model.memoryPolicy",
        "model.maxTurns",
        "model.keepMessages",
        "model.enableReflection",
        "model.maxReflectionAttempts",
        "model.reflectionModel",
    ),
    "context": ("context.additionalContext",),
    "prompts": (
        "prompts.promptChips",
        "prompts.promptChipsSource",
        "prompts.blockIds",
        "prompts.configurationSource",
        "prompts.revision",
    ),
    "resources": (
        "resources.toolIds",
        "resources.knowledgeBaseIds",
        "resources.skillIds",
        "resources.artifactIds",
    ),
}
_AGENT_ADMIN_ONLY_PATHS = frozenset(
    {
        "prompts.blockIds",
        "prompts.configurationSource",
        "prompts.revision",
    }
)
_AGENT_SETTING_PATHS = frozenset(path for paths in _AGENT_SETTING_PATHS_BY_SECTION.values() for path in paths)


class SettingsScopeIndex(BaseModel):
    """Compact metadata for one readable settings scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: SettingsScopeName
    section_count: int = Field(ge=1)
    target: Literal["current_user", "active_agent"]


class ReadSettingsScopeIndexResult(BaseModel):
    """Top-level progressive-disclosure entry point."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["scopes"] = "scopes"
    scopes: list[SettingsScopeIndex]


class SettingsSectionIndex(BaseModel):
    """Compact metadata for one readable settings section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: SettingsSectionName
    setting_count: int = Field(ge=1)
    admin_only_setting_count: int = Field(default=0, ge=0)


class ReadSettingsSectionIndexResult(BaseModel):
    """Section index for one selected settings scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["index"] = "index"
    scope: SettingsScopeName
    sections: list[SettingsSectionIndex]


class SettingValue(BaseModel):
    """One exact settings path and its effective value."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    value: JsonValue


class ReadUserSettingsValuesResult(BaseModel):
    """Values returned from the current-user scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["values"] = "values"
    scope: Literal["user"] = "user"
    values: list[SettingValue]


class ReadAgentSettingsValuesResult(BaseModel):
    """Values returned from one active-agent scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["values"] = "values"
    scope: Literal["agent"] = "agent"
    agent_id: str
    agent_name: str
    values: list[SettingValue]


ReadSettingsResult = (
    ReadSettingsScopeIndexResult
    | ReadSettingsSectionIndexResult
    | ReadUserSettingsValuesResult
    | ReadAgentSettingsValuesResult
)


def _validate_agent_id(agent_id: str) -> str:
    if not agent_id or agent_id != agent_id.strip():
        raise ToolError("agent_id must be an exact non-blank identifier.", tool_name=_TOOL_NAME)
    return agent_id


def _validate_selectors(
    scope: SettingsScopeName | None,
    agent_id: str | None,
    sections: SettingsSectionSelectors | None,
    paths: SettingPathSelectors | None,
    *,
    is_tenant_admin: bool,
) -> tuple[tuple[SettingsSectionName, ...], tuple[str, ...]]:
    if scope is None:
        if agent_id is not None or sections is not None or paths is not None:
            raise ToolError("Select scope before providing agent_id, sections, or paths.", tool_name=_TOOL_NAME)
        return (), ()

    if scope == "user" and agent_id is not None:
        raise ToolError("agent_id is only valid for the agent scope.", tool_name=_TOOL_NAME)
    if scope == "agent" and agent_id is not None:
        _validate_agent_id(agent_id)
    if sections is not None and paths is not None:
        raise ToolError("Provide either sections or paths, not both.", tool_name=_TOOL_NAME)

    selected_sections = tuple(sections) if sections is not None else ()
    selected_paths = tuple(paths) if paths is not None else ()

    if sections is not None:
        if not selected_sections or len(selected_sections) > _MAX_SECTION_SELECTORS:
            raise ToolError(
                f"sections must contain between 1 and {_MAX_SECTION_SELECTORS} items.",
                tool_name=_TOOL_NAME,
            )
        if len(set(selected_sections)) != len(selected_sections):
            raise ToolError("sections must not contain duplicates.", tool_name=_TOOL_NAME)
        allowed_sections = set(_USER_SETTINGS_SECTIONS if scope == "user" else _AGENT_SETTINGS_SECTIONS)
        unknown_sections = [section for section in selected_sections if section not in allowed_sections]
        if unknown_sections:
            raise ToolError(
                f"Unknown {scope} settings section: {unknown_sections[0]}. Read the {scope} scope index first.",
                tool_name=_TOOL_NAME,
            )

    if paths is not None:
        if not selected_paths or len(selected_paths) > _MAX_PATH_SELECTORS:
            raise ToolError(
                f"paths must contain between 1 and {_MAX_PATH_SELECTORS} items.",
                tool_name=_TOOL_NAME,
            )
        if len(set(selected_paths)) != len(selected_paths):
            raise ToolError("paths must not contain duplicates.", tool_name=_TOOL_NAME)
        allowed_paths = _USER_SETTING_PATHS if scope == "user" else _AGENT_SETTING_PATHS
        unknown_paths = [path for path in selected_paths if path not in allowed_paths]
        if unknown_paths:
            raise ToolError(
                f"Unknown {scope} settings path: {unknown_paths[0]}. Read its section first to discover exact paths.",
                tool_name=_TOOL_NAME,
            )
        protected_paths = [path for path in selected_paths if path in _AGENT_ADMIN_ONLY_PATHS]
        if protected_paths and not is_tenant_admin:
            raise ToolError(
                f"Tenant admin permission is required to read {protected_paths[0]}.",
                tool_name=_TOOL_NAME,
            )

    return selected_sections, selected_paths


def _build_scope_index_result() -> ReadSettingsScopeIndexResult:
    return ReadSettingsScopeIndexResult(
        scopes=[
            SettingsScopeIndex(
                name="user",
                section_count=len(_USER_SETTINGS_SECTIONS),
                target="current_user",
            ),
            SettingsScopeIndex(
                name="agent",
                section_count=len(_AGENT_SETTINGS_SECTIONS),
                target="active_agent",
            ),
        ]
    )


def _visible_agent_paths_by_section(
    *,
    is_tenant_admin: bool,
) -> dict[AgentSettingsSectionName, tuple[str, ...]]:
    if is_tenant_admin:
        return _AGENT_SETTING_PATHS_BY_SECTION
    return {
        section: tuple(path for path in paths if path not in _AGENT_ADMIN_ONLY_PATHS)
        for section, paths in _AGENT_SETTING_PATHS_BY_SECTION.items()
    }


def _build_section_index_result(
    scope: SettingsScopeName,
    *,
    is_tenant_admin: bool,
) -> ReadSettingsSectionIndexResult:
    if scope == "user":
        sections = [
            SettingsSectionIndex(name=section, setting_count=len(_USER_SETTING_PATHS_BY_SECTION[section]))
            for section in _USER_SETTINGS_SECTIONS
        ]
    else:
        visible_paths = _visible_agent_paths_by_section(is_tenant_admin=is_tenant_admin)
        sections = [
            SettingsSectionIndex(
                name=section,
                setting_count=len(visible_paths[section]),
                admin_only_setting_count=(len(_AGENT_SETTING_PATHS_BY_SECTION[section]) - len(visible_paths[section])),
            )
            for section in _AGENT_SETTINGS_SECTIONS
        ]
    return ReadSettingsSectionIndexResult(scope=scope, sections=sections)


def _paths_for_sections(
    scope: SettingsScopeName,
    sections: tuple[SettingsSectionName, ...],
    *,
    is_tenant_admin: bool,
) -> tuple[str, ...]:
    paths_by_section: dict[str, tuple[str, ...]]
    if scope == "user":
        paths_by_section = _USER_SETTING_PATHS_BY_SECTION
    else:
        paths_by_section = _visible_agent_paths_by_section(is_tenant_admin=is_tenant_admin)
    selected_paths = tuple(path for section in sections for path in paths_by_section[section])
    if len(selected_paths) > _MAX_SECTION_RESULT_VALUES:
        raise ToolError(
            f"Selected sections contain {len(selected_paths)} settings; use paths to read at most "
            f"{_MAX_PATH_SELECTORS} exact values.",
            tool_name=_TOOL_NAME,
        )
    return selected_paths


def _build_user_values_result(settings: SettingsDocument, paths: tuple[str, ...]) -> ReadUserSettingsValuesResult:
    settings_data = settings.model_dump(mode="python", by_alias=True)
    values: list[SettingValue] = []
    for path in paths:
        section, field = path.split(".", maxsplit=1)
        values.append(SettingValue(path=path, value=settings_data[section][field]))
    return ReadUserSettingsValuesResult(values=values)


def _agent_base_values(agent: AgentConfig) -> dict[str, JsonValue]:
    return {
        "profile.description": agent.description,
        "profile.icon": agent.icon,
        "profile.iconType": agent.icon_type,
        "profile.iconColor": agent.icon_color,
        "response.voice": agent.voice,
        "response.style": agent.style,
        "response.verbosity": agent.verbosity,
        "model.llmConfig": agent.llm_config,
        "model.memoryPolicy": agent.memory_policy.model_dump(mode="json", by_alias=True),
        "model.maxTurns": agent.max_turns,
        "model.keepMessages": agent.keep_messages,
        "model.enableReflection": agent.enable_reflection,
        "model.maxReflectionAttempts": agent.max_reflection_attempts,
        "model.reflectionModel": agent.reflection_model,
        "context.additionalContext": agent.additional_context,
        "prompts.promptChips": [chip.model_dump(mode="json") for chip in effective_prompt_chips(agent.prompt_chips)],
        "prompts.promptChipsSource": prompt_chip_source(agent.prompt_chips),
    }


async def _load_agent_resource_values(db: object, agent_id: str, paths: tuple[str, ...]) -> dict[str, JsonValue]:
    loaders: dict[str, Awaitable[object]] = {}
    if "resources.toolIds" in paths:
        loaders["resources.toolIds"] = get_active_agent_tool_assignments(db, [agent_id])
    if "resources.knowledgeBaseIds" in paths:
        loaders["resources.knowledgeBaseIds"] = db.get_knowledge_bases(agent_id)
    if "resources.skillIds" in paths:
        loaders["resources.skillIds"] = db.get_skills(agent_id)
    if "resources.artifactIds" in paths:
        loaders["resources.artifactIds"] = db.get_artifacts(agent_id)
    if not loaders:
        return {}

    loaded = dict(zip(loaders, await asyncio.gather(*loaders.values()), strict=True))
    assignments_by_agent_id = loaded.get("resources.toolIds")
    if assignments_by_agent_id is not None:
        assignments = assignments_by_agent_id.get(agent_id)
        if assignments is None:
            raise RuntimeError("active agent tool assignments are unavailable")
        loaded["resources.toolIds"] = list(assignments.tool_ids)
    knowledge_base_ids = loaded.get("resources.knowledgeBaseIds")
    if knowledge_base_ids is not None:
        knowledge_base_ids = await runtime_visible_knowledge_base_scope(knowledge_base_ids)
        knowledge_base_ids = runtime_visible_knowledge_base_ids(knowledge_base_ids)
        scoped_ids = get_knowledge_bases()
        if scoped_ids is not None:
            loaded["resources.knowledgeBaseIds"] = [kb_id for kb_id in knowledge_base_ids if kb_id in scoped_ids]
        else:
            loaded["resources.knowledgeBaseIds"] = knowledge_base_ids
    return loaded


async def _load_agent_prompt_values(agent_id: str, paths: tuple[str, ...]) -> dict[str, JsonValue]:
    if not any(path in _AGENT_ADMIN_ONLY_PATHS for path in paths):
        return {}
    prompt_config_service = await get_prompt_config_service()
    prompt_config = await prompt_config_service.get_tenant_prompt_config(agent_id=agent_id)
    if prompt_config is None:
        raise RuntimeError("agent prompt snapshot is unavailable")
    runtime_config = prompt_config_service.to_runtime_config(prompt_config)
    return {
        "prompts.blockIds": runtime_config["block_ids"],
        "prompts.configurationSource": runtime_config["configuration_source"],
        "prompts.revision": runtime_config["revision"],
    }


async def _read_agent_values(agent_id: str, paths: tuple[str, ...]) -> ReadAgentSettingsValuesResult:
    try:
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if agent is None or not agent.is_active:
            raise ToolError("Agent not found or unavailable.", tool_name=_TOOL_NAME)

        values_by_path = _agent_base_values(agent)
        resource_values, prompt_values = await asyncio.gather(
            _load_agent_resource_values(db, agent_id, paths),
            _load_agent_prompt_values(agent_id, paths),
        )
        values_by_path.update(resource_values)
        values_by_path.update(prompt_values)
        return ReadAgentSettingsValuesResult(
            agent_id=agent_id,
            agent_name=agent.name,
            values=[SettingValue(path=path, value=values_by_path[path]) for path in paths],
        )
    except ToolError:
        raise
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise ToolError("Unable to read agent settings.", tool_name=_TOOL_NAME) from exc


@tool(
    name=_TOOL_NAME,
    label="Read Settings",
    description=(
        "Read user application settings or active-agent configuration with progressive disclosure. Call without a "
        "scope for the scope index; select user or agent for its section index; then request bounded sections or exact "
        "paths. The agent scope defaults to the executing agent unless agent_id is provided. Core active-agent "
        "configuration is user-readable; Prompt Builder composition requires tenant-admin scope. This tool is "
        "read-only."
    ),
    tags=["settings", "preferences", "configuration", "read"],
    group="Settings",
    icon="eye",
    auth="user",
    evictable=True,
    cache="never",
)
async def read_settings(
    scope: SettingsScopeName | None = None,
    agent_id: AgentId | None = None,
    sections: SettingsSectionSelectors | None = None,
    paths: SettingPathSelectors | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> ReadSettingsResult:
    """Discover or selectively read settings available to the authenticated principal.

    Args:
        scope: Select current-user application settings or active-agent configuration.
        agent_id: Exact active-agent ID. Agent scope defaults to the executing agent ID.
        sections: One to three exact section names. Omit with paths.
        paths: One to eight exact paths learned from a prior section read. Omit with sections.
    """
    user_id = runtime.identity.user_id
    if user_id is None:
        raise ToolError("read_settings requires user_id context", tool_name=_TOOL_NAME)

    is_tenant_admin = get_is_tenant_admin()
    selected_sections, selected_paths = _validate_selectors(
        scope,
        agent_id,
        sections,
        paths,
        is_tenant_admin=is_tenant_admin,
    )
    if scope is None:
        return _build_scope_index_result()
    if not selected_sections and not selected_paths:
        return _build_section_index_result(scope, is_tenant_admin=is_tenant_admin)
    if selected_sections:
        selected_paths = _paths_for_sections(
            scope,
            selected_sections,
            is_tenant_admin=is_tenant_admin,
        )

    if scope == "agent":
        resolved_agent_id = agent_id or runtime.identity.agent_id
        if resolved_agent_id is None:
            raise ToolError(
                "agent scope requires agent_id when no executing agent ID is available.",
                tool_name=_TOOL_NAME,
            )
        return await _read_agent_values(_validate_agent_id(resolved_agent_id), selected_paths)

    try:
        settings_service = await get_settings_service()
        settings = SettingsDocument.model_validate(await settings_service.get_settings(user_id))
        return _build_user_values_result(settings, selected_paths)
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise ToolError("Unable to read current settings.", tool_name=_TOOL_NAME) from exc
