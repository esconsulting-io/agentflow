"""Registries for extension contributions without an existing decorator seam."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
import copy
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import inspect
import re
import threading
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter
from fastapi import APIRouter

from framework.base_client import BaseClientSingleton, register_client
from framework.extensions.model_pricing import (
    ExtensionModelPricingContributionError,
    ExtensionModelPricingProvenance,
    ExtensionModelPricingSource,
    build_extension_model_pricing_provenance,
)
from framework.security.redaction import redact_text

if TYPE_CHECKING:
    from framework.llm.model_registry import ModelSpec

ExtensionReadinessCheck = Callable[[], None]
ExtensionScheduledJobHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]
ExtensionShutdownHook = Callable[[], Awaitable[None]]

_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ARTIFACT_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_CHECK_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_ROUTER_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_CLIENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_JOB_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_HOOK_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_STREAMING_TAG_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ExtensionContributionError(ValueError):
    """Raised when an extension declares an invalid contribution."""


class ExtensionReadinessError(RuntimeError):
    """Raised when required extension configuration is unavailable."""


class ExtensionApiRouterMount(StrEnum):
    """The two supported HTTP namespaces for extension routers."""

    API_V1 = "api_v1"
    FIXED_PATH = "fixed_path"


@dataclass(frozen=True, slots=True)
class ExtensionApiRouterContribution:
    """One explicitly named extension router and its host namespace."""

    router_id: str
    router: APIRouter
    mount: ExtensionApiRouterMount


@dataclass(frozen=True, slots=True)
class ExtensionScheduledJobContribution:
    """One extension-owned scheduled job definition and its async handler."""

    job_type: str
    schedule: str
    timezone: str
    handler: ExtensionScheduledJobHandler


@dataclass(frozen=True, slots=True)
class ExtensionPlatformModelPolicyContribution:
    """Code-owned model specs and platform-only replacements from one extension."""

    policy_id: str
    model_specs: Mapping[str, ModelSpec]
    platform_model_replacements: Mapping[str, str]
    production_model_pricing: Mapping[str, ExtensionModelPricingProvenance] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True, slots=True)
class ExtensionStreamingTagsContribution:
    """UI tags whose stream handling is owned by one extension."""

    owner_id: str
    buffered_tags: frozenset[str]
    unbuffered_tags: frozenset[str]


@dataclass(frozen=True, slots=True)
class CatalogExposurePolicyContribution:
    """Installation policy for resources omitted from client configuration catalogs."""

    policy_id: str
    hidden_tools: frozenset[str]
    hidden_artifacts: frozenset[str]


@dataclass(frozen=True, slots=True)
class ToolRuntimePolicyContribution:
    """Installation-wide tools excluded from model selection and execution."""

    policy_id: str
    disabled_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class ResourcePolicyContribution:
    """Installation-owned default assignments and runtime access for one resource."""

    default_agents: tuple[str, ...]
    excluded_agents: tuple[str, ...]
    admin_only: bool


@dataclass(frozen=True, slots=True)
class ExtensionContributionSnapshot:
    resource_policies: Mapping[tuple[str, str], ResourcePolicyContribution]
    agent_tool_defaults: Mapping[str, frozenset[str]]
    agent_artifact_defaults: Mapping[str, frozenset[str]]
    agent_relationship_defaults: Mapping[str, frozenset[str]]
    agent_relationship_exclusions: Mapping[str, frozenset[str]]
    api_routers: Mapping[str, ExtensionApiRouterContribution]
    new_agent_tool_recommendations: tuple[str, ...]
    new_agent_skill_defaults: tuple[str, ...]
    readiness_checks: Mapping[str, ExtensionReadinessCheck]
    client_overrides: Mapping[str, BaseClientSingleton]
    scheduled_jobs: Mapping[str, ExtensionScheduledJobContribution]
    shutdown_hooks: Mapping[str, ExtensionShutdownHook]
    platform_model_policies: Mapping[str, ExtensionPlatformModelPolicyContribution]
    streaming_tags: Mapping[str, ExtensionStreamingTagsContribution]
    catalog_exposure_policies: Mapping[str, CatalogExposurePolicyContribution]
    tool_runtime_policies: Mapping[str, ToolRuntimePolicyContribution]


class ExtensionContributionRegistry:
    """Process-wide contributions from explicitly configured extensions."""

    def __init__(self) -> None:
        self._resource_policies: dict[tuple[str, str], ResourcePolicyContribution] = {}
        self._agent_tool_defaults: dict[str, frozenset[str]] = {}
        self._agent_artifact_defaults: dict[str, frozenset[str]] = {}
        self._agent_relationship_defaults: dict[str, frozenset[str]] = {}
        self._agent_relationship_exclusions: dict[str, frozenset[str]] = {}
        self._api_routers: dict[str, ExtensionApiRouterContribution] = {}
        self._new_agent_tool_recommendations: list[str] = []
        self._new_agent_skill_defaults: list[str] = []
        self._readiness_checks: dict[str, ExtensionReadinessCheck] = {}
        self._client_overrides: dict[str, BaseClientSingleton] = {}
        self._scheduled_jobs: dict[str, ExtensionScheduledJobContribution] = {}
        self._shutdown_hooks: dict[str, ExtensionShutdownHook] = {}
        self._platform_model_policies: dict[str, ExtensionPlatformModelPolicyContribution] = {}
        self._streaming_tags: dict[str, ExtensionStreamingTagsContribution] = {}
        self._catalog_exposure_policies: dict[str, CatalogExposurePolicyContribution] = {}
        self._tool_runtime_policies: dict[str, ToolRuntimePolicyContribution] = {}
        self._disabled_runtime_tools: frozenset[str] = frozenset()
        self._lock = threading.RLock()

    def register_resource_policy(
        self,
        resource_type: Literal["skill", "artifact_type"],
        resource_name: str,
        *,
        default_agents: Iterable[str],
        excluded_agents: Iterable[str] = (),
        admin_only: bool = False,
    ) -> None:
        if resource_type not in {"skill", "artifact_type"}:
            raise ExtensionContributionError("resource_type must be skill or artifact_type")
        if not isinstance(resource_name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", resource_name):
            raise ExtensionContributionError("resource_name must be an exact resource identifier")
        if type(admin_only) is not bool:
            raise ExtensionContributionError("admin_only must be boolean")
        selections: list[tuple[str, ...]] = []
        for values in (default_agents, excluded_agents):
            if isinstance(values, str):
                raise ExtensionContributionError("agent names must be an iterable of exact names")
            names = tuple(values)
            if any(not isinstance(name, str) or not name or name != name.strip() for name in names):
                raise ExtensionContributionError("agent names must be non-empty exact names")
            if len(names) != len(set(names)):
                raise ExtensionContributionError("agent names must not contain duplicates")
            selections.append(names)
        defaults, exclusions = selections
        if set(defaults) & set(exclusions):
            raise ExtensionContributionError("default and excluded agents must not overlap")
        policy = ResourcePolicyContribution(defaults, exclusions, admin_only)
        key = (resource_type, resource_name)
        with self._lock:
            existing = self._resource_policies.get(key)
            if existing is not None and existing != policy:
                raise ExtensionContributionError(f"resource policy {key!r} is already registered")
            self._resource_policies[key] = policy

    def resource_policy(self, resource_type: str, resource_name: str) -> ResourcePolicyContribution | None:
        with self._lock:
            return self._resource_policies.get((resource_type, resource_name))

    def resource_policies(self) -> Mapping[tuple[str, str], ResourcePolicyContribution]:
        with self._lock:
            return dict(self._resource_policies)

    def validate_resource_policies(
        self, *, agent_names: Collection[str], skill_names: Collection[str], artifact_names: Collection[str]
    ) -> None:
        resources = {"skill": set(skill_names), "artifact_type": set(artifact_names)}
        agents = set(agent_names)
        for (kind, name), policy in self.resource_policies().items():
            if name not in resources[kind] or (set(policy.default_agents) | set(policy.excluded_agents)) - agents:
                raise ExtensionContributionError(f"Resource policy {(kind, name)!r} references unregistered resources")

    def register_tool_runtime_policy(self, policy_id: str, *, disabled_tools: Iterable[str]) -> None:
        """Add an installation restriction, independent of catalog visibility or assignments."""
        if not isinstance(policy_id, str) or not _HOOK_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        if isinstance(disabled_tools, str):
            raise ExtensionContributionError("disabled_tools must be an iterable of exact names")
        names = tuple(disabled_tools)
        if not names or any(not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name) for name in names):
            raise ExtensionContributionError("disabled_tools must contain lowercase snake_case tool names")
        if len(names) != len(set(names)):
            raise ExtensionContributionError("disabled_tools must not contain duplicates")
        contribution = ToolRuntimePolicyContribution(policy_id, frozenset(names))
        with self._lock:
            existing = self._tool_runtime_policies.get(policy_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"tool runtime policy {policy_id!r} is already registered")
            self._tool_runtime_policies[policy_id] = contribution
            self._disabled_runtime_tools = self._disabled_runtime_tools | contribution.disabled_tools

    def is_tool_runtime_enabled(self, tool_name: str) -> bool:
        """Check the immutable union without persistence or per-call rebuilding."""
        return tool_name not in self._disabled_runtime_tools

    def register_catalog_exposure_policy(
        self,
        policy_id: str,
        *,
        hidden_tools: Iterable[str] = (),
        hidden_artifacts: Iterable[str] = (),
    ) -> None:
        """Register one additive, process-wide client catalog exposure policy.

        Unknown resource names are intentionally accepted. A policy can therefore
        deploy before the core version that introduces a resource and remain
        installed after a later core version removes it.
        """
        if not isinstance(policy_id, str) or not _HOOK_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        if isinstance(hidden_tools, str) or isinstance(hidden_artifacts, str):
            raise ExtensionContributionError("hidden_tools and hidden_artifacts must be iterables of exact names")

        tools = tuple(hidden_tools)
        artifacts = tuple(hidden_artifacts)
        if not tools and not artifacts:
            raise ExtensionContributionError("a catalog exposure policy must hide at least one tool or artifact")
        invalid_tools = sorted(
            repr(name) for name in tools if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name)
        )
        if invalid_tools:
            raise ExtensionContributionError(
                f"hidden_tools must contain lowercase snake_case tool names: {invalid_tools}"
            )
        invalid_artifacts = sorted(
            repr(name) for name in artifacts if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name)
        )
        if invalid_artifacts:
            raise ExtensionContributionError(
                f"hidden_artifacts must contain lowercase snake_case artifact names: {invalid_artifacts}"
            )
        if len(tools) != len(set(tools)):
            raise ExtensionContributionError("hidden_tools must not contain duplicates")
        if len(artifacts) != len(set(artifacts)):
            raise ExtensionContributionError("hidden_artifacts must not contain duplicates")

        contribution = CatalogExposurePolicyContribution(
            policy_id=policy_id,
            hidden_tools=frozenset(tools),
            hidden_artifacts=frozenset(artifacts),
        )
        with self._lock:
            existing = self._catalog_exposure_policies.get(policy_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"catalog exposure policy {policy_id!r} is already registered")
            self._catalog_exposure_policies[policy_id] = contribution

    def register_platform_model_policy(
        self,
        policy_id: str,
        *,
        model_specs: Mapping[str, ModelSpec],
        platform_model_replacements: Mapping[str, str],
        production_model_pricing: Mapping[str, ExtensionModelPricingSource] | None = None,
    ) -> None:
        """Collect one policy; completed-union validation runs after all extension callbacks."""
        if not isinstance(policy_id, str) or not _HOOK_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        if (
            not isinstance(model_specs, Mapping)
            or not isinstance(platform_model_replacements, Mapping)
            or (production_model_pricing is not None and not isinstance(production_model_pricing, Mapping))
        ):
            raise ExtensionContributionError(
                "model_specs, platform_model_replacements, and production_model_pricing must be mappings"
            )

        # ModelSpec remains mutable for historical callers. Keep registry-owned
        # copies so extension module globals cannot alter a registered schedule.
        specs = copy.deepcopy(dict(model_specs))
        replacements = dict(platform_model_replacements)
        pricing_sources = dict(production_model_pricing or {})
        if not specs and not replacements and not pricing_sources:
            raise ExtensionContributionError("a platform model policy must contribute specs or replacements")

        from framework.llm.model_registry import (
            ModelSpec,
            get_supported_model_ids,
            is_provider_qualified_catalog_model_id,
            validate_model_specs,
        )

        invalid_spec_ids = sorted(
            repr(model_id) for model_id in specs if not is_provider_qualified_catalog_model_id(model_id)
        )
        if invalid_spec_ids:
            raise ExtensionContributionError(f"model_specs must use exact provider-qualified ids: {invalid_spec_ids}")
        invalid_specs = sorted(model_id for model_id, spec in specs.items() if not isinstance(spec, ModelSpec))
        if invalid_specs:
            raise ExtensionContributionError(f"model_specs values must be ModelSpec instances: {invalid_specs}")
        invalid_spec_providers = sorted(
            model_id
            for model_id, spec in specs.items()
            if spec.provider != ("google" if model_id.startswith("gemini/") else model_id.partition("/")[0])
        )
        if invalid_spec_providers:
            raise ExtensionContributionError(
                f"model_specs provider must own the model route prefix: {invalid_spec_providers}"
            )
        validate_model_specs(specs, source=f"Extension platform model policy {policy_id!r}")

        pricing_without_owned_specs = sorted(set(pricing_sources) - set(specs))
        if pricing_without_owned_specs:
            raise ExtensionContributionError(
                f"production_model_pricing ids must be owned by the same policy: {pricing_without_owned_specs}"
            )
        invalid_pricing_sources = sorted(
            model_id
            for model_id, source in pricing_sources.items()
            if not isinstance(source, ExtensionModelPricingSource)
        )
        if invalid_pricing_sources:
            raise ExtensionContributionError(
                "production_model_pricing values must be ExtensionModelPricingSource instances: "
                f"{invalid_pricing_sources}"
            )
        try:
            pricing_provenance = {
                model_id: build_extension_model_pricing_provenance(
                    policy_id=policy_id,
                    model_id=model_id,
                    spec=specs[model_id],
                    source=source,
                )
                for model_id, source in pricing_sources.items()
            }
        except ExtensionModelPricingContributionError as exc:
            raise ExtensionContributionError(str(exc)) from exc

        invalid_replacements = sorted(
            repr(source_id)
            for source_id, target_id in replacements.items()
            if not is_provider_qualified_catalog_model_id(source_id)
            or not is_provider_qualified_catalog_model_id(target_id)
        )
        if invalid_replacements:
            raise ExtensionContributionError(
                f"platform_model_replacements must map exact provider-qualified ids: {invalid_replacements}"
            )
        self_replacements = sorted(source_id for source_id, target_id in replacements.items() if source_id == target_id)
        if self_replacements:
            raise ExtensionContributionError(
                f"platform_model_replacements cannot replace an id with itself: {self_replacements}"
            )

        with self._lock:
            existing = self._platform_model_policies.get(policy_id)
            contribution = ExtensionPlatformModelPolicyContribution(
                policy_id=policy_id,
                model_specs=MappingProxyType(specs),
                platform_model_replacements=MappingProxyType(replacements),
                production_model_pricing=MappingProxyType(pricing_provenance),
            )
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension platform model policy {policy_id!r} is already registered")

            existing_specs = {
                model_id for registered in self._platform_model_policies.values() for model_id in registered.model_specs
            }
            core_model_ids = set(get_supported_model_ids()) - existing_specs
            duplicate_core_specs = sorted(set(specs) & core_model_ids)
            if duplicate_core_specs:
                raise ExtensionContributionError(
                    f"extension model specs duplicate existing code-owned model ids: {duplicate_core_specs}"
                )
            self._platform_model_policies[policy_id] = contribution

    def validate_platform_model_policies(self) -> None:
        """Validate cross-extension model ownership against the completed union."""
        from framework.llm.model_registry import get_code_model_spec, get_model_category, get_supported_model_ids

        with self._lock:
            policies = tuple(
                self._platform_model_policies[policy_id] for policy_id in sorted(self._platform_model_policies)
            )

            spec_owners: dict[str, list[str]] = {}
            replacement_owners: dict[str, list[str]] = {}
            replacements: dict[str, str] = {}
            for policy in policies:
                for model_id in policy.model_specs:
                    spec_owners.setdefault(model_id, []).append(policy.policy_id)
                for source_id, target_id in policy.platform_model_replacements.items():
                    replacement_owners.setdefault(source_id, []).append(policy.policy_id)
                    replacements[source_id] = target_id

            duplicate_specs = {model_id: owners for model_id, owners in spec_owners.items() if len(owners) > 1}
            if duplicate_specs:
                raise ExtensionContributionError(
                    f"extension model specs already have an owner in the completed union: {duplicate_specs}"
                )
            duplicate_sources = {
                source_id: owners for source_id, owners in replacement_owners.items() if len(owners) > 1
            }
            if duplicate_sources:
                raise ExtensionContributionError(
                    f"platform model replacement sources already have an owner: {duplicate_sources}"
                )

            available_ids = set(get_supported_model_ids())
            unknown_sources = sorted(set(replacements) - available_ids)
            unknown_targets = sorted(set(replacements.values()) - available_ids)
            if unknown_sources or unknown_targets:
                raise ExtensionContributionError(
                    "platform model replacements reference unknown model ids in the completed union: "
                    f"unknown_sources={unknown_sources}, unknown_targets={unknown_targets}"
                )
            invalid_targets = sorted(
                target_id
                for target_id in set(replacements.values())
                if get_model_category(target_id) != "chat" or not get_code_model_spec(target_id).supports_tools
            )
            if invalid_targets:
                raise ExtensionContributionError(
                    f"platform model replacement targets must be tool-capable chat models: {invalid_targets}"
                )

    def register_agent_tool_defaults(self, agent_name: str, tool_names: Iterable[str]) -> None:
        if not isinstance(agent_name, str) or not agent_name or agent_name != agent_name.strip():
            raise ExtensionContributionError("agent_name must be a non-empty exact AgentFlow agent name")
        additions = frozenset(tool_names)
        if not additions:
            raise ExtensionContributionError("tool_names must not be empty")
        invalid_names = sorted(
            repr(name) for name in additions if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name)
        )
        if invalid_names:
            raise ExtensionContributionError(
                f"tool_names must contain lowercase snake_case tool names: {invalid_names}"
            )
        with self._lock:
            self._agent_tool_defaults[agent_name] = self._agent_tool_defaults.get(agent_name, frozenset()) | additions

    def register_agent_relationship_defaults(
        self,
        parent_agent_name: str,
        child_agent_names: Iterable[str],
        *,
        excluded_child_agent_names: Iterable[str] = (),
    ) -> None:
        if (
            not isinstance(parent_agent_name, str)
            or not parent_agent_name
            or parent_agent_name != parent_agent_name.strip()
        ):
            raise ExtensionContributionError("parent_agent_name must be a non-empty exact AgentFlow agent name")
        selections: list[frozenset[str]] = []
        for field_name, values in (
            ("child_agent_names", child_agent_names),
            ("excluded_child_agent_names", excluded_child_agent_names),
        ):
            if isinstance(values, str):
                raise ExtensionContributionError(f"{field_name} must be an iterable of exact AgentFlow agent names")
            names = tuple(values)
            invalid_names = sorted(
                repr(name) for name in names if not isinstance(name, str) or not name or name != name.strip()
            )
            if invalid_names:
                raise ExtensionContributionError(
                    f"{field_name} must contain non-empty exact AgentFlow agent names: {invalid_names}"
                )
            selections.append(frozenset(names))
        children, exclusions = selections
        if not children and not exclusions:
            raise ExtensionContributionError("child_agent_names and excluded_child_agent_names must not both be empty")
        if parent_agent_name in children or parent_agent_name in exclusions:
            raise ExtensionContributionError("an agent relationship cannot make an agent its own child")
        with self._lock:
            if children:
                self._agent_relationship_defaults[parent_agent_name] = (
                    self._agent_relationship_defaults.get(parent_agent_name, frozenset()) | children
                )
            if exclusions:
                self._agent_relationship_exclusions[parent_agent_name] = (
                    self._agent_relationship_exclusions.get(parent_agent_name, frozenset()) | exclusions
                )

    def register_api_router(
        self,
        router_id: str,
        router: APIRouter,
        *,
        mount: ExtensionApiRouterMount,
    ) -> None:
        if not isinstance(router_id, str) or not _ROUTER_ID_RE.fullmatch(router_id):
            raise ExtensionContributionError("router_id must be a lowercase identifier using dots or dashes")
        if not isinstance(router, APIRouter):
            raise ExtensionContributionError("router must be a fastapi.APIRouter")
        if not isinstance(mount, ExtensionApiRouterMount):
            raise ExtensionContributionError("mount must be ExtensionApiRouterMount.API_V1 or FIXED_PATH")
        contribution = ExtensionApiRouterContribution(router_id=router_id, router=router, mount=mount)
        with self._lock:
            existing = self._api_routers.get(router_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension API router {router_id!r} is already registered")
            self._api_routers[router_id] = contribution

    def register_new_agent_tool_recommendations(self, tool_names: Iterable[str]) -> None:
        additions = tuple(tool_names)
        if not additions:
            raise ExtensionContributionError("tool_names must not be empty")
        invalid_names = sorted(
            repr(name) for name in additions if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name)
        )
        if invalid_names:
            raise ExtensionContributionError(
                f"tool_names must contain lowercase snake_case tool names: {invalid_names}"
            )
        if len(set(additions)) != len(additions):
            raise ExtensionContributionError("tool_names must not contain duplicates")
        with self._lock:
            for tool_name in additions:
                if tool_name not in self._new_agent_tool_recommendations:
                    self._new_agent_tool_recommendations.append(tool_name)

    def register_new_agent_skill_defaults(self, skill_names: Iterable[str]) -> None:
        additions = tuple(skill_names)
        if not additions:
            raise ExtensionContributionError("skill_names must not be empty")
        invalid_names = sorted(
            repr(name) for name in additions if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name)
        )
        if invalid_names:
            raise ExtensionContributionError(f"skill_names must contain kebab-case skill names: {invalid_names}")
        if len(set(additions)) != len(additions):
            raise ExtensionContributionError("skill_names must not contain duplicates")
        with self._lock:
            for skill_name in additions:
                if skill_name not in self._new_agent_skill_defaults:
                    self._new_agent_skill_defaults.append(skill_name)

    def register_agent_artifact_defaults(self, agent_name: str, artifact_names: Iterable[str]) -> None:
        if not isinstance(agent_name, str) or not agent_name or agent_name != agent_name.strip():
            raise ExtensionContributionError("agent_name must be a non-empty exact AgentFlow agent name")
        values = tuple(artifact_names)
        if not values:
            raise ExtensionContributionError("artifact_names must not be empty")
        if len(values) != len(set(values)):
            raise ExtensionContributionError("artifact_names must not contain duplicates")
        invalid_names = sorted(
            repr(name) for name in values if not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name)
        )
        if invalid_names:
            raise ExtensionContributionError(
                f"artifact_names must contain lowercase snake_case artifact names: {invalid_names}"
            )
        with self._lock:
            additions = frozenset(values)
            self._agent_artifact_defaults[agent_name] = (
                self._agent_artifact_defaults.get(agent_name, frozenset()) | additions
            )

    def register_streaming_tags(
        self,
        owner_id: str,
        *,
        buffered_tags: Iterable[str] = (),
        unbuffered_tags: Iterable[str] = (),
    ) -> None:
        """Declare extension-owned UI tags and their stream handling mode."""
        if not isinstance(owner_id, str) or not _HOOK_ID_RE.fullmatch(owner_id):
            raise ExtensionContributionError("owner_id must be a lowercase identifier using dots or dashes")

        buffered = tuple(buffered_tags)
        unbuffered = tuple(unbuffered_tags)
        for field_name, values in (("buffered_tags", buffered), ("unbuffered_tags", unbuffered)):
            if len(values) != len(set(values)):
                raise ExtensionContributionError(f"{field_name} must not contain duplicates")
            invalid_names = sorted(
                repr(name) for name in values if not isinstance(name, str) or not _STREAMING_TAG_RE.fullmatch(name)
            )
            if invalid_names:
                raise ExtensionContributionError(
                    f"{field_name} must contain lowercase snake_case tag names: {invalid_names}"
                )
        overlap = sorted(set(buffered) & set(unbuffered))
        if overlap:
            raise ExtensionContributionError(f"streaming tags cannot be both buffered and unbuffered: {overlap}")
        if not buffered and not unbuffered:
            raise ExtensionContributionError("at least one streaming tag must be declared")

        contribution = ExtensionStreamingTagsContribution(
            owner_id=owner_id,
            buffered_tags=frozenset(buffered),
            unbuffered_tags=frozenset(unbuffered),
        )
        with self._lock:
            existing = self._streaming_tags.get(owner_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension streaming tags {owner_id!r} are already registered")
            claimed_tags = {
                tag
                for registered in self._streaming_tags.values()
                for tag in registered.buffered_tags | registered.unbuffered_tags
            }
            duplicate_tags = sorted(claimed_tags & (set(buffered) | set(unbuffered)))
            if duplicate_tags:
                raise ExtensionContributionError(f"streaming tags already have an owner: {duplicate_tags}")
            self._streaming_tags[owner_id] = contribution

    def register_readiness_check(self, check_id: str, check: ExtensionReadinessCheck) -> None:
        if not isinstance(check_id, str) or not _CHECK_ID_RE.fullmatch(check_id):
            raise ExtensionContributionError("check_id must be a lowercase identifier using dots or dashes")
        if not callable(check):
            raise ExtensionContributionError("readiness check must be callable")
        with self._lock:
            existing = self._readiness_checks.get(check_id)
            if existing is check:
                return
            if existing is not None:
                raise ExtensionContributionError(f"readiness check {check_id!r} is already registered")
            self._readiness_checks[check_id] = check

    def register_client_override(self, client_name: str, singleton: BaseClientSingleton) -> None:
        if not isinstance(client_name, str) or not _CLIENT_NAME_RE.fullmatch(client_name):
            raise ExtensionContributionError("client_name must be a lowercase identifier")
        if not isinstance(singleton, BaseClientSingleton):
            raise ExtensionContributionError("singleton must be a BaseClientSingleton")
        with self._lock:
            existing = self._client_overrides.get(client_name)
            if existing is singleton:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension client {client_name!r} is already registered")
            self._client_overrides[client_name] = singleton

    def register_scheduled_job(
        self,
        job_type: str,
        *,
        schedule: str,
        timezone: str,
        handler: ExtensionScheduledJobHandler,
    ) -> None:
        if not isinstance(job_type, str) or not _JOB_TYPE_RE.fullmatch(job_type):
            raise ExtensionContributionError("job_type must be a lowercase snake_case identifier")
        if (
            not isinstance(schedule, str)
            or not schedule
            or schedule != " ".join(schedule.split())
            or len(schedule.split(" ")) != 5
            or not croniter.is_valid(schedule)
        ):
            raise ExtensionContributionError("schedule must be an exact valid 5-field cron expression")
        if not isinstance(timezone, str) or not timezone or timezone != timezone.strip():
            raise ExtensionContributionError("timezone must be an exact non-empty IANA timezone name")
        try:
            resolved_timezone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ExtensionContributionError(f"timezone is not a valid IANA timezone name: {timezone!r}") from exc
        try:
            croniter(schedule, datetime.now(resolved_timezone)).get_next(datetime)
        except CroniterBadDateError as exc:
            raise ExtensionContributionError("schedule must have a future occurrence in the declared timezone") from exc
        if not callable(handler) or not inspect.iscoroutinefunction(handler):
            raise ExtensionContributionError("scheduled job handler must be an async callable")

        contribution = ExtensionScheduledJobContribution(
            job_type=job_type,
            schedule=schedule,
            timezone=timezone,
            handler=handler,
        )
        with self._lock:
            existing = self._scheduled_jobs.get(job_type)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension scheduled job {job_type!r} is already registered")
            self._scheduled_jobs[job_type] = contribution

    def register_shutdown_hook(self, hook_id: str, hook: ExtensionShutdownHook) -> None:
        if not isinstance(hook_id, str) or not _HOOK_ID_RE.fullmatch(hook_id):
            raise ExtensionContributionError("hook_id must be a lowercase identifier using dots or dashes")
        if not callable(hook) or not inspect.iscoroutinefunction(hook):
            raise ExtensionContributionError("shutdown hook must be an async callable")
        with self._lock:
            existing = self._shutdown_hooks.get(hook_id)
            if existing is hook:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension shutdown hook {hook_id!r} is already registered")
            self._shutdown_hooks[hook_id] = hook

    def apply_client_overrides(self) -> None:
        """Install extension clients after built-in import-time discovery completes."""
        with self._lock:
            overrides = tuple(sorted(self._client_overrides.items()))
        for client_name, singleton in overrides:
            register_client(client_name, singleton, replace=True)

    def client_overrides(self) -> Mapping[str, BaseClientSingleton]:
        with self._lock:
            return dict(self._client_overrides)

    def scheduled_jobs(self) -> tuple[ExtensionScheduledJobContribution, ...]:
        with self._lock:
            return tuple(self._scheduled_jobs[job_type] for job_type in sorted(self._scheduled_jobs))

    def shutdown_hooks(self) -> tuple[tuple[str, ExtensionShutdownHook], ...]:
        with self._lock:
            return tuple(sorted(self._shutdown_hooks.items()))

    def platform_model_specs(self) -> dict[str, ModelSpec]:
        with self._lock:
            return {
                model_id: spec
                for policy_id in sorted(self._platform_model_policies)
                for model_id, spec in self._platform_model_policies[policy_id].model_specs.items()
            }

    def platform_model_spec(self, model_id: str) -> ModelSpec | None:
        """Return one exact contributed model spec without rebuilding the full map."""
        with self._lock:
            for policy_id in sorted(self._platform_model_policies):
                spec = self._platform_model_policies[policy_id].model_specs.get(model_id)
                if spec is not None:
                    return spec
        return None

    def production_model_pricing_for_model(self, model_id: str) -> ExtensionModelPricingProvenance | None:
        """Return pricing provenance for one exact model without rebuilding the full map."""
        with self._lock:
            for policy_id in sorted(self._platform_model_policies):
                provenance = self._platform_model_policies[policy_id].production_model_pricing.get(model_id)
                if provenance is not None:
                    return provenance
        return None

    def platform_model_replacements(self) -> dict[str, str]:
        with self._lock:
            return {
                source_id: target_id
                for policy_id in sorted(self._platform_model_policies)
                for source_id, target_id in self._platform_model_policies[policy_id].platform_model_replacements.items()
            }

    def agent_tool_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_tool_defaults)

    def agent_relationship_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_relationship_defaults)

    def agent_relationship_exclusions(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_relationship_exclusions)

    def api_routers(self) -> tuple[ExtensionApiRouterContribution, ...]:
        with self._lock:
            return tuple(self._api_routers[router_id] for router_id in sorted(self._api_routers))

    def new_agent_tool_recommendations(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._new_agent_tool_recommendations)

    def new_agent_skill_defaults(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._new_agent_skill_defaults)

    def agent_artifact_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_artifact_defaults)

    def streaming_tags(self) -> tuple[ExtensionStreamingTagsContribution, ...]:
        with self._lock:
            return tuple(self._streaming_tags[owner_id] for owner_id in sorted(self._streaming_tags))

    def catalog_exposure_policies(self) -> tuple[CatalogExposurePolicyContribution, ...]:
        with self._lock:
            return tuple(
                self._catalog_exposure_policies[policy_id] for policy_id in sorted(self._catalog_exposure_policies)
            )

    def hidden_catalog_tool_names(self) -> frozenset[str]:
        with self._lock:
            return frozenset(
                tool_name for policy in self._catalog_exposure_policies.values() for tool_name in policy.hidden_tools
            )

    def hidden_catalog_artifact_names(self) -> frozenset[str]:
        with self._lock:
            return frozenset(
                artifact_name
                for policy in self._catalog_exposure_policies.values()
                for artifact_name in policy.hidden_artifacts
            )

    def validate_streaming_tags(self, *, reserved_tags: Collection[str]) -> None:
        """Reject extension tags claimed by core or registered artifacts."""
        reserved = set(reserved_tags)
        with self._lock:
            claimed = {
                tag
                for contribution in self._streaming_tags.values()
                for tag in contribution.buffered_tags | contribution.unbuffered_tags
            }
        collisions = sorted(reserved & claimed)
        if collisions:
            raise ExtensionContributionError(f"Extension streaming tags collide with reserved tags: {collisions}")

    def validate_agent_tool_defaults(
        self,
        *,
        registered_agent_names: Collection[str],
        registered_tool_names: Collection[str],
    ) -> None:
        agents = frozenset(registered_agent_names)
        tools = frozenset(registered_tool_names)
        with self._lock:
            defaults = dict(self._agent_tool_defaults)

        unknown_agents = sorted(set(defaults) - agents)
        unknown_tools_by_agent = {
            agent_name: sorted(tool_names - tools) for agent_name, tool_names in defaults.items() if tool_names - tools
        }
        if unknown_agents or unknown_tools_by_agent:
            raise ExtensionContributionError(
                "Extension tool defaults reference unregistered resources: "
                f"unknown_agents={unknown_agents}, unknown_tools_by_agent={unknown_tools_by_agent}"
            )

    def validate_agent_relationship_defaults(self, *, registered_agent_names: Collection[str]) -> None:
        registered = frozenset(registered_agent_names)
        with self._lock:
            defaults = dict(self._agent_relationship_defaults)
            exclusions = dict(self._agent_relationship_exclusions)
        parents = set(defaults) | set(exclusions)
        unknown_parents = sorted(parents - registered)
        unknown_children_by_parent = {
            parent_name: sorted(
                (defaults.get(parent_name, frozenset()) | exclusions.get(parent_name, frozenset())) - registered
            )
            for parent_name in sorted(parents)
            if (defaults.get(parent_name, frozenset()) | exclusions.get(parent_name, frozenset())) - registered
        }
        if unknown_parents or unknown_children_by_parent:
            raise ExtensionContributionError(
                "Extension agent relationship defaults reference unregistered agents: "
                f"unknown_parents={unknown_parents}, unknown_children_by_parent={unknown_children_by_parent}"
            )
        conflicts = {
            parent_name: sorted(defaults[parent_name] & exclusions[parent_name])
            for parent_name in sorted(set(defaults) & set(exclusions))
            if defaults[parent_name] & exclusions[parent_name]
        }
        if conflicts:
            raise ExtensionContributionError(
                f"Extension agent relationship additions contradict exclusions: {conflicts}"
            )

    def validate_new_agent_tool_recommendations(self, *, registered_tool_names: Collection[str]) -> None:
        registered = frozenset(registered_tool_names)
        with self._lock:
            recommendations = tuple(self._new_agent_tool_recommendations)
        unknown_tools = sorted(set(recommendations) - registered)
        if unknown_tools:
            raise ExtensionContributionError(
                f"Extension new-agent tool recommendations reference unregistered tools: {unknown_tools}"
            )

    def validate_agent_artifact_defaults(
        self,
        *,
        registered_agent_names: Collection[str],
        registered_artifact_names: Collection[str],
    ) -> None:
        agents = frozenset(registered_agent_names)
        artifacts = frozenset(registered_artifact_names)
        with self._lock:
            defaults = dict(self._agent_artifact_defaults)

        unknown_agents = sorted(set(defaults) - agents)
        unknown_artifacts_by_agent = {
            agent_name: sorted(artifact_names - artifacts)
            for agent_name, artifact_names in defaults.items()
            if artifact_names - artifacts
        }
        if unknown_agents or unknown_artifacts_by_agent:
            raise ExtensionContributionError(
                "Extension artifact defaults reference unregistered resources: "
                f"unknown_agents={unknown_agents}, unknown_artifacts_by_agent={unknown_artifacts_by_agent}"
            )

    def validate_readiness(self) -> None:
        with self._lock:
            checks = tuple(sorted(self._readiness_checks.items()))
        for check_id, check in checks:
            try:
                result = check()
                if result is not None:
                    raise TypeError("readiness checks must return None")
            except Exception as exc:  # noqa: BLE001 - customer checks can raise arbitrary configuration errors
                safe_error = redact_text(str(exc))
                raise ExtensionReadinessError(f"Extension readiness check {check_id!r} failed: {safe_error}") from exc

    def snapshot(self) -> ExtensionContributionSnapshot:
        with self._lock:
            return ExtensionContributionSnapshot(
                resource_policies=dict(self._resource_policies),
                agent_tool_defaults=dict(self._agent_tool_defaults),
                agent_artifact_defaults=dict(self._agent_artifact_defaults),
                agent_relationship_defaults=dict(self._agent_relationship_defaults),
                agent_relationship_exclusions=dict(self._agent_relationship_exclusions),
                api_routers=dict(self._api_routers),
                new_agent_tool_recommendations=tuple(self._new_agent_tool_recommendations),
                new_agent_skill_defaults=tuple(self._new_agent_skill_defaults),
                readiness_checks=dict(self._readiness_checks),
                client_overrides=dict(self._client_overrides),
                scheduled_jobs=dict(self._scheduled_jobs),
                shutdown_hooks=dict(self._shutdown_hooks),
                platform_model_policies=dict(self._platform_model_policies),
                streaming_tags=dict(self._streaming_tags),
                catalog_exposure_policies=dict(self._catalog_exposure_policies),
                tool_runtime_policies=dict(self._tool_runtime_policies),
            )

    def restore(self, snapshot: ExtensionContributionSnapshot) -> None:
        with self._lock:
            self._resource_policies = dict(snapshot.resource_policies)
            self._agent_tool_defaults.clear()
            self._agent_tool_defaults.update(snapshot.agent_tool_defaults)
            self._agent_artifact_defaults.clear()
            self._agent_artifact_defaults.update(snapshot.agent_artifact_defaults)
            self._agent_relationship_defaults.clear()
            self._agent_relationship_defaults.update(snapshot.agent_relationship_defaults)
            self._agent_relationship_exclusions.clear()
            self._agent_relationship_exclusions.update(snapshot.agent_relationship_exclusions)
            self._api_routers.clear()
            self._api_routers.update(snapshot.api_routers)
            self._new_agent_tool_recommendations.clear()
            self._new_agent_tool_recommendations.extend(snapshot.new_agent_tool_recommendations)
            self._new_agent_skill_defaults.clear()
            self._new_agent_skill_defaults.extend(snapshot.new_agent_skill_defaults)
            self._readiness_checks.clear()
            self._readiness_checks.update(snapshot.readiness_checks)
            self._client_overrides.clear()
            self._client_overrides.update(snapshot.client_overrides)
            self._scheduled_jobs.clear()
            self._scheduled_jobs.update(snapshot.scheduled_jobs)
            self._shutdown_hooks.clear()
            self._shutdown_hooks.update(snapshot.shutdown_hooks)
            self._platform_model_policies.clear()
            self._platform_model_policies.update(snapshot.platform_model_policies)
            self._streaming_tags.clear()
            self._streaming_tags.update(snapshot.streaming_tags)
            self._catalog_exposure_policies.clear()
            self._catalog_exposure_policies.update(snapshot.catalog_exposure_policies)
            self._tool_runtime_policies = dict(snapshot.tool_runtime_policies)
            self._disabled_runtime_tools = frozenset(
                name for policy in self._tool_runtime_policies.values() for name in policy.disabled_tools
            )


extension_contribution_registry = ExtensionContributionRegistry()


def register_resource_policy(
    resource_type: Literal["skill", "artifact_type"],
    resource_name: str,
    *,
    default_agents: Iterable[str],
    excluded_agents: Iterable[str] = (),
    admin_only: bool = False,
) -> None:
    """Replace resource defaults and optionally restrict access for an installation.

    Exclusions deactivate existing system-agent assignments during convergence;
    they never delete resource definitions or change user-created agents.
    """
    extension_contribution_registry.register_resource_policy(
        resource_type,
        resource_name,
        default_agents=default_agents,
        excluded_agents=excluded_agents,
        admin_only=admin_only,
    )


def register_agent_tool_defaults(agent_name: str, tool_names: Iterable[str]) -> None:
    """Add default tool assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_tool_defaults(agent_name, tool_names)


