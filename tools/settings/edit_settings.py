"""Approval-gated updates for user and agent settings."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Annotated, Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from config.settings import REFLECTION_ATTEMPTS_CEILING
from framework import ToolRuntimeContext, tool
from framework.agent_request_options import (
    AGENT_REQUEST_ID_LIST_MAX_ITEMS,
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
)
from framework.agents import shared_registry
from framework.agents.identity import is_main_agent
from framework.context.tool_context import get_auth_principal, get_is_tenant_admin, get_knowledge_bases
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import has_runtime_scope_context
from framework.llm.model_registry import (
    JsonSchemaModelId,
    apply_llm_config_update,
    validate_llm_config_update,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import PROMPT_CHIP_MAX_ITEMS, PromptChip, effective_prompt_chips
from framework.personalization import validate_style, validate_verbosity, validate_voice
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.catalog import project_prompt_block_ids
from framework.prompts.catalog_projection import build_agent_prompt_catalog
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.errors import PromptBlockContractError
from framework.registry import tool_registry
from framework.security.redaction import redact_text
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    resolve_agent_tool_snapshot,
)
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    KnowledgeBaseAssignmentAuthorizer,
    assignment_authorizer_kwargs,
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)
from framework.services.prompt_config_service import (
    PromptConfigRevisionConflict,
    get_prompt_config_service,
)
from framework.services.settings_service import SettingsDocument, SettingsPatch, get_settings_service
from framework.services.subagent_service import validate_artifact_ids, validate_skill_ids, validate_tool_ids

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
    "profile.iconType",
    "profile.iconColor",
    "response.voice",
    "response.style",
    "response.verbosity",
    "model.llmConfig",
    "model.memoryPolicy",
    "model.maxTurns",
    "model.enableReflection",
    "model.maxReflectionAttempts",
    "model.reflectionModel",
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
        "profile.iconType",
        "profile.iconColor",
        "response.voice",
        "response.style",
        "response.verbosity",
        "model.llmConfig",
        "model.memoryPolicy",
        "model.maxTurns",
        "model.enableReflection",
        "model.maxReflectionAttempts",
        "model.reflectionModel",
        "context.additionalContext",
        "prompts.promptChips",
        "prompts.blockIds",
        "resources.toolIds",
        "resources.knowledgeBaseIds",
        "resources.skillIds",
        "resources.artifactIds",
    }
)
_SYSTEM_AGENT_EDITABLE_PATHS = frozenset(
    {
        "model.enableReflection",
        "model.maxReflectionAttempts",
        "model.reflectionModel",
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
    "profile.iconType": "icon_type",
    "profile.iconColor": "icon_color",
    "response.voice": "voice",
    "response.style": "style",
    "response.verbosity": "verbosity",
    "model.llmConfig": "llm_config",
    "model.memoryPolicy": "memory_policy",
    "model.maxTurns": "max_turns",
    "model.enableReflection": "enable_reflection",
    "model.maxReflectionAttempts": "max_reflection_attempts",
    "model.reflectionModel": "reflection_model",
    "context.additionalContext": "additional_context",
    "prompts.promptChips": "prompt_chips",
}

_MEMORY_POLICY_ADAPTER = TypeAdapter(MemoryPolicy)
_PROMPT_CHIPS_ADAPTER = TypeAdapter(Annotated[list[PromptChip], Field(max_length=PROMPT_CHIP_MAX_ITEMS)])
_REFLECTION_MODEL_ADAPTER = TypeAdapter(JsonSchemaModelId)

logger = get_logger()


def _validate_agent_id(agent_id: str) -> str:
    if not agent_id or agent_id != agent_id.strip():
        raise ToolError("agent_id must be an exact non-blank identifier.", tool_name=_TOOL_NAME)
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


def _validate_agent_change_value(path: str, value: JsonValue) -> JsonValue:
    if path in {"profile.description", "profile.icon", "profile.iconType", "profile.iconColor"}:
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
    if path == "model.enableReflection":
        if not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean")
        return value
    if path == "model.maxReflectionAttempts":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > REFLECTION_ATTEMPTS_CEILING:
            raise ValueError(f"{path} must be an integer between 0 and {REFLECTION_ATTEMPTS_CEILING}")
        return value
    if path == "model.reflectionModel":
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string")
        return _REFLECTION_MODEL_ADAPTER.validate_python(value, strict=True)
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
        return block_ids
    if path in _RESOURCE_FIELD_BY_PATH:
        return _validate_resource_ids(value, path=path)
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
    agent_id: str | None,
    changes: list[EditSettingChange],
    expected_revision: int | None,
) -> None:
    paths = [change.path for change in changes]
    if len(paths) != len(set(paths)):
        raise ToolError("changes must not contain duplicate paths.", tool_name=_TOOL_NAME)

    allowed_paths = _USER_EDITABLE_PATHS if scope == "user" else _AGENT_EDITABLE_PATHS
    invalid_paths = [path for path in paths if path not in allowed_paths]
    if invalid_paths:
        raise ToolError(f"{invalid_paths[0]} is not editable in the {scope} scope.", tool_name=_TOOL_NAME)
    if scope == "user" and agent_id is not None:
        raise ToolError("agent_id is only valid for the agent scope.", tool_name=_TOOL_NAME)

    edits_prompt_composition = "prompts.blockIds" in paths
    if edits_prompt_composition and len(paths) != 1:
        raise ToolError(
            "prompts.blockIds must be updated by itself so the revision-checked write stays atomic.",
            tool_name=_TOOL_NAME,
        )
    if edits_prompt_composition and expected_revision is None:
        raise ToolError(
            "expected_revision from read_settings prompts.revision is required to update prompts.blockIds.",
            tool_name=_TOOL_NAME,
        )
    if not edits_prompt_composition and expected_revision is not None:
        raise ToolError("expected_revision is only valid when updating prompts.blockIds.", tool_name=_TOOL_NAME)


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


async def _update_user_settings(
    user_id: str,
    changes: list[EditSettingChange],
) -> EditUserSettingsResult:
    try:
        settings_service = await get_settings_service()
        updated = SettingsDocument.model_validate(
            await settings_service.update_user_settings(user_id, _user_patch(changes))
        ).model_dump(mode="python", by_alias=True)
        return EditUserSettingsResult(
            values=_setting_values(updated, [change.path for change in changes]),
        )
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise ToolError("Unable to update current settings.", tool_name=_TOOL_NAME) from exc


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
        "model.enableReflection": agent.enable_reflection,
        "model.maxReflectionAttempts": agent.max_reflection_attempts,
        "model.reflectionModel": agent.reflection_model,
        "context.additionalContext": agent.additional_context,
        "prompts.promptChips": [chip.model_dump(mode="json") for chip in effective_prompt_chips(agent.prompt_chips)],
    }


async def _load_agent_resource_values(db: Any, agent_id: str, paths: set[str]) -> dict[str, JsonValue]:
    loaders: dict[str, Awaitable[Any]] = {}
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
        loaded["resources.knowledgeBaseIds"] = runtime_visible_knowledge_base_ids(knowledge_base_ids)
    return loaded


async def _validate_resource_updates(
    db: Any,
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
            **assignment_authorizer_kwargs(authorize_kb_assignment),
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


async def _settings_kb_assignment_authorizer() -> KnowledgeBaseAssignmentAuthorizer | None:
    """Apply the execution's KB ceiling to settings-tool mutations."""
    scoped_ids = get_knowledge_bases()
    if scoped_ids is None:
        return None
    principal = get_auth_principal()
    if principal is not None and has_runtime_scope_context(principal):
        # Runtime principals carry the verified path and exact projection on
        # the principal, so no HTTP selector is needed to rebuild authority.
        from app.endpoints.knowledge_bases.helpers import knowledge_base_assignment_authorizer

        scope_request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
        return await knowledge_base_assignment_authorizer(scope_request, principal)

    readable = frozenset(scoped_ids)

    async def scoped_read_only(
        kb_ids: list[str],
        _session: Any | None = None,
    ) -> KnowledgeBaseAssignmentAuthorization:
        # Selected-scope path data is deliberately not serialized into tool
        # arguments. Fail management closed while retaining the already
        # projected readable set, rather than treating the tool as unscoped.
        return KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset(kb_id for kb_id in kb_ids if kb_id in readable),
            manageable_ids=frozenset(),
        )

    return scoped_read_only


