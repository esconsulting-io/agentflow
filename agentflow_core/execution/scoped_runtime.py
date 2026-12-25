"""Apply runtime-auth scoped config to chat request preparation.

Runtime auth exchange resolves provider scope paths and effective config before
chat receives a session token. This module consumes that already-authenticated
context; it does not resolve providers or call scoped storage.
"""

from __future__ import annotations

from collections.abc import Sequence
import copy
from dataclasses import dataclass
from typing import Any, TypeGuard
import uuid

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.context import tool_context
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.model_policy_snapshot import (
    RuntimeModelPolicyOverlay,
    combine_runtime_model_policy_overlays,
)
from agentflow_core.identity.authorization import principal_can_administer_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.settings_patch import SETTINGS_SECTION_MODELS, SettingsPatch
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.plugins.registry import is_builtin_provider
from agentflow_core.utils.json_merge import merge_json_objects
from agentflow_core.utils.validation import exact_str_or_none

logger = get_logger()


def effective_memory_policy(
    agent_policy: MemoryPolicy,
    request_override: MemoryPolicy | None,
    principal: AuthenticatedPrincipal | None,
    *,
    memory_enabled: bool,
    chat_search_enabled: bool = False,
) -> MemoryPolicy:
    """The policy one agent run uses.

    The request override replaces the agent's policy; the result is bounded by the principal's scoped maximum.
    Saved-memory and past-chat recall are each bounded by their independent run permission.
    """

    policy = constrain_runtime_memory_policy(
        request_override if request_override is not None else agent_policy,
        principal,
    )
    return policy.model_copy(
        update={
            "archival_auto_recall": policy.archival_auto_recall and memory_enabled,
            "include_user_core": policy.include_user_core and memory_enabled,
            "include_agent_core": policy.include_agent_core and memory_enabled,
            "conversation_auto_recall": policy.conversation_auto_recall and chat_search_enabled,
        }
    )


_MODEL_ACCESS_KEYS = ("modelAccess", "model_access", "llm", "models")
_EFFECTIVE_RESOURCE_BINDINGS_KEY = "effectiveResourceBindings"
_RESOURCE_BINDINGS_KEY = "resourceBindings"
_RESOURCE_BINDINGS_SNAKE_KEY = "resource_bindings"
_RESOURCE_DECISIONS_KEY = "resourceDecisions"
_RESOURCE_DECISIONS_SNAKE_KEY = "resource_decisions"
_EFFECTIVE_CONFIG_DETAIL_KEY = "effectiveConfigDetail"
_GOVERNED_RESOURCE_TYPES_KEY = "governedResourceTypes"
_RESOURCES_KEY = "resources"
_SETTINGS_KEY = "settings"

_RESOURCE_FIELD_BY_TYPE = {
    "knowledge_base": "knowledge_bases",
    "knowledge_bases": "knowledge_bases",
    "kb": "knowledge_bases",
    "skill": "skills",
    "skills": "skills",
    "artifact": "artifacts",
    "artifact_type": "artifacts",
    "artifacts": "artifacts",
}


@dataclass(frozen=True, slots=True)
class ScopedRuntimeResources:
    knowledge_bases: list[str] | None = None
    skills: list[str] | None = None
    artifacts: list[str] | None = None


@dataclass(frozen=True, slots=True)
class RuntimeResourceDecision:
    resource_type: str
    resource_id: str
    strategy: str
    binding_action: str
    enabled: bool | None
    binding_document: dict[str, Any]
    scope_type: str
    scope_id: str


def has_runtime_scope_context(principal: AuthenticatedPrincipal | None) -> TypeGuard[AuthenticatedPrincipal]:
    """Return whether an authenticated principal carries a resolved scope path."""
    if principal is None:
        return False
    provider = principal.runtime_provider or principal.runtime_context.get("provider")
    if not isinstance(provider, str) or not provider or is_builtin_provider(provider):
        return False
    return bool(principal.runtime_scope_path)


