"""Apply runtime-auth scoped config to chat request preparation.

Runtime auth exchange resolves provider scope paths and effective config before
chat receives a session token. This module consumes that already-authenticated
context; it does not resolve providers or call scoped storage.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from framework.services.settings_service import SETTINGS_SECTION_MODELS, SettingsPatch
from framework.services.tenant_llm_service import TenantModelPolicy

_MODEL_ACCESS_KEYS = ("modelAccess", "model_access", "llm", "models")
_EFFECTIVE_RESOURCE_BINDINGS_KEY = "effectiveResourceBindings"
_RESOURCE_BINDINGS_KEY = "resourceBindings"
_RESOURCE_BINDINGS_SNAKE_KEY = "resource_bindings"
_EFFECTIVE_CONFIG_DETAIL_KEY = "effectiveConfigDetail"
_GOVERNED_RESOURCE_TYPES_KEY = "governedResourceTypes"
_RESOURCES_KEY = "resources"
_SETTINGS_KEY = "settings"
_NOOP_RUNTIME_PROVIDERS = frozenset(("", "default", "noop", "none"))

_RESOURCE_FIELD_BY_TYPE = {
    "knowledge_base": "knowledge_bases",
    "knowledge_bases": "knowledge_bases",
    "kb": "knowledge_bases",
    "skill": "skills",
    "skills": "skills",
    "artifact": "artifacts",
    "artifacts": "artifacts",
}


@dataclass(frozen=True, slots=True)
class ScopedRuntimeResources:
    knowledge_bases: list[str] | None = None
    skills: list[str] | None = None
    artifacts: list[str] | None = None


@dataclass(frozen=True, slots=True)
class RuntimeModelPolicyOverlay:
    """Request-scoped model availability detached from the authenticated principal."""

    allowed_models: frozenset[str] | None = None
    disabled_providers: frozenset[str] | None = None
    disabled_models: frozenset[str] | None = None


def has_runtime_scope_context(principal: Any) -> bool:
    """Return whether an authenticated principal carries a resolved scope path."""
    runtime_context = getattr(principal, "runtime_context", None)
    runtime_context = runtime_context if isinstance(runtime_context, dict) else {}
    provider = getattr(principal, "runtime_provider", None) or runtime_context.get("provider")
    if not isinstance(provider, str) or provider.strip().lower() in _NOOP_RUNTIME_PROVIDERS:
        return False
    scope_path = getattr(principal, "runtime_scope_path", None)
    return isinstance(scope_path, (list, tuple)) and bool(scope_path)


def merge_runtime_effective_settings(user_settings: dict[str, Any], principal: Any) -> dict[str, Any]:
    """Overlay scoped settings from the runtime session onto tenant/user settings.

    Expected effective-config shape:
      {"settings": {"model": {...}, "general": {...}, ...}}

    Runtime-session authentication validates the scoped settings document
    before placing it on the principal, so this consumer only merges it.
    """
    if not has_runtime_scope_context(principal):
        return user_settings

    effective_config = getattr(principal, "runtime_effective_config", None)
    if not isinstance(effective_config, dict) or not effective_config:
        return user_settings

    scoped_settings = _settings_document(effective_config)
    if not scoped_settings:
        return user_settings

    return _merge_json_objects(user_settings, scoped_settings)


def validate_runtime_effective_config(effective_config: dict[str, Any]) -> dict[str, Any]:
    """Validate settings embedded in a signed runtime effective config."""
    misplaced_sections = sorted(SETTINGS_SECTION_MODELS.keys() & effective_config.keys())
    if misplaced_sections:
        joined = ", ".join(misplaced_sections)
        raise ValueError(f"runtime effective settings must be nested under settings: {joined}")

    validated = copy.deepcopy(effective_config)
    if _SETTINGS_KEY in effective_config:
        validated[_SETTINGS_KEY] = SettingsPatch.model_validate(effective_config[_SETTINGS_KEY]).to_update_dict()
    return validated


def merge_runtime_effective_model_policy(policy: TenantModelPolicy, principal: Any) -> TenantModelPolicy:
    """Overlay runtime-scoped model availability onto the tenant policy.

    The admin side may persist effective scoped config with either snake_case or
    camelCase availability fields. Treat those scoped fields as the final
    effective availability when present; otherwise keep the tenant policy.
    """
    overlay = runtime_model_policy_overlay(principal)
    return apply_runtime_model_policy_overlay(policy, overlay) if overlay is not None else policy


def runtime_model_policy_overlay(principal: Any) -> RuntimeModelPolicyOverlay | None:
    """Snapshot request-scoped model availability without retaining principal credentials."""
    if not has_runtime_scope_context(principal):
        return None

    effective_config = getattr(principal, "runtime_effective_config", None)
    if not isinstance(effective_config, dict) or not effective_config:
        return None

    model_access = _model_access_document(effective_config)
    if not model_access:
        return None

    disabled_providers = _string_set_field(model_access, "disabled_providers", "disabledProviders")
    disabled_models = _string_set_field(model_access, "disabled_models", "disabledModels")
    allowed_models = _string_set_field(model_access, "allowed_models", "allowedModels")
    if disabled_providers is None and disabled_models is None and allowed_models is None:
        return None

    return RuntimeModelPolicyOverlay(
        allowed_models=frozenset(allowed_models) if allowed_models is not None else None,
        disabled_providers=frozenset(disabled_providers) if disabled_providers is not None else None,
        disabled_models=frozenset(disabled_models) if disabled_models is not None else None,
    )


def apply_runtime_model_policy_overlay(
    policy: TenantModelPolicy,
    overlay: RuntimeModelPolicyOverlay,
) -> TenantModelPolicy:
    """Apply a previously authenticated runtime model-policy snapshot."""

    return TenantModelPolicy(
        mode=policy.mode,
        configured_providers=policy.configured_providers,
        allowed_models=overlay.allowed_models if overlay.allowed_models is not None else policy.allowed_models,
        enabled_models=policy.enabled_models,
        disabled_providers=(
            overlay.disabled_providers if overlay.disabled_providers is not None else policy.disabled_providers
        ),
        disabled_models=overlay.disabled_models if overlay.disabled_models is not None else policy.disabled_models,
    )


def apply_runtime_effective_resources_to_request(request: Any, principal: Any) -> ScopedRuntimeResources:
    """Apply scoped resource defaults to a chat request when the request omits them."""
    resources = runtime_effective_resources(principal)
    if resources.knowledge_bases is not None and getattr(request, "knowledge_bases", None) is None:
        request.knowledge_bases = list(resources.knowledge_bases)
    if resources.skills is not None and getattr(request, "skills", None) is None:
        request.skills = list(resources.skills)
    if resources.artifacts is not None and getattr(request, "artifacts", None) is None:
        request.artifacts = list(resources.artifacts)
    return resources


def runtime_effective_resources(principal: Any) -> ScopedRuntimeResources:
    """Extract run resource allowlists from runtime effective config detail."""
    if not has_runtime_scope_context(principal):
        return ScopedRuntimeResources()

    effective_config = getattr(principal, "runtime_effective_config", None)
    config_resources = _resources_document(effective_config if isinstance(effective_config, dict) else {})
    effective_bindings, governed_resource_types = _effective_resource_binding_projection(principal)
    binding_resources = _resources_from_bindings(effective_bindings, governed_resource_types)

    return ScopedRuntimeResources(
        knowledge_bases=binding_resources.knowledge_bases
        if binding_resources.knowledge_bases is not None
        else config_resources.knowledge_bases,
        skills=(binding_resources.skills if binding_resources.skills is not None else config_resources.skills),
        artifacts=(
            binding_resources.artifacts if binding_resources.artifacts is not None else config_resources.artifacts
        ),
    )


def _settings_document(effective_config: dict[str, Any]) -> dict[str, Any]:
    settings = effective_config.get(_SETTINGS_KEY)
    return copy.deepcopy(settings) if isinstance(settings, dict) else {}


def _model_access_document(effective_config: dict[str, Any]) -> dict[str, Any]:
    for key in _MODEL_ACCESS_KEYS:
        value = effective_config.get(key)
        if isinstance(value, dict):
            return copy.deepcopy(value)

    settings = effective_config.get(_SETTINGS_KEY)
    if isinstance(settings, dict):
        for key in _MODEL_ACCESS_KEYS:
            value = settings.get(key)
            if isinstance(value, dict):
                return copy.deepcopy(value)

    return copy.deepcopy(effective_config)


def _string_set_field(document: dict[str, Any], *keys: str) -> set[str] | None:
    for key in keys:
        value = document.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            return set()
        return {item for item in value if isinstance(item, str) and item and item == item.strip()}
    return None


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
    principal: Any,
) -> tuple[list[dict[str, Any]] | None, set[str] | None]:
    runtime_context = getattr(principal, "runtime_context", None)
    if not isinstance(runtime_context, dict):
        return None, None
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
            {_normalize_resource_type(resource_type) for resource_type in governed_resource_types},
        )

    return _legacy_effective_resource_binding_projection(detail)


def _legacy_effective_resource_binding_projection(
    detail: dict[str, Any],
) -> tuple[list[dict[str, Any]] | None, set[str] | None]:
    """Safely reduce bindings from runtime tokens issued before the effective projection existed."""
    bindings = detail.get(_RESOURCE_BINDINGS_KEY)
    if bindings is None:
        bindings = detail.get(_RESOURCE_BINDINGS_SNAKE_KEY)
    if not isinstance(bindings, list) or not bindings:
        return None, None

    governed_resource_types: set[str] = set()
    effective: dict[tuple[str, str], dict[str, Any]] = {}
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        resource_type = _normalize_resource_type(binding.get("resource_type") or binding.get("resourceType"))
        resource_id = binding.get("resource_id") or binding.get("resourceId")
        if not resource_type or not isinstance(resource_id, str) or not resource_id:
            continue
        governed_resource_types.add(resource_type)
        key = (resource_type, resource_id)
        action = binding.get("binding_action") or binding.get("bindingAction")
        if action == "remove":
            effective.pop(key, None)
        elif action in {"add", "override"}:
            effective[key] = binding

    return list(effective.values()), governed_resource_types


def _resources_from_bindings(
    bindings: list[dict[str, Any]] | None,
    governed_resource_types: set[str] | None,
) -> ScopedRuntimeResources:
    if bindings is None or governed_resource_types is None:
        return ScopedRuntimeResources()

    grouped: dict[str, list[str]] = {"knowledge_bases": [], "skills": [], "artifacts": []}
    for binding in bindings:
        resource_type = _normalize_resource_type(binding.get("resource_type") or binding.get("resourceType"))
        field = _RESOURCE_FIELD_BY_TYPE.get(resource_type)
        if field is None:
            continue
        resource_id = binding.get("resource_id") or binding.get("resourceId")
        if isinstance(resource_id, str) and resource_id and resource_id not in grouped[field]:
            grouped[field].append(resource_id)
    governed_fields = {
        field
        for resource_type in governed_resource_types
        if (field := _RESOURCE_FIELD_BY_TYPE.get(_normalize_resource_type(resource_type))) is not None
    }
    return ScopedRuntimeResources(
        knowledge_bases=grouped["knowledge_bases"] if "knowledge_bases" in governed_fields else None,
        skills=grouped["skills"] if "skills" in governed_fields else None,
        artifacts=grouped["artifacts"] if "artifacts" in governed_fields else None,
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


def _normalize_resource_type(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("-", "_")


def _merge_json_objects(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge_json_objects(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