def _agent_updates(
    agent: AgentConfig,
    changes: list[EditSettingChange],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    updates: dict[str, Any] = {}
    raw_resources: dict[str, list[str]] = {}
    for change in changes:
        if change.path in _RESOURCE_FIELD_BY_PATH:
            raw_resources[_RESOURCE_FIELD_BY_PATH[change.path]] = list(change.value)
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
    if tools:
        try:
            tool_registry.invalidate_tenant_state()
        except Exception as exc:  # noqa: BLE001 - the database mutation already committed.
            logger.warning(
                f"Failed to invalidate tool state after edit_settings: {redact_text(str(exc))}",
                event="edit_settings.cache_invalidation_failed",
                data={"agent_id": agent_id, "cache": "tools"},
            )
    try:
        registry = shared_registry.get_agent_registry()
        await registry.invalidate_cache(agent_id)
    except Exception as exc:  # noqa: BLE001 - the database mutation already committed.
        logger.warning(
            f"Failed to invalidate agent state after edit_settings: {redact_text(str(exc))}",
            event="edit_settings.cache_invalidation_failed",
            data={"agent_id": agent_id, "cache": "agent"},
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
        actor_principal_type="user",
        action="agent.config.update",
        resource_type="agent",
        resource_id=agent_id,
        before=before,
        after=after,
    )


async def _update_prompt_composition(
    *,
    runtime: ToolRuntimeContext,
    agent: AgentConfig,
    block_ids: list[str],
    expected_revision: int,
) -> EditAgentPromptSettingsResult:
    registry = shared_registry.get_agent_registry()
    runtime_agent = await registry.get_agent_by_id(agent.id)
    if runtime_agent is None:
        raise ToolError("Agent not found or unavailable.", tool_name=_TOOL_NAME)
    role = validate_agent_execution_role(runtime_agent.role)
    catalog = await build_agent_prompt_catalog(
        agent.name,
        owner_agent_id=agent.id,
        role=role,
    )
    project_prompt_block_ids(catalog, block_ids)

    prompt_config_service = await get_prompt_config_service()
    before_row = await prompt_config_service.get_tenant_prompt_config(agent_id=agent.id)
    if before_row is None:
        raise RuntimeError("agent prompt snapshot is unavailable")
    persisted = await prompt_config_service.publish_tenant_prompt_config(
        agent_id=agent.id,
        agent_name=agent.name,
        role=role,
        block_ids=block_ids,
        custom_instructions=before_row.custom_instructions,
        actor_user_id=runtime.identity.user_id,
        expected_revision=expected_revision,
        block_mutations=[],
    )
    before = prompt_config_service.to_runtime_config(before_row)
    after = prompt_config_service.to_runtime_config(persisted)
    await _record_agent_settings_audit(
        runtime=runtime,
        agent_id=agent.id,
        before={"prompts.blockIds": before["block_ids"], "prompts.revision": before["revision"]},
        after={"prompts.blockIds": after["block_ids"], "prompts.revision": after["revision"]},
    )
    return EditAgentPromptSettingsResult(
        agent_id=agent.id,
        agent_name=agent.name,
        revision=persisted.revision,
        values=[SettingValue(path="prompts.blockIds", value=persisted.block_ids)],
    )


async def _update_agent_settings(
    *,
    runtime: ToolRuntimeContext,
    agent_id: str,
    changes: list[EditSettingChange],
    expected_revision: int | None,
) -> EditAgentSettingsResult | EditAgentPromptSettingsResult:
    try:
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if agent is None or not agent.is_active or agent.id is None:
            raise ToolError("Agent not found or unavailable.", tool_name=_TOOL_NAME)

        paths = [change.path for change in changes]
        if paths == ["prompts.blockIds"]:
            assert expected_revision is not None
            return await _update_prompt_composition(
                runtime=runtime,
                agent=agent,
                block_ids=list(changes[0].value),
                expected_revision=expected_revision,
            )

        if agent.is_system_agent and not is_main_agent(agent):
            forbidden_paths = [path for path in paths if path not in _SYSTEM_AGENT_EDITABLE_PATHS]
            if forbidden_paths:
                raise ToolError("Cannot edit this system agent setting.", tool_name=_TOOL_NAME)

        updates, raw_resources = _agent_updates(agent, changes)
        authorize_kb_assignment = await _settings_kb_assignment_authorizer()
        resource_paths = set(paths) & set(_RESOURCE_FIELD_BY_PATH)
        before_values = _agent_base_values(agent)
        before_values.update(await _load_agent_resource_values(db, agent_id, resource_paths))
        validated_resources = await _validate_resource_updates(
            db,
            agent_id,
            raw_resources,
            authorize_kb_assignment=authorize_kb_assignment,
        )

        async with db.async_session_factory() as session:
            if "kb_ids" in validated_resources:
                validated_resources["kb_ids"] = await validate_knowledge_base_ids(
                    db,
                    validated_resources["kb_ids"],
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    **assignment_authorizer_kwargs(authorize_kb_assignment),
                )
            resolved_tool_ids: list[str] | None = None
            preserve_existing_tool_sources = False
            if validated_resources:
                resolved_tool_ids, preserve_existing_tool_sources = await resolve_agent_tool_snapshot(
                    session,
                    agent_id,
                    requested_tool_ids=validated_resources.get("tool_ids"),
                    requested_kb_ids=validated_resources.get("kb_ids"),
                    requested_skill_ids=validated_resources.get("skill_ids"),
                    requested_artifact_ids=validated_resources.get("artifact_ids"),
                )
            updated_agent = await db.update_agent_configuration_in_session(
                session,
                agent_id,
                updates,
                tool_ids=resolved_tool_ids,
                kb_ids=validated_resources.get("kb_ids"),
                skill_ids=validated_resources.get("skill_ids"),
                artifact_ids=validated_resources.get("artifact_ids"),
                preserve_existing_tool_sources=preserve_existing_tool_sources,
            )
            if updated_agent is None:
                raise ToolError("Agent not found or unavailable.", tool_name=_TOOL_NAME)
            await session.commit()

        after_values = _agent_base_values(updated_agent)
        if "tool_ids" in validated_resources:
            after_values["resources.toolIds"] = list(resolved_tool_ids or [])
        if "kb_ids" in validated_resources:
            scoped_ids = get_knowledge_bases()
            after_values["resources.knowledgeBaseIds"] = (
                [kb_id for kb_id in validated_resources["kb_ids"] if kb_id in scoped_ids]
                if scoped_ids is not None
                else runtime_visible_knowledge_base_ids(validated_resources["kb_ids"])
            )
        if "skill_ids" in validated_resources:
            after_values["resources.skillIds"] = validated_resources["skill_ids"]
        if "artifact_ids" in validated_resources:
            after_values["resources.artifactIds"] = validated_resources["artifact_ids"]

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
    except PromptConfigRevisionConflict as exc:
        raise ToolError(
            f"Prompt configuration changed; read prompts.revision again (current revision: {exc.current_revision}).",
            tool_name=_TOOL_NAME,
        ) from exc
    except (
        InvalidToolAssignmentsError,
        PromptBlockContractError,
        SQLAlchemyError,
        TypeError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise ToolError("Unable to update agent settings.", tool_name=_TOOL_NAME) from exc


@tool(
    name=_TOOL_NAME,
    label="Edit Settings",
    description=(
        "Update exact current-user or active-agent settings paths. Call read_settings first to learn paths and current "
        "values. User scope updates the authenticated user's application preferences. Agent scope defaults to the "
        "executing agent unless agent_id is provided. prompts.blockIds must be the only change and requires the "
        "current prompts.revision as expected_revision."
    ),
    tags=["settings", "preferences", "configuration", "write"],
    group="Settings",
    icon="pencil_square",
    auth="user",
    require_approval=True,
    cache="never",
)
async def edit_settings(
    scope: SettingsScopeName,
    changes: EditSettingsChanges,
    agent_id: AgentId | None = None,
    expected_revision: ExpectedRevision | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> EditSettingsResult:
    """Apply a bounded, approval-gated settings change set.

    Args:
        scope: Update current-user application settings or active-agent configuration.
        changes: One to eight exact path/value replacements learned from read_settings.
        agent_id: Exact active-agent ID. Agent scope defaults to the executing agent ID.
        expected_revision: Required only for prompts.blockIds optimistic concurrency control.
    """
    user_id = runtime.identity.user_id
    if user_id is None:
        raise ToolError("edit_settings requires user_id context", tool_name=_TOOL_NAME)
    _validate_request(scope, agent_id, changes, expected_revision)

    if scope == "user":
        return await _update_user_settings(user_id, changes)
    if not get_is_tenant_admin():
        raise ToolError("Tenant admin permission is required to edit agent settings.", tool_name=_TOOL_NAME)

    resolved_agent_id = agent_id or runtime.identity.agent_id
    if resolved_agent_id is None:
        raise ToolError(
            "agent scope requires agent_id when no executing agent ID is available.",
            tool_name=_TOOL_NAME,
        )
    return await _update_agent_settings(
        runtime=runtime,
        agent_id=_validate_agent_id(resolved_agent_id),
        changes=changes,
        expected_revision=expected_revision,
    )