def merge_runtime_effective_settings(
    user_settings: dict[str, Any], principal: AuthenticatedPrincipal | None
) -> dict[str, Any]:
    """Overlay scoped settings from the runtime session onto tenant/user settings.

    Expected effective-config shape:
      {"settings": {"model": {...}, "general": {...}, ...}}

    Runtime-session authentication validates the scoped settings document
    before placing it on the principal, so this consumer only merges it.
    """
    # Tenant-mode integrations use the admin settings as the sole source of
    # chat preferences, including sessions carrying legacy HQ/account overrides.
    if extension_registry.uses_tenant_chat_settings() or not has_runtime_scope_context(principal):
        return user_settings

    effective_config = principal.runtime_effective_config
    scoped_settings = _settings_document(effective_config) if isinstance(effective_config, dict) else {}
    merged = merge_json_objects(user_settings, scoped_settings)
    # Signed sessions cannot grant access beyond the user's consent. New permissions require an explicit grant.
    scoped_capabilities = scoped_settings.get("capabilities", {})
    for name in ("memoryEnabled", "memoryLearningEnabled", "chatSearchEnabled"):
        granted = scoped_capabilities.get(name, name == "memoryEnabled")
        merged["capabilities"][name] = user_settings["capabilities"][name] and granted
    return merged


def constrain_runtime_memory_policy(policy: MemoryPolicy, principal: AuthenticatedPrincipal | None) -> MemoryPolicy:
    """Constrain request/agent memory policy by the signed scoped maximum."""
    if not has_runtime_scope_context(principal):
        return policy
    effective_config = principal.runtime_effective_config
    if not isinstance(effective_config, dict):
        return policy
    raw = effective_config.get("memoryPolicy") or effective_config.get("memory_policy")
    if not isinstance(raw, dict):
        settings = effective_config.get(_SETTINGS_KEY)
        raw = settings.get("memoryPolicy") if isinstance(settings, dict) else None
    decision_document = runtime_configuration_document(principal, resource_type="memory_policy")
    if not isinstance(raw, dict) and decision_document is None:
        return policy
    if decision_document is not None and not decision_document:
        return policy
    scoped_document = merge_json_objects(policy.model_dump(), raw if isinstance(raw, dict) else {})
    if decision_document is not None:
        scoped_document = merge_json_objects(scoped_document, decision_document)
    scoped = MemoryPolicy.model_validate(scoped_document)
    return MemoryPolicy(
        archival_auto_recall=policy.archival_auto_recall and scoped.archival_auto_recall,
        conversation_auto_recall=policy.conversation_auto_recall and scoped.conversation_auto_recall,
        min_score=max(policy.min_score, scoped.min_score),
        archival_limit=min(policy.archival_limit, scoped.archival_limit),
        conversation_limit=min(policy.conversation_limit, scoped.conversation_limit),
        conversation_max_chars=min(policy.conversation_max_chars, scoped.conversation_max_chars),
        include_user_core=policy.include_user_core and scoped.include_user_core,
        include_agent_core=policy.include_agent_core and scoped.include_agent_core,
    )


def validate_runtime_effective_config(effective_config: dict[str, Any]) -> dict[str, Any]:
    """Validate settings embedded in a signed runtime effective config."""

    normalized_config = _migrate_legacy_scoped_show_reasoning(effective_config)
    misplaced_sections = sorted(SETTINGS_SECTION_MODELS.keys() & normalized_config.keys())
    if misplaced_sections:
        joined = ", ".join(misplaced_sections)
        raise ValueError(f"runtime effective settings must be nested under settings: {joined}")

    validated = copy.deepcopy(normalized_config)
    if _SETTINGS_KEY in normalized_config:
        validated[_SETTINGS_KEY] = SettingsPatch.model_validate(normalized_config[_SETTINGS_KEY]).to_update_dict()
    return validated


def _migrate_legacy_scoped_show_reasoning(effective_config: dict[str, Any]) -> dict[str, Any]:
    """Repair the exact root-level override shape written by the legacy chat-settings admin path."""
    general = effective_config.get("general")
    if (
        not isinstance(general, dict)
        or set(general) != {"show_reasoning"}
        or type(general["show_reasoning"]) is not bool
    ):
        return effective_config

    existing_settings = effective_config.get(_SETTINGS_KEY, {})
    if not isinstance(existing_settings, dict):
        return effective_config
    existing_general = existing_settings.get("general", {})
    if not isinstance(existing_general, dict):
        return effective_config

    normalized = copy.deepcopy(effective_config)
    normalized.pop("general")
    normalized_general = dict(existing_general)
    normalized_general["showReasoning"] = general["show_reasoning"]
    normalized_settings = dict(existing_settings)
    normalized_settings["general"] = normalized_general
    normalized[_SETTINGS_KEY] = normalized_settings
    return normalized