def register_tool_runtime_policy(policy_id: str, *, disabled_tools: Iterable[str]) -> None:
    """Disable exact tool names throughout this installation, including existing assignments."""
    extension_contribution_registry.register_tool_runtime_policy(policy_id, disabled_tools=disabled_tools)


def register_catalog_exposure_policy(
    policy_id: str,
    *,
    hidden_tools: Iterable[str] = (),
    hidden_artifacts: Iterable[str] = (),
) -> None:
    """Hide named resources from client configuration catalogs without disabling runtime use."""
    extension_contribution_registry.register_catalog_exposure_policy(
        policy_id,
        hidden_tools=hidden_tools,
        hidden_artifacts=hidden_artifacts,
    )


def register_agent_relationship_defaults(
    parent_agent_name: str,
    child_agent_names: Iterable[str],
    *,
    excluded_child_agent_names: Iterable[str] = (),
) -> None:
    """Contribute installation-owned additions and exclusions to the system-agent graph."""
    extension_contribution_registry.register_agent_relationship_defaults(
        parent_agent_name, child_agent_names, excluded_child_agent_names=excluded_child_agent_names
    )


def register_extension_api_router(
    router_id: str,
    router: APIRouter,
    *,
    mount: ExtensionApiRouterMount,
) -> None:
    """Register an extension router under the explicit API v1 or fixed-path namespace."""
    extension_contribution_registry.register_api_router(router_id, router, mount=mount)


