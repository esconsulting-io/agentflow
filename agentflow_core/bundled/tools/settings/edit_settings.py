"""Approval-gated updates for user and agent settings."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.agent_request_options import (
    AGENT_REQUEST_ID_LIST_MAX_ITEMS,
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
)
from agentflow_core.agents.configuration_service import validate_artifact_ids, validate_skill_ids, validate_tool_ids
from agentflow_core.agents.runtime_cache_invalidation import invalidate_runtime_caches_after_commit
from agentflow_core.bundled.tools.settings._agent_values import agent_base_values
from agentflow_core.catalog.agent_catalog_access import AgentResourceNotVisible, require_agent_resource_visibility
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_resource_tool_requirements import (
    PrivateToolAssignmentError,
    lock_catalog_resource_assignments,
)
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_background_css import CHAT_BACKGROUND_CSS_FORMAT
from agentflow_core.config.agent_identity import is_main_agent
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.context.tool_context import get_auth_principal, get_is_tenant_admin
from agentflow_core.database.admin_audit_store import record_audit_event
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, ArtifactModel, KnowledgeBaseModel, SkillModel, ToolModel
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.authorization import (
    AGENT_CONFIGURATION_DENIED_MESSAGE,
    principal_can_change_owned_resource,
)
from agentflow_core.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)
from agentflow_core.knowledge.knowledge_base_scope_service import (
    runtime_knowledge_base_assignment_authorizer,
    runtime_visible_knowledge_base_scope,
)
from agentflow_core.llm.llm_config import (
    apply_llm_config_update,
    validate_llm_config_update,
)
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.approval_models import RequiredApproval
from agentflow_core.models.prompt_chips import PROMPT_CHIP_MAX_ITEMS, PromptChip
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.personalization import validate_style, validate_verbosity, validate_voice
from agentflow_core.prompts.agent_targets import validate_agent_execution_role
from agentflow_core.prompts.catalog import project_prompt_block_ids
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import (
    PromptConfigRevisionConflict,
    get_prompt_config_service,
)
from agentflow_core.security.redaction import redact_text
from agentflow_core.settings.reader import SettingsDocument
from agentflow_core.settings.settings_service import get_settings_service
from agentflow_core.tool_arguments import AppliesWhen
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.prompt_validation import validate_prompt_block_ids
from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.database.postgresql import PostgreSQLSessionPool


_TOOL_NAME = "edit_settings"
_MAX_CHANGES = 8
_MAX_PROMPT_BLOCK_IDS = 25

SettingsScopeName = Literal["user", "agent"]
AgentId = Annotated[str, Field(strict=True, min_length=1, max_length=128)]
ExpectedRevision = Annotated[int, Field(strict=True, ge=1)]
EditableSettingPath = Literal[
    "general.streamingEnabled",
    "general.verboseEnabled",
    "general.followUpEnabled",
    "general.titleRegenerationInterval",
    "general.showReasoning",
    "personalization.aboutUser",
    "personalization.nickname",
    "personalization.role",
    "personalization.location",
    "appearance.chatBackgroundCss",
    "capabilities.memoryEnabled",
    "model.selectedChatAgentId",
    "autocomplete.enabled",
    "autocomplete.triggerThreshold",
    "autocomplete.debounceDelay",
    "profile.description",
    "profile.icon",
    "profile.iconColor",
    "response.voice",
    "response.style",
    "response.verbosity",
    "model.llmConfig",
    "model.memoryPolicy",
    "model.maxTurns",
    "context.additionalContext",
    "prompts.promptChips",
    "prompts.blockIds",
    "resources.toolIds",
    "resources.knowledgeBaseIds",
    "resources.skillIds",
    "resources.artifactIds",
]
EditSettingsChanges = Annotated[list["EditSettingChange"], Field(min_length=1, max_length=_MAX_CHANGES)]

_USER_EDITABLE_PATHS = frozenset(
    {
        "general.streamingEnabled",
        "general.verboseEnabled",
        "general.followUpEnabled",
        "general.titleRegenerationInterval",
        "general.showReasoning",
        "personalization.aboutUser",
        "personalization.nickname",
        "personalization.role",
        "personalization.location",
        "appearance.chatBackgroundCss",
        "capabilities.memoryEnabled",
        "model.selectedChatAgentId",
        "autocomplete.enabled",
        "autocomplete.triggerThreshold",
        "autocomplete.debounceDelay",
    }
)
_AGENT_EDITABLE_PATHS = frozenset(
    {
        "profile.description",
        "profile.icon",
        "profile.iconColor",
        "response.voice",
        "response.style",
        "response.verbosity",
        "model.llmConfig",
        "model.memoryPolicy",
        "model.maxTurns",
        "context.additionalContext",
        "prompts.promptChips",
        "prompts.blockIds",
        "resources.toolIds",
        "resources.knowledgeBaseIds",
        "resources.skillIds",
        "resources.artifactIds",
    }
)
_RESOURCE_FIELD_BY_PATH = {
    "resources.toolIds": "tool_ids",
    "resources.knowledgeBaseIds": "kb_ids",
    "resources.skillIds": "skill_ids",
    "resources.artifactIds": "artifact_ids",
}
_AGENT_FIELD_BY_PATH = {
    "profile.description": "description",
    "profile.icon": "icon",
    "profile.iconColor": "icon_color",
    "response.voice": "voice",
    "response.style": "style",
    "response.verbosity": "verbosity",
    "model.llmConfig": "llm_config",
    "model.memoryPolicy": "memory_policy",
    "model.maxTurns": "max_turns",
    "context.additionalContext": "additional_context",
    "prompts.promptChips": "prompt_chips",
}

_MEMORY_POLICY_ADAPTER = TypeAdapter(MemoryPolicy)
_PROMPT_CHIPS_ADAPTER = TypeAdapter(Annotated[list[PromptChip], Field(max_length=PROMPT_CHIP_MAX_ITEMS)])


def _error(message: str, error_type: str, *, retryable: bool = False) -> ToolError:
    return ToolError(message, tool_name=_TOOL_NAME, error_type=error_type, is_retryable=retryable)


def _validate_agent_id(agent_id: str) -> str:
    if not is_exact_str(agent_id):
        raise _error("agent_id must be an exact non-blank identifier.", "INVALID_ARGUMENTS")
    return agent_id


def _validate_resource_ids(value: JsonValue, *, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be a list")
    max_items = (
        AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS if path == "resources.toolIds" else AGENT_REQUEST_ID_LIST_MAX_ITEMS
    )
    if len(value) > max_items:
        raise ValueError(f"{path} cannot contain more than {max_items} entries")
    validated: list[str] = []
    seen: set[str] = set()
    for index, raw_id in enumerate(value):
        if not isinstance(raw_id, str):
            raise ValueError(f"{path}[{index}] must be a canonical UUID string")
        try:
            parsed = uuid.UUID(raw_id)
        except ValueError as exc:
            raise ValueError(f"{path}[{index}] must be a canonical UUID string") from exc
        canonical_id = str(parsed)
        if raw_id != canonical_id:
            raise ValueError(f"{path}[{index}] must use canonical UUID form")
        if canonical_id in seen:
            raise ValueError(f"{path} contains duplicate id {canonical_id}")
        seen.add(canonical_id)
        validated.append(canonical_id)
    return validated


def _string_list(value: JsonValue) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("Setting value must be a list of strings")
    values: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("Setting value must be a list of strings")
        values.append(item)
    return values


def _validate_agent_change_value(path: str, value: JsonValue) -> JsonValue:
    if path in {"profile.description", "profile.icon", "profile.iconColor"}:
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string")
        return value
    if path == "response.voice":
        return validate_voice(value)
    if path == "response.style":
        return validate_style(value)
    if path == "response.verbosity":
        return validate_verbosity(value)
    if path == "model.llmConfig":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        return validate_llm_config_update(value, field_name=path)
    if path == "model.memoryPolicy":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        return _MEMORY_POLICY_ADAPTER.validate_python(value, strict=True).model_dump(mode="json")
    if path == "model.maxTurns":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{path} must be a positive integer")
        return value
    if path == "context.additionalContext":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        return value
    if path == "prompts.promptChips":
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError(f"{path} must be a list or null")
        chips = _PROMPT_CHIPS_ADAPTER.validate_python(value, strict=True)
        return [chip.model_dump(mode="json") for chip in chips]
    if path == "prompts.blockIds":
        block_ids = validate_prompt_block_ids(value, field_name=path)
        if len(block_ids) > _MAX_PROMPT_BLOCK_IDS:
            raise ValueError(f"{path} cannot contain more than {_MAX_PROMPT_BLOCK_IDS} entries")
        return list[JsonValue](block_ids)
    if path in _RESOURCE_FIELD_BY_PATH:
        return list[JsonValue](_validate_resource_ids(value, path=path))
    raise ValueError(f"Unknown agent settings path: {path}")


def _validate_user_change_value(path: str, value: JsonValue) -> JsonValue:
    section, field = path.split(".", maxsplit=1)
    patch = SettingsPatch.model_validate({section: {field: value}})
    return patch.to_update_dict()[section][field]


class EditSettingChange(BaseModel):
    """One exact settings replacement included in an approval request."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: EditableSettingPath
    value: JsonValue

    @model_validator(mode="after")
    def validate_path_value(self) -> EditSettingChange:
        if self.path in _USER_EDITABLE_PATHS:
            self.value = _validate_user_change_value(self.path, self.value)
        else:
            self.value = _validate_agent_change_value(self.path, self.value)
        return self