def merge_runtime_effective_model_policy(
    policy: TenantModelPolicy, principal: AuthenticatedPrincipal | None
) -> TenantModelPolicy:
    """Overlay runtime-scoped model availability onto the tenant policy.

    The admin side may persist scoped config with either snake_case or camelCase
    availability fields. These fields are an additional restriction; they never
    widen the tenant policy.
    """
    overlay = combine_runtime_model_policy_overlays(
        runtime_model_policy_overlay(principal),
    )
    return apply_runtime_model_policy_overlay(policy, overlay) if overlay is not None else policy


def capture_runtime_model_policy_overlay(
    principal: AuthenticatedPrincipal | None,
    inherited: RuntimeModelPolicyOverlay | None = None,
) -> RuntimeModelPolicyOverlay | None:
    """Capture authenticated restrictions plus any trusted parent-job snapshot."""
    return combine_runtime_model_policy_overlays(
        inherited,
        runtime_model_policy_overlay(principal),
    )


def capture_current_runtime_model_policy_overlay() -> RuntimeModelPolicyOverlay | None:
    """Capture the authenticated request policy plus any inherited queued-job policy."""

    return capture_runtime_model_policy_overlay(tool_context.get_auth_principal())


def runtime_model_policy_overlay(principal: AuthenticatedPrincipal | None) -> RuntimeModelPolicyOverlay | None:
    """Snapshot request-scoped model availability without retaining principal credentials."""

    active_principal = tool_context.get_auth_principal()
    if principal is None:
        principal = active_principal
    projection = combine_runtime_model_policy_overlays(
        RuntimeModelPolicyOverlay.from_payload(principal.runtime_model_policy_overlay if principal else None),
        RuntimeModelPolicyOverlay.from_payload(
            active_principal.runtime_model_policy_overlay
            if active_principal is not None and active_principal is not principal
            else None
        ),
    )
    if not has_runtime_scope_context(principal):
        return projection

    effective_config = principal.runtime_effective_config
    if not isinstance(effective_config, dict) or not effective_config:
        return projection

    model_access = _model_access_document(effective_config)
    if not model_access:
        return projection

    disabled_providers = _strict_model_policy_set(model_access, "disabled_providers", "disabledProviders")
    disabled_models = _strict_model_policy_set(model_access, "disabled_models", "disabledModels")
    allowed_models = _strict_model_policy_set(model_access, "allowed_models", "allowedModels")
    if disabled_providers is None and disabled_models is None and allowed_models is None:
        return projection

    scoped_overlay = RuntimeModelPolicyOverlay(
        allowed_models=frozenset(allowed_models) if allowed_models is not None else None,
        disabled_providers=frozenset(disabled_providers) if disabled_providers is not None else None,
        disabled_models=frozenset(disabled_models) if disabled_models is not None else None,
    )
    return combine_runtime_model_policy_overlays(projection, scoped_overlay)


def _strict_model_policy_set(document: dict[str, Any], snake_key: str, camel_key: str) -> set[str] | None:
    present = [key for key in (snake_key, camel_key) if key in document]
    if len(present) > 1:
        raise ValueError(f"runtime model policy cannot define both {snake_key} and {camel_key}")
    if not present:
        return None
    key = present[0]
    value = document[key]
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"runtime model policy {key} must be a list of strings or null")
    members: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item or item != item.strip():
            raise ValueError(f"runtime model policy {key}[{index}] must be a non-empty unpadded string")
        if item in members:
            raise ValueError(f"runtime model policy {key} cannot contain duplicates")
        members.add(item)
    return members


def apply_runtime_model_policy_overlay(
    policy: TenantModelPolicy,
    overlay: RuntimeModelPolicyOverlay,
) -> TenantModelPolicy:
    """Apply a previously authenticated runtime model-policy restriction."""

    allowed_models = policy.allowed_models
    enabled_models = policy.enabled_models
    runtime_allowed_models = policy.runtime_allowed_models
    if overlay.allowed_models is not None:
        allowed_models &= overlay.allowed_models
        enabled_models &= overlay.allowed_models
        runtime_allowed_models = (
            overlay.allowed_models
            if runtime_allowed_models is None
            else runtime_allowed_models & overlay.allowed_models
        )

    return TenantModelPolicy(
        mode=policy.mode,
        configured_providers=policy.configured_providers,
        allowed_models=allowed_models,
        enabled_models=enabled_models,
        disabled_providers=(
            policy.disabled_providers | overlay.disabled_providers
            if overlay.disabled_providers is not None
            else policy.disabled_providers
        ),
        disabled_models=(
            policy.disabled_models | overlay.disabled_models
            if overlay.disabled_models is not None
            else policy.disabled_models
        ),
        enabled_embedding_models=policy.enabled_embedding_models,
        default_image_generation_model=policy.default_image_generation_model,
        default_council_models=policy.default_council_models,
        runtime_allowed_models=runtime_allowed_models,
    )