def register_new_agent_tool_recommendations(tool_names: Iterable[str]) -> None:
    """Recommend extension tools in new-agent creation UIs without assigning them."""
    extension_contribution_registry.register_new_agent_tool_recommendations(tool_names)


def register_new_agent_skill_defaults(skill_names: Iterable[str]) -> None:
    """Add extension skills to the ordered default selection for new agents."""
    extension_contribution_registry.register_new_agent_skill_defaults(skill_names)


def register_agent_artifact_defaults(agent_name: str, artifact_names: Iterable[str]) -> None:
    """Add default artifact assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_artifact_defaults(agent_name, artifact_names)


def register_extension_streaming_tags(
    owner_id: str,
    *,
    buffered_tags: Iterable[str] = (),
    unbuffered_tags: Iterable[str] = (),
) -> None:
    """Declare extension-owned UI tags and whether their bodies are buffered."""
    extension_contribution_registry.register_streaming_tags(
        owner_id,
        buffered_tags=buffered_tags,
        unbuffered_tags=unbuffered_tags,
    )


def register_extension_readiness_check(check_id: str, check: ExtensionReadinessCheck) -> None:
    """Register a synchronous, side-effect-free configuration check."""
    extension_contribution_registry.register_readiness_check(check_id, check)


def register_extension_client(client_name: str, singleton: BaseClientSingleton) -> None:
    """Contribute a client that takes ownership after built-in discovery."""
    extension_contribution_registry.register_client_override(client_name, singleton)


def register_extension_scheduled_job(
    job_type: str,
    *,
    schedule: str,
    timezone: str,
    handler: ExtensionScheduledJobHandler,
) -> None:
    """Register one extension-owned scheduled job definition and handler."""
    extension_contribution_registry.register_scheduled_job(
        job_type,
        schedule=schedule,
        timezone=timezone,
        handler=handler,
    )


def register_extension_shutdown_hook(hook_id: str, hook: ExtensionShutdownHook) -> None:
    """Register one bounded async cleanup callback owned by an extension."""
    extension_contribution_registry.register_shutdown_hook(hook_id, hook)


def register_extension_platform_model_policy(
    policy_id: str,
    *,
    model_specs: Mapping[str, ModelSpec],
    platform_model_replacements: Mapping[str, str],
    production_model_pricing: Mapping[str, ExtensionModelPricingSource] | None = None,
) -> None:
    """Contribute specs, replacements, and explicit production pricing authorization."""
    extension_contribution_registry.register_platform_model_policy(
        policy_id,
        model_specs=model_specs,
        platform_model_replacements=platform_model_replacements,
        production_model_pricing=production_model_pricing,
    )


__all__ = [
    "register_resource_policy",
    "CatalogExposurePolicyContribution",
    "ToolRuntimePolicyContribution",
    "ExtensionApiRouterContribution",
    "ExtensionApiRouterMount",
    "ExtensionContributionError",
    "ExtensionReadinessCheck",
    "ExtensionReadinessError",
    "ExtensionScheduledJobContribution",
    "ExtensionScheduledJobHandler",
    "ExtensionShutdownHook",
    "ExtensionPlatformModelPolicyContribution",
    "ExtensionModelPricingProvenance",
    "ExtensionModelPricingSource",
    "build_extension_model_pricing_provenance",
    "ExtensionStreamingTagsContribution",
    "extension_contribution_registry",
    "register_agent_artifact_defaults",
    "register_agent_relationship_defaults",
    "register_agent_tool_defaults",
    "register_catalog_exposure_policy",
    "register_tool_runtime_policy",
    "register_extension_api_router",
    "register_extension_client",
    "register_extension_readiness_check",
    "register_extension_platform_model_policy",
    "register_extension_scheduled_job",
    "register_extension_shutdown_hook",
    "register_extension_streaming_tags",
    "register_new_agent_skill_defaults",
    "register_new_agent_tool_recommendations",
]