class SettingValue(BaseModel):
    """One canonical setting value after a successful mutation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    value: JsonValue


class EditUserSettingsResult(BaseModel):
    """Updated values in the current-user settings scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["updated"] = "updated"
    scope: Literal["user"] = "user"
    values: list[SettingValue]


class EditAgentSettingsResult(BaseModel):
    """Updated values in one active-agent settings scope."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["updated"] = "updated"
    scope: Literal["agent"] = "agent"
    agent_id: str
    agent_name: str
    values: list[SettingValue]


class EditAgentPromptSettingsResult(EditAgentSettingsResult):
    """Updated Prompt Builder composition and its new revision."""

    revision: int = Field(ge=1)


EditSettingsResult = EditUserSettingsResult | EditAgentSettingsResult | EditAgentPromptSettingsResult


def _validate_request(
    scope: SettingsScopeName,
    changes: list[EditSettingChange],
    expected_revision: int | None,
) -> None:
    paths = [change.path for change in changes]
    if len(paths) != len(set(paths)):
        raise _error("changes must not contain duplicate paths.", "INVALID_ARGUMENTS")

    allowed_paths = _USER_EDITABLE_PATHS if scope == "user" else _AGENT_EDITABLE_PATHS
    invalid_paths = [path for path in paths if path not in allowed_paths]
    if invalid_paths:
        raise _error(f"{invalid_paths[0]} is not editable in the {scope} scope.", "PATH_NOT_EDITABLE")

    edits_prompt_composition = "prompts.blockIds" in paths
    if edits_prompt_composition and len(paths) != 1:
        raise _error(
            "prompts.blockIds must be updated by itself so the revision-checked write stays atomic.",
            "INVALID_ARGUMENTS",
        )
    if edits_prompt_composition and expected_revision is None:
        raise _error(
            "expected_revision from read_settings prompts.revision is required to update prompts.blockIds.",
            "INVALID_ARGUMENTS",
        )
    if not edits_prompt_composition and expected_revision is not None:
        raise _error("expected_revision is only valid when updating prompts.blockIds.", "INVALID_ARGUMENTS")


def _user_patch(changes: list[EditSettingChange]) -> SettingsPatch:
    patch: dict[str, dict[str, JsonValue]] = {}
    for change in changes:
        section, field = change.path.split(".", maxsplit=1)
        patch.setdefault(section, {})[field] = change.value
    return SettingsPatch.model_validate(patch)


def _setting_values(data: dict[str, Any], paths: list[str]) -> list[SettingValue]:
    values: list[SettingValue] = []
    for path in paths:
        section, field = path.split(".", maxsplit=1)
        values.append(SettingValue(path=path, value=data[section][field]))
    return values


async def _update_settings(
    user_id: str,
    changes: list[EditSettingChange],
) -> EditUserSettingsResult:
    try:
        settings_service = await get_settings_service()
        updated = SettingsDocument.model_validate(
            await settings_service.update_settings(user_id, _user_patch(changes))
        ).model_dump(mode="python", by_alias=True)
        return EditUserSettingsResult(
            values=_setting_values(updated, [change.path for change in changes]),
        )
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise _error("Unable to update current settings.", "SETTINGS_UPDATE_FAILED", retryable=True) from exc


async def _load_agent_resource_values(
    db: PostgreSQLSessionPool, agent_id: str, paths: set[str], *, session: AsyncSession | None = None
) -> dict[str, list[str]]:
    async def tool_ids() -> list[str]:
        assignments = (await get_active_agent_tool_assignments(db, [agent_id], session=session)).get(agent_id)
        if assignments is None:
            raise RuntimeError("active agent tool assignments are unavailable")
        return list(assignments.tool_ids)

    async def resource_ids(loader: Awaitable[dict[str, list[str]]]) -> list[str]:
        return (await loader)[agent_id]

    loaders: dict[str, Awaitable[list[str]]] = {}
    if "resources.toolIds" in paths:
        loaders["resources.toolIds"] = tool_ids()
    if "resources.knowledgeBaseIds" in paths:
        loaders["resources.knowledgeBaseIds"] = (
            AgentAssignmentStore(db).get_knowledge_bases(agent_id)
            if session is None
            else resource_ids(AgentAssignmentStore(db).get_knowledge_bases_by_agent_ids([agent_id], session=session))
        )
    if "resources.skillIds" in paths:
        loaders["resources.skillIds"] = (
            AgentAssignmentStore(db).get_skills(agent_id)
            if session is None
            else resource_ids(AgentAssignmentStore(db).get_skills_by_agent_ids([agent_id], session=session))
        )
    if "resources.artifactIds" in paths:
        loaders["resources.artifactIds"] = (
            AgentAssignmentStore(db).get_artifacts(agent_id)
            if session is None
            else resource_ids(AgentAssignmentStore(db).get_artifacts_by_agent_ids([agent_id], session=session))
        )
    if not loaders:
        return {}

    loaded = (
        {path: await loader for path, loader in loaders.items()}
        if session is not None
        else dict(zip(loaders, await asyncio.gather(*loaders.values()), strict=True))
    )
    knowledge_base_ids = loaded.get("resources.knowledgeBaseIds")
    if knowledge_base_ids is not None:
        loaded["resources.knowledgeBaseIds"] = await runtime_visible_knowledge_base_scope(
            runtime_visible_knowledge_base_ids(knowledge_base_ids)
        )
    return loaded


async def _validate_resource_updates(
    db: PostgreSQLSessionPool,
    agent_id: str,
    raw_resources: dict[str, list[str]],
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
) -> dict[str, list[str]]:
    loaders: dict[str, Awaitable[list[str]]] = {}
    if "tool_ids" in raw_resources:
        loaders["tool_ids"] = validate_tool_ids(db, raw_resources["tool_ids"], agent_id=agent_id)
    if "kb_ids" in raw_resources:
        loaders["kb_ids"] = validate_knowledge_base_ids(
            db,
            raw_resources["kb_ids"],
            agent_id=agent_id,
            authorize_assignment=authorize_kb_assignment,
        )
    if "skill_ids" in raw_resources:
        loaders["skill_ids"] = validate_skill_ids(db, raw_resources["skill_ids"])
    if "artifact_ids" in raw_resources:
        loaders["artifact_ids"] = validate_artifact_ids(
            db,
            raw_resources["artifact_ids"],
            agent_id=agent_id,
        )
    if not loaders:
        return {}
    return dict(zip(loaders, await asyncio.gather(*loaders.values()), strict=True))


def _agent_updates(
    agent: AgentConfig,
    changes: list[EditSettingChange],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    updates: dict[str, Any] = {}
    raw_resources: dict[str, list[str]] = {}
    for change in changes:
        if change.path in _RESOURCE_FIELD_BY_PATH:
            raw_resources[_RESOURCE_FIELD_BY_PATH[change.path]] = _string_list(change.value)
            continue
        field = _AGENT_FIELD_BY_PATH[change.path]
        updates[field] = change.value

    if "llm_config" in updates:
        updates["llm_config"] = apply_llm_config_update(agent.llm_config, updates["llm_config"])
    if "icon_color" in updates:
        metadata = dict(agent.metadata or {})
        metadata["icon_color"] = updates.pop("icon_color")
        updates["metadata"] = metadata
    return updates, raw_resources


async def _invalidate_agent_runtime(agent_id: str, *, tools: bool) -> None:
    await invalidate_runtime_caches_after_commit(
        agent_id,
        tools=tools,
        operation="edit_settings",
        tool_state=tool_registry,
        registry_factory=shared_registry.get_agent_registry,
    )


async def _record_agent_settings_audit(
    *,
    runtime: ToolRuntimeContext,
    agent_id: str,
    before: dict[str, JsonValue],
    after: dict[str, JsonValue],
) -> None:
    tenant_id = runtime.identity.tenant_id
    user_id = runtime.identity.user_id
    if tenant_id is None or user_id is None:
        raise RuntimeError("agent settings audit requires tenant and user context")
    await record_audit_event(
        tenant_name=tenant_id,
        actor_user_id=user_id,
        actor_principal_kind="human",
        action="agent.config.update",
        resource_type="agent",
        resource_id=agent_id,
        before=before,
        after=after,
    )


@dataclass(frozen=True, slots=True)
class _AgentEdit:
    """An agent-scope change set that passed every deterministic check."""

    agent: AgentConfig
    updates: dict[str, Any]
    resources: dict[str, list[str]]
    raw_resources: dict[str, list[str]]
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None
    prompt_role: str | None


async def _prompt_role(agent: AgentConfig, block_ids: list[str]) -> str | None:
    """Validate a Prompt Builder composition against the agent's catalog and return the agent's execution role."""
    runtime_agent = await shared_registry.get_agent_registry().get_agent_by_id(agent.id)
    if runtime_agent is None:
        raise _error("Agent not found or unavailable.", "AGENT_NOT_FOUND")
    role = validate_agent_execution_role(runtime_agent.role)
    catalog = await load_agent_prompt_block_catalog(agent.name, owner_agent_id=agent.id, role=role)
    project_prompt_block_ids(catalog, block_ids)
    return role


async def _require_visible_resources(
    db: PostgreSQLSessionPool, raw_resources: dict[str, list[str]], *, session: AsyncSession | None = None
) -> None:
    """A tenant admin assigns any resource; the agent's creator assigns only the tools and knowledge bases they see.

    It runs before the approval request and again in the transaction that writes the assignments.
    """
    if get_is_tenant_admin():
        return
    principal = get_auth_principal()
    if principal is None:
        raise _error("edit_settings requires an authenticated user.", "AUTHENTICATION_REQUIRED")
    try:
        async with session_scope(db, session) as scoped:
            await require_agent_resource_visibility(
                scoped,
                principal,
                tool_ids=raw_resources.get("tool_ids", []),
                knowledge_base_ids=raw_resources.get("kb_ids", []),
            )
    except AgentResourceNotVisible as exc:
        raise _error(str(exc), "RESOURCE_NOT_FOUND") from exc


async def _check_agent_edit(agent_id: str, changes: list[EditSettingChange]) -> _AgentEdit:
    try:
        db = await get_database()
        agent = await AgentDefinitionStore(db).get_agent(agent_id)
        if (
            agent is None
            or not agent.is_active
            or agent.id is None
            or not agent_is_accessible(agent.name, get_auth_principal())
        ):
            raise _error("Agent not found or unavailable.", "AGENT_NOT_FOUND")
        if not (
            get_is_tenant_admin() or principal_can_change_owned_resource(get_auth_principal(), agent.created_by_user_id)
        ):
            raise _error(AGENT_CONFIGURATION_DENIED_MESSAGE, "PERMISSION_DENIED")
        paths = [change.path for change in changes]
        if paths == ["prompts.blockIds"]:
            role = await _prompt_role(agent, _string_list(changes[0].value))
            return _AgentEdit(
                agent=agent, updates={}, resources={}, raw_resources={}, authorize_kb_assignment=None, prompt_role=role
            )
        if agent.is_system_agent and not is_main_agent(agent):
            raise _error("Cannot edit this system agent setting.", "SYSTEM_AGENT_SETTING_LOCKED")
        updates, raw_resources = _agent_updates(agent, changes)
        await _require_visible_resources(db, raw_resources)
        authorize_kb_assignment = await runtime_knowledge_base_assignment_authorizer()
        resources = await _validate_resource_updates(
            db,
            agent.id,
            raw_resources,
            authorize_kb_assignment=authorize_kb_assignment,
        )
        return _AgentEdit(
            agent=agent,
            updates=updates,
            resources=resources,
            raw_resources=raw_resources,
            authorize_kb_assignment=authorize_kb_assignment,
            prompt_role=None,
        )
    except ToolError:
        raise
    except ValueError as exc:
        raise _error(redact_text(str(exc)), "INVALID_SETTING_VALUE") from exc
    except (SQLAlchemyError, RuntimeError) as exc:
        raise _error("Unable to check agent settings.", "SETTINGS_UPDATE_FAILED", retryable=True) from exc


async def _check_edit(
    scope: SettingsScopeName,
    changes: list[EditSettingChange],
    agent_id: str | None = None,
    expected_revision: int | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> _AgentEdit | None:
    """Every deterministic edit_settings check: identity, paths, permission, target agent and values.

    It runs before the approval request, so a call that would fail never asks the user to approve it, and again when
    the approved call executes, because permission and the target agent can change while the approval waits. Returns
    the checked agent edit, or ``None`` for the user scope.
    """
    if runtime.identity.user_id is None:
        raise _error("edit_settings requires an authenticated user.", "AUTHENTICATION_REQUIRED")
    _validate_request(scope, changes, expected_revision)
    if scope == "user":
        if extension_registry.uses_tenant_chat_settings():
            raise _error(
                "Chat settings are shared by this tenant. Use the tenant-admin settings API to change them.",
                "TENANT_SETTINGS_SHARED",
            )
        return None
    resolved_agent_id = agent_id or runtime.identity.agent_id
    if resolved_agent_id is None:
        raise _error("agent scope requires agent_id when no executing agent ID is available.", "INVALID_ARGUMENTS")
    return await _check_agent_edit(_validate_agent_id(resolved_agent_id), changes)


async def _check_before_approval(arguments: dict[str, Any], runtime: ToolRuntimeContext) -> RequiredApproval | None:
    with proposed_setup_scope(None):
        edit = await _check_edit(**arguments, runtime=runtime)
        if edit is None:
            return None
        paths = {change.path for change in arguments["changes"]} & set(_RESOURCE_FIELD_BY_PATH)
        if not paths:
            return None
        agent_id = edit.agent.id
        if agent_id is None:
            raise _error("Agent not found or unavailable.", "AGENT_NOT_FOUND")
        db = await get_database()
        models = {
            "resources.toolIds": ToolModel,
            "resources.knowledgeBaseIds": KnowledgeBaseModel,
            "resources.skillIds": SkillModel,
            "resources.artifactIds": ArtifactModel,
        }
        changes = []
        async with session_scope(db, None) as session:
            before = await _load_agent_resource_values(db, agent_id, paths, session=session)
            for path in sorted(paths):
                current = set(before[path])
                proposed = set(edit.resources[_RESOURCE_FIELD_BY_PATH[path]])
                model = models[path]
                names = {
                    str(identifier): name
                    for identifier, name in (
                        await session.execute(select(model.id, model.name).where(model.id.in_(current | proposed)))
                    ).all()
                }
                if set(names) != current | proposed:
                    raise _error(
                        "An assigned resource is unavailable; refresh the agent settings.", "RESOURCE_NOT_FOUND"
                    )
                changes.append(
                    {
                        "path": path,
                        "added": [{"id": value, "name": names[value]} for value in sorted(proposed - current)],
                        "removed": [{"id": value, "name": names[value]} for value in sorted(current - proposed)],
                        "before_count": len(current),
                        "after_count": len(proposed),
                    }
                )
        return RequiredApproval(
            preview={
                "kind": "agent_settings_update",
                "agent_id": agent_id,
                "agent_name": edit.agent.name,
                "changes": changes,
            },
            server_evidence={
                "kind": "agent_settings_update",
                "agent_id": agent_id,
                "resources": {path: sorted(before[path]) for path in sorted(paths)},
            },
        )


async def _update_prompt_composition(
    *,
    runtime: ToolRuntimeContext,
    edit: _AgentEdit,
    block_ids: list[str],
    expected_revision: int,
) -> EditAgentPromptSettingsResult:
    agent = edit.agent
    assert agent.id is not None
    if edit.prompt_role is None:
        raise RuntimeError("prompt composition requires a validated agent execution role")
    actor_user_id = runtime.identity.user_id
    if actor_user_id is None or runtime.identity.tenant_id is None:
        raise RuntimeError("agent settings audit requires tenant and user context")
    prompt_config_service = await get_prompt_config_service()
    before_row = await prompt_config_service.get_tenant_prompt_config(agent_id=agent.id)
    if before_row is None:
        raise RuntimeError("agent prompt snapshot is unavailable")
    persisted = await prompt_config_service.publish_tenant_prompt_config(
        agent_id=agent.id,
        agent_name=agent.name,
        role=edit.prompt_role,
        block_ids=block_ids,
        actor_user_id=actor_user_id,
        expected_revision=expected_revision,
        block_mutations=[],
    )
    before = prompt_config_service.to_runtime_config(before_row)
    after = prompt_config_service.to_runtime_config(persisted)
    await _record_agent_settings_audit(
        runtime=runtime,
        agent_id=agent.id,
        before={"prompts.blockIds": list[JsonValue](before["block_ids"]), "prompts.revision": before["revision"]},
        after={"prompts.blockIds": list[JsonValue](after["block_ids"]), "prompts.revision": after["revision"]},
    )
    return EditAgentPromptSettingsResult(
        agent_id=agent.id,
        agent_name=agent.name,
        revision=persisted.revision,
        values=[SettingValue(path="prompts.blockIds", value=list[JsonValue](persisted.block_ids))],
    )


async def _update_agent_settings(
    *,
    runtime: ToolRuntimeContext,
    edit: _AgentEdit,
    changes: list[EditSettingChange],
    expected_revision: int | None,
) -> EditAgentSettingsResult | EditAgentPromptSettingsResult:
    agent = edit.agent
    agent_id = agent.id
    assert agent_id is not None
    try:
        if runtime.identity.user_id is None or runtime.identity.tenant_id is None:
            raise RuntimeError("agent settings audit requires tenant and user context")
        paths = [change.path for change in changes]
        if paths == ["prompts.blockIds"]:
            assert expected_revision is not None
            return await _update_prompt_composition(
                runtime=runtime,
                edit=edit,
                block_ids=_string_list(changes[0].value),
                expected_revision=expected_revision,
            )

        db = await get_database()
        validated_resources = dict(edit.resources)
        resource_paths = set(paths) & set(_RESOURCE_FIELD_BY_PATH)
        before_values = agent_base_values(agent)
        before_values.update(
            {
                path: list[JsonValue](identifiers)
                for path, identifiers in (await _load_agent_resource_values(db, agent_id, resource_paths)).items()
            }
        )

        # Boundary: cache invalidation and the audit record below follow this function's own commit.
        async with write_scope(db, None) as session:
            await lock_catalog_resource_assignments(
                session,
                knowledge_base_ids=validated_resources.get("kb_ids"),
                skill_ids=validated_resources.get("skill_ids"),
                artifact_ids=validated_resources.get("artifact_ids"),
                tool_ids=validated_resources.get("tool_ids"),
            )
            evidence = runtime.execution.approved_evidence
            if resource_paths and evidence is not None:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                await session.execute(select(Agent.id).where(Agent.id == agent_id).with_for_update())
                current = await _load_agent_resource_values(db, agent_id, resource_paths, session=session)
                if evidence.value != {
                    "kind": "agent_settings_update",
                    "agent_id": agent_id,
                    "resources": {path: sorted(current[path]) for path in sorted(resource_paths)},
                }:
                    raise _error(
                        "Agent resources changed while approval was pending. Request a new preview and approval.",
                        "APPROVAL_SCOPE_CHANGED",
                    )
            await _require_visible_resources(db, edit.raw_resources, session=session)
            if "kb_ids" in validated_resources:
                validated_resources["kb_ids"] = await validate_knowledge_base_ids(
                    db,
                    edit.raw_resources["kb_ids"],
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=edit.authorize_kb_assignment,
                )
            updated_agent = await AgentCatalogStore(db).update_agent_configuration_in_session(
                session,
                agent_id,
                edit.updates,
                tool_ids=validated_resources.get("tool_ids"),
                kb_ids=validated_resources.get("kb_ids"),
                skill_ids=validated_resources.get("skill_ids"),
                artifact_ids=validated_resources.get("artifact_ids"),
            )
            if updated_agent is None:
                raise _error("Agent not found or unavailable.", "AGENT_NOT_FOUND")

        after_values = agent_base_values(updated_agent)
        if "tool_ids" in validated_resources:
            after_values.update(
                {
                    path: list[JsonValue](identifiers)
                    for path, identifiers in (
                        await _load_agent_resource_values(db, agent_id, {"resources.toolIds"})
                    ).items()
                }
            )
        if "kb_ids" in validated_resources:
            visible_kb_ids = await runtime_visible_knowledge_base_scope(validated_resources["kb_ids"])
            after_values["resources.knowledgeBaseIds"] = list[JsonValue](
                runtime_visible_knowledge_base_ids(visible_kb_ids)
            )
        if "skill_ids" in validated_resources:
            after_values["resources.skillIds"] = list[JsonValue](validated_resources["skill_ids"])
        if "artifact_ids" in validated_resources:
            after_values["resources.artifactIds"] = list[JsonValue](validated_resources["artifact_ids"])

        await _invalidate_agent_runtime(agent_id, tools=bool(validated_resources))
        await _record_agent_settings_audit(
            runtime=runtime,
            agent_id=agent_id,
            before={path: before_values[path] for path in paths},
            after={path: after_values[path] for path in paths},
        )
        return EditAgentSettingsResult(
            agent_id=agent_id,
            agent_name=updated_agent.name,
            values=[SettingValue(path=path, value=after_values[path]) for path in paths],
        )
    except ToolError:
        raise
    except PrivateToolAssignmentError as exc:
        raise _error(str(exc), "TOOL_PRIVATE_TO_CREATOR") from exc
    except PromptConfigRevisionConflict as exc:
        raise _error(
            f"Prompt configuration changed; read prompts.revision again (current revision: {exc.current_revision}).",
            "REVISION_CONFLICT",
        ) from exc
    except ValueError as exc:
        raise _error(redact_text(str(exc)), "INVALID_SETTING_VALUE") from exc
    except (SQLAlchemyError, TypeError, RuntimeError) as exc:
        raise _error("Unable to update agent settings.", "SETTINGS_UPDATE_FAILED", retryable=True) from exc


@tool(
    name=_TOOL_NAME,
    label="Edit Settings",
    description=(
        "Update exact current-user or active-agent settings paths after the user approves the change. Call "
        "read_settings first to learn paths and current values. User scope updates the authenticated user's "
        "application preferences. Agent scope changes an agent the user created (any agent for a tenant admin) and "
        "defaults to the executing agent "
        "unless agent_id is provided. prompts.blockIds must be the only change and requires the current "
        f"prompts.revision as expected_revision. appearance.chatBackgroundCss must be {CHAT_BACKGROUND_CSS_FORMAT}, or "
        "an empty string to reset it; image URLs and url() backgrounds are rejected. Returns {mode, scope, values: "
        "[{path, value}]} with the stored values, plus agent_id, agent_name and, for prompts.blockIds, the new "
        "revision in agent scope. Approval needs an interactive user, so a call from a headless run fails with "
        "APPROVAL_REQUIRES_INTERACTIVE_USER."
    ),
    tags=["settings", "preferences", "configuration", "write"],
    group="Settings",
    icon="pencil_square",
    auth="user",
    require_approval=True,
    pre_approval_check=_check_before_approval,
    cache="never",
)
async def edit_settings(
    scope: SettingsScopeName,
    changes: EditSettingsChanges,
    agent_id: Annotated[AgentId | None, AppliesWhen("scope", ("agent",))] = None,
    expected_revision: ExpectedRevision | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> EditSettingsResult:
    """Apply a bounded, approval-gated settings change set.

    Args:
        scope: Update current-user application settings or active-agent configuration.
        changes: One to eight exact path/value replacements learned from read_settings. Each value has the type
            read_settings reports for its path.
        agent_id: Exact active-agent ID. Agent scope defaults to the executing agent ID.
        expected_revision: Required only for prompts.blockIds optimistic concurrency control.
    """
    with proposed_setup_scope(None):
        edit = await _check_edit(scope, changes, agent_id, expected_revision, runtime=runtime)
        if edit is None:
            assert runtime.identity.user_id is not None
            return await _update_settings(runtime.identity.user_id, changes)
        return await _update_agent_settings(
            runtime=runtime,
            edit=edit,
            changes=changes,
            expected_revision=expected_revision,
        )