def apply_runtime_effective_resources_to_request(
    request: Any, principal: AuthenticatedPrincipal | None
) -> ScopedRuntimeResources:
    """Apply scoped resource maximums without allowing caller input to widen them."""
    resources = runtime_effective_resources(principal)
    decisions = runtime_resource_decisions(principal)
    for field_name in ("knowledge_bases", "skills", "artifacts"):
        maximum = getattr(resources, field_name)
        requested = getattr(request, field_name, None)
        if requested is not None:
            denied_by_decision = [
                resource_id
                for resource_id in requested
                if not _catalog_resource_is_enabled(decisions, field=field_name, resource_id=resource_id)
            ]
            if denied_by_decision:
                raise ValueError(
                    f"Requested {field_name.replace('_', ' ')} are unavailable in this execution scope: "
                    + ", ".join(denied_by_decision)
                )
        if maximum is None:
            continue
        if requested is None:
            setattr(request, field_name, list(maximum))
            continue
        denied = [resource_id for resource_id in requested if resource_id not in maximum]
        if denied:
            raise ValueError(
                f"Requested {field_name.replace('_', ' ')} are unavailable in this execution scope: "
                + ", ".join(denied)
            )
    return resources


def runtime_effective_resources(principal: AuthenticatedPrincipal | None) -> ScopedRuntimeResources:
    """Extract run resource allowlists from runtime effective config detail."""
    return _runtime_effective_resources(principal, decisions=runtime_resource_decisions(principal))


def _runtime_effective_resources(
    principal: AuthenticatedPrincipal | None,
    *,
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
) -> ScopedRuntimeResources:
    """Build effective resources while reusing an already parsed decision set."""
    if not has_runtime_scope_context(principal):
        return ScopedRuntimeResources()

    effective_config = principal.runtime_effective_config
    config_resources = _resources_document(effective_config if isinstance(effective_config, dict) else {})
    effective_bindings, governed_resource_types = _effective_resource_binding_projection(principal)
    binding_resources = _resources_from_bindings(effective_bindings, governed_resource_types)
    return ScopedRuntimeResources(
        knowledge_bases=_overlay_catalog_resources(
            configured=config_resources.knowledge_bases,
            bound=binding_resources.knowledge_bases,
            decisions=decisions,
            field="knowledge_bases",
        ),
        skills=_overlay_catalog_resources(
            configured=config_resources.skills,
            # Skill bindings are sparse availability overrides, not a complete
            # catalog. The tenant's active agent_skills assignments supply the
            # baseline; runtime_resource_is_enabled applies individual decisions.
            # Only an explicit resources.skills list may narrow that baseline.
            bound=None,
            decisions=decisions,
            field="skills",
        ),
        artifacts=_overlay_catalog_resources(
            configured=config_resources.artifacts,
            # Artifact bindings are sparse catalog overrides, just like skills.
            # Preserve agent assignments unless an explicit resources.artifacts
            # list narrows them; individual decisions still apply at runtime.
            bound=None,
            decisions=decisions,
            field="artifacts",
        ),
    )


def runtime_resource_decisions(
    principal: AuthenticatedPrincipal | None,
) -> dict[tuple[str, str], RuntimeResourceDecision]:
    """Read exact, registered resource decisions from signed runtime context."""

    if not has_runtime_scope_context(principal):
        return {}
    runtime_context = principal.runtime_context
    detail = runtime_context.get(_EFFECTIVE_CONFIG_DETAIL_KEY)
    if not isinstance(detail, dict):
        return {}
    raw_decisions = detail.get(_RESOURCE_DECISIONS_KEY)
    if raw_decisions is None:
        raw_decisions = detail.get(_RESOURCE_DECISIONS_SNAKE_KEY)
    if raw_decisions is None:
        return {}
    if not isinstance(raw_decisions, list):
        raise ValueError("runtime resource decisions must be a list")

    decisions: dict[tuple[str, str], RuntimeResourceDecision] = {}
    valid_strategies = {"enablement", "catalog", "configuration", "partitioned"}
    valid_actions = {"add", "remove", "override"}
    for raw in raw_decisions:
        if not isinstance(raw, dict):
            raise ValueError("runtime resource decision must be an object")
        resource_type = _resource_type(raw.get("resource_type") or raw.get("resourceType"))
        resource_id = exact_str_or_none(raw.get("resource_id") or raw.get("resourceId"))
        strategy = raw.get("strategy")
        registered = raw.get("registered")
        if not resource_type or resource_id is None:
            raise ValueError("runtime resource decision requires resource type and id")
        if registered is not True or strategy not in valid_strategies:
            raise ValueError(f"unregistered scoped runtime resource strategy: {resource_type}")
        if raw.get("version") != "v1":
            raise ValueError("unsupported runtime resource decision version")
        binding_action = raw.get("binding_action") or raw.get("bindingAction")
        if binding_action not in valid_actions:
            raise ValueError("runtime resource decision has invalid binding action")
        enabled = raw.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("runtime resource decision enabled must be boolean or null")
        scope_type = exact_str_or_none(raw.get("scope_type") or raw.get("scopeType"))
        scope_id = exact_str_or_none(raw.get("scope_id") or raw.get("scopeId"))
        if scope_type is None or scope_id is None:
            raise ValueError("runtime resource decision requires source scope")
        binding_document = raw.get("binding_document")
        if binding_document is None:
            binding_document = raw.get("bindingDocument", {})
        if not isinstance(binding_document, dict):
            raise ValueError("runtime resource decision binding document must be an object")
        key = (resource_type, resource_id)
        decisions[key] = RuntimeResourceDecision(
            resource_type=resource_type,
            resource_id=resource_id,
            strategy=strategy,
            binding_action=binding_action,
            enabled=enabled,
            binding_document=copy.deepcopy(binding_document),
            scope_type=scope_type,
            scope_id=scope_id,
        )
    return decisions


def runtime_configuration_document(
    principal: AuthenticatedPrincipal | None, *, resource_type: str
) -> dict[str, Any] | None:
    """Project winning configuration decisions into one canonical runtime document.

    A remove decision resets that configuration resource to the tenant baseline,
    while add/override decisions contribute their already-resolved binding document.
    """
    normalized_type = _resource_type(resource_type)
    document: dict[str, Any] | None = None
    matched = False
    for (decision_type, _resource_id), decision in runtime_resource_decisions(principal).items():
        if decision_type != normalized_type or decision.strategy != "configuration":
            continue
        matched = True
        if decision.binding_action == "remove" or decision.enabled is False:
            continue
        document = merge_json_objects(document or {}, decision.binding_document)
    return document if document is not None else ({} if matched else None)


def filter_runtime_resource_catalog(catalog: Sequence[Any], *, resource_type: str) -> list[Any]:
    """Remove signed-policy denials before catalog content enters the model prompt."""

    principal = tool_context.get_auth_principal()
    return [
        resource
        for resource in catalog
        if runtime_resource_is_enabled(
            principal,
            resource_type=resource_type,
            resource_id=str(getattr(resource, "id", "")) or None,
            resource_name=str(getattr(resource, "name", "")),
        )
    ]


def runtime_resource_is_enabled(
    principal: AuthenticatedPrincipal | None,
    *,
    resource_type: str,
    resource_name: str,
    resource_id: str | None = None,
) -> bool:
    """Apply the signed catalog maximum and winning decision to one resource.

    ``effectiveResourceBindings=[]`` for a governed resource type is an
    explicit deny-all projection. Direct-ID consumers cannot rely only on
    sparse decisions because a valid empty projection has no per-resource row.
    """
    normalized_type = _resource_type(resource_type)
    policy = contributed_resources.resource_policy(normalized_type, resource_name)
    if policy is not None and policy.admin_only and not principal_can_administer_agent_resources(principal):
        return False
    decisions = runtime_resource_decisions(principal)
    _bindings, governed_resource_types = _effective_resource_binding_projection(principal)
    if (
        governed_resource_types is not None
        and normalized_type in governed_resource_types
        and normalized_type == "knowledge_base"
    ):
        normalized_id = exact_str_or_none(resource_id)
        allowed = _runtime_effective_resources(principal, decisions=decisions).knowledge_bases or []
        if normalized_id is None or normalized_id not in allowed:
            return False
    return resource_is_enabled_by_runtime_decisions(
        decisions,
        resource_type=normalized_type,
        resource_name=resource_name,
        resource_id=resource_id,
    )


def runtime_resource_type_is_governed(principal: AuthenticatedPrincipal | None, *, resource_type: str) -> bool:
    """Return whether the signed snapshot contains an exact catalog for this type."""
    _bindings, governed_resource_types = _effective_resource_binding_projection(principal)
    return governed_resource_types is not None and _resource_type(resource_type) in governed_resource_types


def runtime_managed_file_is_enabled(
    principal: AuthenticatedPrincipal | None,
    *,
    kb_id: str,
    document_id: str,
    resource_name: str,
) -> bool:
    """Apply file decisions using the canonical KB-qualified id and legacy aliases."""
    decisions = runtime_resource_decisions(principal)
    normalized_kb_id = exact_str_or_none(kb_id)
    normalized_document_id = exact_str_or_none(document_id)
    normalized_name = exact_str_or_none(resource_name)
    candidates = [
        candidate
        for candidate in (
            f"{normalized_kb_id}/{normalized_document_id}"
            if normalized_kb_id is not None and normalized_document_id is not None
            else None,
            normalized_document_id,
            normalized_name,
        )
        if candidate is not None
    ]
    return all(
        decisions.get(("managed_file", candidate)) is None
        or decisions[("managed_file", candidate)].enabled is not False
        for candidate in candidates
    )


def runtime_denied_managed_file_document_ids(principal: AuthenticatedPrincipal | None, *, kb_id: str) -> list[str]:
    """Return canonical and legacy denied document IDs for search-filter pushdown."""
    prefix = f"{kb_id}/"
    denied: list[str] = []
    for (resource_type, resource_id), decision in runtime_resource_decisions(principal).items():
        if resource_type != "managed_file" or decision.enabled is not False:
            continue
        if resource_id.startswith(prefix):
            document_id = resource_id[len(prefix) :]
            if document_id and document_id not in denied:
                denied.append(document_id)
        elif "/" not in resource_id and resource_id not in denied:
            denied.append(resource_id)
    return denied


def runtime_denied_managed_file_names(principal: AuthenticatedPrincipal | None) -> list[str]:
    """Return legacy unqualified file aliases for pre-ranking source filters."""
    denied: list[str] = []
    for (resource_type, resource_id), decision in runtime_resource_decisions(principal).items():
        if (
            resource_type == "managed_file"
            and decision.enabled is False
            and "/" not in resource_id
            and resource_id not in denied
        ):
            denied.append(resource_id)
    return denied


def resource_is_enabled_by_runtime_decisions(
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
    *,
    resource_type: str,
    resource_name: str,
    resource_id: str | None = None,
) -> bool:
    """Apply pre-parsed decisions to one baseline-authorized resource."""
    normalized_type = _resource_type(resource_type)
    decision = decisions.get((normalized_type, resource_id)) if resource_id else None
    decision = decision or decisions.get((normalized_type, resource_name))
    return decision is None or decision.enabled is not False


def _tool_rules_can_be_checked(
    decisions: dict[tuple[str, str], RuntimeResourceDecision], *, executable: Any, resource_name: str
) -> bool:
    """Whether every rule that restricts a tool by catalog ID can be compared with this tool.

    A tool whose catalog ID is unknown may be the one such a rule forbids, so the caller must refuse it.
    """
    if getattr(executable, "catalog_id", None) is not None:
        return True
    rule_count = sum(
        decision.enabled is False and _is_catalog_id(resource_id)
        for (resource_type, resource_id), decision in decisions.items()
        if resource_type == "tool"
    )
    if rule_count == 0:
        return True
    logger.error(
        "Refused a tool whose catalog ID is unknown: the caller's scope has tool rules by ID",
        event="scoped_runtime.tool_identity_unresolved",
        data={"tenant": get_current_tenant(), "tool_name": resource_name, "rule_count": rule_count},
    )
    return False


def _is_catalog_id(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def executable_is_enabled_by_runtime_decisions(
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
    *,
    executable: Any,
    resource_name: str,
) -> bool:
    """Check the executable plus its MCP server and integration dependencies.

    An agent or sub-agent that is unavailable in the workspace is never enabled.
    """
    role = getattr(executable, "role", None)
    role_value = getattr(role, "value", role)
    if role_value in {"agent", "sub_agent"}:
        if not executable.config.available:
            return False
        if not agent_is_accessible(resource_name, tool_context.get_auth_principal()):
            return False
    resource_type = role_value if role_value in {"agent", "sub_agent", "tool"} else None
    if resource_type == "tool" and not _tool_rules_can_be_checked(
        decisions, executable=executable, resource_name=resource_name
    ):
        return False
    if resource_type is not None and not resource_is_enabled_by_runtime_decisions(
        decisions,
        resource_type=resource_type,
        resource_name=resource_name,
        resource_id=getattr(executable, "_db_agent_id", None) or getattr(executable, "id", None),
    ):
        return False

    mcp_config = getattr(executable, "mcp_config", None)
    server_id = exact_str_or_none(getattr(mcp_config, "server_id", None))
    if server_id is not None and not resource_is_enabled_by_runtime_decisions(
        decisions,
        resource_type="mcp_server",
        resource_name=server_id,
        resource_id=server_id,
    ):
        return False

    for dependency in getattr(executable, "integration_dependencies", ()) or ():
        integration_id = exact_str_or_none(
            (dependency.get("provider_id") or dependency.get("integration_id"))
            if isinstance(dependency, dict)
            else (getattr(dependency, "provider_id", None) or getattr(dependency, "integration_id", None))
        )
        if integration_id is not None and not resource_is_enabled_by_runtime_decisions(
            decisions,
            resource_type="integration",
            resource_name=integration_id,
            resource_id=integration_id,
        ):
            return False
    return True


def _settings_document(effective_config: dict[str, Any]) -> dict[str, Any]:
    settings = effective_config.get(_SETTINGS_KEY)
    return copy.deepcopy(settings) if isinstance(settings, dict) else {}


def _model_access_document(effective_config: dict[str, Any]) -> dict[str, Any]:
    for key in _MODEL_ACCESS_KEYS:
        if key in effective_config:
            value = effective_config[key]
            if not isinstance(value, dict):
                raise ValueError(f"runtime model policy {key} must be an object")
            return copy.deepcopy(value)

    settings = effective_config.get(_SETTINGS_KEY)
    if isinstance(settings, dict):
        for key in _MODEL_ACCESS_KEYS:
            if key in settings:
                value = settings[key]
                if not isinstance(value, dict):
                    raise ValueError(f"runtime model policy settings.{key} must be an object")
                return copy.deepcopy(value)

    return copy.deepcopy(effective_config)


def _resources_document(effective_config: dict[str, Any]) -> ScopedRuntimeResources:
    resources = effective_config.get(_RESOURCES_KEY)
    if not isinstance(resources, dict):
        return ScopedRuntimeResources()
    return ScopedRuntimeResources(
        knowledge_bases=_optional_string_list(resources.get("knowledge_bases")),
        skills=_optional_string_list(resources.get("skills")),
        artifacts=_optional_string_list(resources.get("artifacts")),
    )


def _effective_resource_binding_projection(
    principal: AuthenticatedPrincipal | None,
) -> tuple[list[dict[str, Any]] | None, set[str] | None]:
    if principal is None:
        return None, None
    runtime_context = principal.runtime_context
    detail = runtime_context.get(_EFFECTIVE_CONFIG_DETAIL_KEY)
    if not isinstance(detail, dict):
        return None, None

    if _EFFECTIVE_RESOURCE_BINDINGS_KEY in detail:
        bindings = detail[_EFFECTIVE_RESOURCE_BINDINGS_KEY]
        if bindings is None:
            return None, None
        governed_resource_types = detail.get(_GOVERNED_RESOURCE_TYPES_KEY)
        if not isinstance(bindings, list) or not isinstance(governed_resource_types, list):
            return [], set(_RESOURCE_FIELD_BY_TYPE)
        return (
            [binding for binding in bindings if isinstance(binding, dict)],
            {_resource_type(resource_type) for resource_type in governed_resource_types},
        )

    return _legacy_effective_resource_binding_projection(detail)


def _legacy_effective_resource_binding_projection(
    detail: dict[str, Any],
) -> tuple[list[dict[str, Any]] | None, set[str] | None]:
    """Safely reduce bindings from runtime tokens issued before the effective projection existed."""
    bindings = detail.get(_RESOURCE_BINDINGS_KEY)
    if bindings is None:
        bindings = detail.get(_RESOURCE_BINDINGS_SNAKE_KEY)
    if bindings is None:
        return None, None
    if not isinstance(bindings, list):
        raise ValueError("Runtime resource bindings must be a list")
    if not bindings:
        return None, None

    governed_resource_types: set[str] = set()
    effective: dict[tuple[str, str], dict[str, Any]] = {}
    for binding in bindings:
        if not isinstance(binding, dict):
            raise ValueError("Runtime resource binding must be an object")
        resource_type = _resource_type(binding.get("resource_type") or binding.get("resourceType"))
        resource_id = binding.get("resource_id") or binding.get("resourceId")
        if not resource_type or not isinstance(resource_id, str) or not resource_id:
            raise ValueError("Runtime resource binding requires resource type and id")
        governed_resource_types.add(resource_type)
        key = (resource_type, resource_id)
        action = binding.get("binding_action") or binding.get("bindingAction")
        if action == "remove":
            effective.pop(key, None)
        elif action in {"add", "override"}:
            effective[key] = binding
        else:
            raise ValueError("Runtime resource binding requires add, override, or remove action")

    return list(effective.values()), governed_resource_types


def _resources_from_bindings(
    bindings: list[dict[str, Any]] | None,
    governed_resource_types: set[str] | None,
) -> ScopedRuntimeResources:
    if bindings is None or governed_resource_types is None:
        return ScopedRuntimeResources()

    grouped: dict[str, list[str]] = {"knowledge_bases": [], "skills": [], "artifacts": []}
    for binding in bindings:
        resource_type = _resource_type(binding.get("resource_type") or binding.get("resourceType"))
        field = _RESOURCE_FIELD_BY_TYPE.get(resource_type)
        if field is None:
            continue
        resource_id = binding.get("resource_id") or binding.get("resourceId")
        if isinstance(resource_id, str) and resource_id and resource_id not in grouped[field]:
            grouped[field].append(resource_id)
    governed_fields = {
        field
        for resource_type in governed_resource_types
        if (field := _RESOURCE_FIELD_BY_TYPE.get(_resource_type(resource_type))) is not None
    }
    return ScopedRuntimeResources(
        knowledge_bases=grouped["knowledge_bases"] if "knowledge_bases" in governed_fields else None,
        skills=grouped["skills"] if "skills" in governed_fields else None,
        artifacts=grouped["artifacts"] if "artifacts" in governed_fields else None,
    )


def _overlay_catalog_resources(
    *,
    configured: list[str] | None,
    bound: list[str] | None,
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
    field: str,
) -> list[str] | None:
    """Apply sparse scoped decisions without replacing untouched defaults."""
    relevant = [
        (resource_id, decision)
        for (resource_type, resource_id), decision in decisions.items()
        if _RESOURCE_FIELD_BY_TYPE.get(resource_type) == field and decision.strategy == "catalog"
    ]
    # A runtime exchange signs only the sparse scope overlay; the tenant and
    # agent catalog remains authoritative server-side. A negative decision on
    # one resource must therefore not turn an omitted baseline into ``[]`` and
    # hide every untouched default.
    if configured is None and bound is None:
        return None
    if bound is not None and not relevant:
        return list(bound)

    result = list(configured or [])
    for resource_id in bound or []:
        if resource_id not in result:
            result.append(resource_id)
    for resource_id, decision in relevant:
        if decision.enabled is False:
            result = [candidate for candidate in result if candidate != resource_id]
    return result


def _catalog_resource_is_enabled(
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
    *,
    field: str,
    resource_id: str,
) -> bool:
    return all(
        decision.enabled is not False
        for (resource_type, candidate_id), decision in decisions.items()
        if candidate_id == resource_id
        and _RESOURCE_FIELD_BY_TYPE.get(resource_type) == field
        and decision.strategy == "catalog"
    )


def _optional_string_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        return None
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            return None
        if item not in result:
            result.append(item)
    return result


def _resource_type(value: Any) -> str:
    """A resource type exactly as stored: bindings hold canonical snake_case (CHECKed against the registry)."""
    return value if isinstance(value, str) else ""
