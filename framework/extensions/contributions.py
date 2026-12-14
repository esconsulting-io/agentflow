"""Registries for extension contributions without an existing decorator seam."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
import copy
from dataclasses import dataclass, field, fields
from datetime import datetime
from enum import StrEnum
import inspect
import re
import threading
from types import MappingProxyType
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter
from fastapi import APIRouter

from framework import base_client
from framework.base_client import BaseClientSingleton
from framework.extensions.contracts import _KEBAB_OR_SNAKE_NAME_RE, ExtensionContributionError
from framework.extensions.scoped_config import builtin_scoped_config_sections
from framework.llm.model_pricing import (
    ExtensionModelPricingProvenance,
    ExtensionModelPricingSource,
    build_extension_model_pricing_provenance,
)
from framework.llm.model_registry import (
    PROVIDER_ALIASES,
    ModelSpec,
    get_code_model_spec,
    get_model_category,
    get_supported_model_ids,
    is_provider_qualified_catalog_model_id,
    validate_model_specs,
)
from framework.plugins.scoped_config import ScopedConfigSectionHandler
from framework.security.redaction import redact_text
from framework.tools.catalog import EXCLUDABLE_BASELINE_TOOL_NAMES, baseline_tool_exclusions_view
from framework.utils.validation import is_exact_str

ExtensionReadinessCheck = Callable[[], None]
ExtensionScheduledJobHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]
ExtensionShutdownHook = Callable[[], Awaitable[None]]

_DOTTED_ID_RE = re.compile(r"[a-z][a-z0-9_.-]*")
_SNAKE_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_ARTIFACT_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*")

_AGENT_NAMES = "non-empty exact AgentFlow agent names"
_TOOL_NAMES = "lowercase snake_case tool names"
_ARTIFACT_NAMES = "lowercase snake_case artifact names"
_TAG_NAMES = "lowercase snake_case tag names"


def _exact_names(
    field_name: str, values: Iterable[str], is_valid: Callable[[str], object], expected: str
) -> tuple[str, ...]:
    """Return contributed names after rejecting a bare string, invalid names, and duplicates."""
    if isinstance(values, str):
        raise ExtensionContributionError(f"{field_name} must be an iterable of {expected}, not a string")
    names = tuple(values)
    invalid_names = sorted(repr(name) for name in names if not isinstance(name, str) or not is_valid(name))
    if invalid_names:
        raise ExtensionContributionError(f"{field_name} must contain {expected}: {invalid_names}")
    if len(names) != len(set(names)):
        raise ExtensionContributionError(f"{field_name} must not contain duplicates")
    return names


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
    # Routes deliberately served without an AgentFlow principal: ((METHOD, router path), reason). The mounter
    # rejects every other route that does not depend on the host's principal check (rulebook SEC-2).
    public_routes: tuple[tuple[tuple[str, str], str], ...] = ()

    def public_route_reasons(self) -> dict[tuple[str, str], str]:
        return dict(self.public_routes)


_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _public_route_entries(
    router_id: str, public_routes: Mapping[tuple[str, str], str] | None
) -> tuple[tuple[tuple[str, str], str], ...]:
    if public_routes is None:
        return ()
    if not isinstance(public_routes, Mapping):
        raise ExtensionContributionError(f"extension API router {router_id!r} public_routes must be a mapping")
    entries = []
    for key, reason in public_routes.items():
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or key[0] not in _HTTP_METHODS
            or not isinstance(key[1], str)
            or not key[1].startswith("/")
        ):
            raise ExtensionContributionError(
                f"extension API router {router_id!r} public route {key!r} must be (UPPERCASE_METHOD, '/router/path')"
            )
        if not is_exact_str(reason):
            raise ExtensionContributionError(
                f"extension API router {router_id!r} public route {key[0]} {key[1]} needs a reason"
            )
        entries.append((key, reason))
    return tuple(sorted(entries))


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
    default_for_new_agent: bool = False


@dataclass(slots=True)
class ExtensionContributionState:
    """Every contribution map the registry holds."""

    resource_policies: dict[tuple[str, str], ResourcePolicyContribution] = field(default_factory=dict)
    agent_tool_defaults: dict[str, frozenset[str]] = field(default_factory=dict)
    agent_baseline_tool_exclusions: dict[str, frozenset[str]] = field(default_factory=dict)
    agent_artifact_defaults: dict[str, frozenset[str]] = field(default_factory=dict)
    agent_relationship_defaults: dict[str, frozenset[str]] = field(default_factory=dict)
    agent_relationship_exclusions: dict[str, frozenset[str]] = field(default_factory=dict)
    api_routers: dict[str, ExtensionApiRouterContribution] = field(default_factory=dict)
    readiness_checks: dict[str, ExtensionReadinessCheck] = field(default_factory=dict)
    client_overrides: dict[str, BaseClientSingleton] = field(default_factory=dict)
    scheduled_jobs: dict[str, ExtensionScheduledJobContribution] = field(default_factory=dict)
    shutdown_hooks: dict[str, ExtensionShutdownHook] = field(default_factory=dict)
    platform_model_policies: dict[str, ExtensionPlatformModelPolicyContribution] = field(default_factory=dict)
    streaming_tags: dict[str, ExtensionStreamingTagsContribution] = field(default_factory=dict)
    catalog_exposure_policies: dict[str, CatalogExposurePolicyContribution] = field(default_factory=dict)
    tool_runtime_policies: dict[str, ToolRuntimePolicyContribution] = field(default_factory=dict)
    scoped_config_sections: dict[str, ScopedConfigSectionHandler] = field(default_factory=dict)

    def copy(self) -> ExtensionContributionState:
        return ExtensionContributionState(**{item.name: dict(getattr(self, item.name)) for item in fields(self)})


class ExtensionContributionRegistry:
    """Process-wide contributions from explicitly configured extensions."""

    def __init__(self) -> None:
        self._state = ExtensionContributionState()
        self._lock = threading.RLock()
        self._refresh_read_views()

    def register_scoped_config_section(self, handler: ScopedConfigSectionHandler) -> None:
        if not isinstance(handler, ScopedConfigSectionHandler) or not _SNAKE_NAME_RE.fullmatch(handler.section):
            raise ExtensionContributionError(
                "scoped configuration sections require a typed handler and exact section name"
            )
        with self._lock:
            existing = self.scoped_config_sections().get(handler.section)
            if existing is handler:
                return
            if existing is not None:
                raise ExtensionContributionError(
                    f"scoped configuration section {handler.section!r} already has an owner"
                )
            self._state.scoped_config_sections[handler.section] = handler

    def scoped_config_sections(self) -> Mapping[str, ScopedConfigSectionHandler]:
        with self._lock:
            return {**builtin_scoped_config_sections(), **self._state.scoped_config_sections}

    def _refresh_read_views(self) -> None:
        """Rebuild the immutable views that request-path reads use without the lock; callers hold the lock."""
        model_policies = [
            self._state.platform_model_policies[policy_id] for policy_id in sorted(self._state.platform_model_policies)
        ]
        self._model_specs = MappingProxyType(
            {model_id: spec for policy in model_policies for model_id, spec in policy.model_specs.items()}
        )
        self._model_pricing = MappingProxyType(
            {
                model_id: provenance
                for policy in model_policies
                for model_id, provenance in policy.production_model_pricing.items()
            }
        )
        self._model_replacements = MappingProxyType(
            {
                source_id: target_id
                for policy in model_policies
                for source_id, target_id in policy.platform_model_replacements.items()
            }
        )
        catalog_policies = self._state.catalog_exposure_policies.values()
        self._hidden_catalog_tools = frozenset(name for policy in catalog_policies for name in policy.hidden_tools)
        self._hidden_catalog_artifacts = frozenset(
            name for policy in catalog_policies for name in policy.hidden_artifacts
        )
        self._disabled_runtime_tools = frozenset(
            name for policy in self._state.tool_runtime_policies.values() for name in policy.disabled_tools
        )
        baseline_tool_exclusions_view.set(MappingProxyType(dict(self._state.agent_baseline_tool_exclusions)))

    def register_resource_policy(
        self,
        resource_type: Literal["skill", "artifact_type"],
        resource_name: str,
        *,
        default_agents: Iterable[str],
        excluded_agents: Iterable[str] = (),
        admin_only: bool = False,
        default_for_new_agent: bool = False,
    ) -> None:
        if resource_type not in {"skill", "artifact_type"}:
            raise ExtensionContributionError("resource_type must be skill or artifact_type")
        if not isinstance(resource_name, str) or not _KEBAB_OR_SNAKE_NAME_RE.fullmatch(resource_name):
            raise ExtensionContributionError("resource_name must be an exact resource identifier")
        if type(admin_only) is not bool:
            raise ExtensionContributionError("admin_only must be boolean")
        if type(default_for_new_agent) is not bool:
            raise ExtensionContributionError("default_for_new_agent must be boolean")
        defaults = _exact_names("default_agents", default_agents, is_exact_str, _AGENT_NAMES)
        exclusions = _exact_names("excluded_agents", excluded_agents, is_exact_str, _AGENT_NAMES)
        if set(defaults) & set(exclusions):
            raise ExtensionContributionError("default and excluded agents must not overlap")
        policy = ResourcePolicyContribution(defaults, exclusions, admin_only, default_for_new_agent)
        key = (resource_type, resource_name)
        with self._lock:
            existing = self._state.resource_policies.get(key)
            if existing is not None and existing != policy:
                raise ExtensionContributionError(f"resource policy {key!r} is already registered")
            self._state.resource_policies[key] = policy

    def resource_policy(self, resource_type: str, resource_name: str) -> ResourcePolicyContribution | None:
        with self._lock:
            return self._state.resource_policies.get((resource_type, resource_name))

    def resource_policies(self) -> Mapping[tuple[str, str], ResourcePolicyContribution]:
        with self._lock:
            return dict(self._state.resource_policies)

    def validate_resource_policies(
        self, *, agent_names: Collection[str], skill_names: Collection[str], artifact_names: Collection[str]
    ) -> None:
        resources = {"skill": set(skill_names), "artifact_type": set(artifact_names)}
        agents = set(agent_names)
        policies = self.resource_policies()
        unknown_resources = sorted(key for key in policies if key[1] not in resources[key[0]])
        unknown_agents_by_resource = {
            key: sorted((set(policy.default_agents) | set(policy.excluded_agents)) - agents)
            for key, policy in sorted(policies.items())
            if (set(policy.default_agents) | set(policy.excluded_agents)) - agents
        }
        if unknown_resources or unknown_agents_by_resource:
            raise ExtensionContributionError(
                "Resource policies reference unregistered resources: "
                f"unknown_resources={unknown_resources}, unknown_agents_by_resource={unknown_agents_by_resource}"
            )

    def register_tool_runtime_policy(self, policy_id: str, *, disabled_tools: Iterable[str]) -> None:
        """Add an installation restriction, independent of catalog visibility or assignments."""
        if not isinstance(policy_id, str) or not _DOTTED_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        names = _exact_names("disabled_tools", disabled_tools, _SNAKE_NAME_RE.fullmatch, _TOOL_NAMES)
        if not names:
            raise ExtensionContributionError("disabled_tools must not be empty")
        contribution = ToolRuntimePolicyContribution(policy_id, frozenset(names))
        with self._lock:
            existing = self._state.tool_runtime_policies.get(policy_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"tool runtime policy {policy_id!r} is already registered")
            self._state.tool_runtime_policies[policy_id] = contribution
            self._refresh_read_views()

    def is_tool_runtime_enabled(self, tool_name: str) -> bool:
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
        if not isinstance(policy_id, str) or not _DOTTED_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        tools = _exact_names("hidden_tools", hidden_tools, _SNAKE_NAME_RE.fullmatch, _TOOL_NAMES)
        artifacts = _exact_names("hidden_artifacts", hidden_artifacts, _ARTIFACT_NAME_RE.fullmatch, _ARTIFACT_NAMES)
        if not tools and not artifacts:
            raise ExtensionContributionError("a catalog exposure policy must hide at least one tool or artifact")

        contribution = CatalogExposurePolicyContribution(
            policy_id=policy_id,
            hidden_tools=frozenset(tools),
            hidden_artifacts=frozenset(artifacts),
        )
        with self._lock:
            existing = self._state.catalog_exposure_policies.get(policy_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"catalog exposure policy {policy_id!r} is already registered")
            self._state.catalog_exposure_policies[policy_id] = contribution
            self._refresh_read_views()

    def register_platform_model_policy(
        self,
        policy_id: str,
        *,
        model_specs: Mapping[str, ModelSpec],
        platform_model_replacements: Mapping[str, str],
        production_model_pricing: Mapping[str, ExtensionModelPricingSource] | None = None,
    ) -> None:
        """Collect one policy; completed-union validation runs after all extension callbacks."""
        if not isinstance(policy_id, str) or not _DOTTED_ID_RE.fullmatch(policy_id):
            raise ExtensionContributionError("policy_id must be a lowercase identifier using dots or dashes")
        if (
            not isinstance(model_specs, Mapping)
            or not isinstance(platform_model_replacements, Mapping)
            or (production_model_pricing is not None and not isinstance(production_model_pricing, Mapping))
        ):
            raise ExtensionContributionError(
                "model_specs, platform_model_replacements, and production_model_pricing must be mappings"
            )

        # ModelSpec is mutable; registry-owned copies keep extension module globals
        # from altering a registered schedule.
        specs = copy.deepcopy(dict(model_specs))
        replacements = dict(platform_model_replacements)
        pricing_sources = dict(production_model_pricing or {})
        if not specs and not replacements and not pricing_sources:
            raise ExtensionContributionError("a platform model policy must contribute specs or replacements")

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
            if spec.provider != PROVIDER_ALIASES.get(route_prefix := model_id.partition("/")[0], route_prefix)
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
        pricing_provenance = {
            model_id: build_extension_model_pricing_provenance(
                policy_id=policy_id,
                model_id=model_id,
                spec=specs[model_id],
                source=source,
            )
            for model_id, source in pricing_sources.items()
        }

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
            existing = self._state.platform_model_policies.get(policy_id)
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
                model_id
                for registered in self._state.platform_model_policies.values()
                for model_id in registered.model_specs
            }
            core_model_ids = set(get_supported_model_ids()) - existing_specs
            duplicate_core_specs = sorted(set(specs) & core_model_ids)
            if duplicate_core_specs:
                raise ExtensionContributionError(
                    f"extension model specs duplicate existing code-owned model ids: {duplicate_core_specs}"
                )
            self._state.platform_model_policies[policy_id] = contribution
            self._refresh_read_views()

    def validate_platform_model_policies(self) -> None:
        """Validate cross-extension model ownership against the completed union."""

        with self._lock:
            policies = tuple(
                self._state.platform_model_policies[policy_id]
                for policy_id in sorted(self._state.platform_model_policies)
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

    def register_agent_tool_defaults(
        self,
        agent_name: str,
        tool_names: Iterable[str],
        *,
        excluded_baseline_tool_names: Iterable[str] = (),
    ) -> None:
        """Add default tools for ``agent_name`` and withhold baseline tools it is not granted.

        ``excluded_baseline_tool_names`` names ``EXCLUDABLE_BASELINE_TOOL_NAMES`` that capability convergence does
        not grant this agent; a tenant can still assign one explicitly.
        """
        if not is_exact_str(agent_name):
            raise ExtensionContributionError("agent_name must be a non-empty exact AgentFlow agent name")
        additions = frozenset(_exact_names("tool_names", tool_names, _SNAKE_NAME_RE.fullmatch, _TOOL_NAMES))
        exclusions = frozenset(
            _exact_names(
                "excluded_baseline_tool_names",
                excluded_baseline_tool_names,
                EXCLUDABLE_BASELINE_TOOL_NAMES.__contains__,
                "excludable baseline tool names",
            )
        )
        if not additions and not exclusions:
            raise ExtensionContributionError("tool_names and excluded_baseline_tool_names must not both be empty")
        with self._lock:
            if additions:
                self._state.agent_tool_defaults[agent_name] = (
                    self._state.agent_tool_defaults.get(agent_name, frozenset()) | additions
                )
            if exclusions:
                self._state.agent_baseline_tool_exclusions[agent_name] = (
                    self._state.agent_baseline_tool_exclusions.get(agent_name, frozenset()) | exclusions
                )
                self._refresh_read_views()

    def register_agent_relationship_defaults(
        self,
        parent_agent_name: str,
        child_agent_names: Iterable[str],
        *,
        excluded_child_agent_names: Iterable[str] = (),
    ) -> None:
        if not is_exact_str(parent_agent_name):
            raise ExtensionContributionError("parent_agent_name must be a non-empty exact AgentFlow agent name")
        children = frozenset(_exact_names("child_agent_names", child_agent_names, is_exact_str, _AGENT_NAMES))
        exclusions = frozenset(
            _exact_names("excluded_child_agent_names", excluded_child_agent_names, is_exact_str, _AGENT_NAMES)
        )
        if not children and not exclusions:
            raise ExtensionContributionError("child_agent_names and excluded_child_agent_names must not both be empty")
        if parent_agent_name in children or parent_agent_name in exclusions:
            raise ExtensionContributionError("an agent relationship cannot make an agent its own child")
        with self._lock:
            if children:
                self._state.agent_relationship_defaults[parent_agent_name] = (
                    self._state.agent_relationship_defaults.get(parent_agent_name, frozenset()) | children
                )
            if exclusions:
                self._state.agent_relationship_exclusions[parent_agent_name] = (
                    self._state.agent_relationship_exclusions.get(parent_agent_name, frozenset()) | exclusions
                )

    def register_api_router(
        self,
        router_id: str,
        router: APIRouter,
        *,
        mount: ExtensionApiRouterMount,
        public_routes: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        if not isinstance(router_id, str) or not _DOTTED_ID_RE.fullmatch(router_id):
            raise ExtensionContributionError("router_id must be a lowercase identifier using dots or dashes")
        if not isinstance(router, APIRouter):
            raise ExtensionContributionError("router must be a fastapi.APIRouter")
        if not isinstance(mount, ExtensionApiRouterMount):
            raise ExtensionContributionError("mount must be ExtensionApiRouterMount.API_V1 or FIXED_PATH")
        contribution = ExtensionApiRouterContribution(
            router_id=router_id,
            router=router,
            mount=mount,
            public_routes=_public_route_entries(router_id, public_routes),
        )
        with self._lock:
            existing = self._state.api_routers.get(router_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension API router {router_id!r} is already registered")
            self._state.api_routers[router_id] = contribution

    def register_agent_artifact_defaults(self, agent_name: str, artifact_names: Iterable[str]) -> None:
        if not is_exact_str(agent_name):
            raise ExtensionContributionError("agent_name must be a non-empty exact AgentFlow agent name")
        additions = frozenset(
            _exact_names("artifact_names", artifact_names, _ARTIFACT_NAME_RE.fullmatch, _ARTIFACT_NAMES)
        )
        if not additions:
            raise ExtensionContributionError("artifact_names must not be empty")
        with self._lock:
            self._state.agent_artifact_defaults[agent_name] = (
                self._state.agent_artifact_defaults.get(agent_name, frozenset()) | additions
            )

    def register_streaming_tags(
        self,
        owner_id: str,
        *,
        buffered_tags: Iterable[str] = (),
        unbuffered_tags: Iterable[str] = (),
    ) -> None:
        """Declare extension-owned UI tags and their stream handling mode."""
        if not isinstance(owner_id, str) or not _DOTTED_ID_RE.fullmatch(owner_id):
            raise ExtensionContributionError("owner_id must be a lowercase identifier using dots or dashes")

        buffered = _exact_names("buffered_tags", buffered_tags, _SNAKE_NAME_RE.fullmatch, _TAG_NAMES)
        unbuffered = _exact_names("unbuffered_tags", unbuffered_tags, _SNAKE_NAME_RE.fullmatch, _TAG_NAMES)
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
            existing = self._state.streaming_tags.get(owner_id)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension streaming tags {owner_id!r} are already registered")
            claimed_tags = {
                tag
                for registered in self._state.streaming_tags.values()
                for tag in registered.buffered_tags | registered.unbuffered_tags
            }
            duplicate_tags = sorted(claimed_tags & (set(buffered) | set(unbuffered)))
            if duplicate_tags:
                raise ExtensionContributionError(f"streaming tags already have an owner: {duplicate_tags}")
            self._state.streaming_tags[owner_id] = contribution

    def register_readiness_check(self, check_id: str, check: ExtensionReadinessCheck) -> None:
        if not isinstance(check_id, str) or not _DOTTED_ID_RE.fullmatch(check_id):
            raise ExtensionContributionError("check_id must be a lowercase identifier using dots or dashes")
        if not callable(check):
            raise ExtensionContributionError("readiness check must be callable")
        with self._lock:
            existing = self._state.readiness_checks.get(check_id)
            if existing is check:
                return
            if existing is not None:
                raise ExtensionContributionError(f"readiness check {check_id!r} is already registered")
            self._state.readiness_checks[check_id] = check

    def register_client(self, client_name: str, singleton: BaseClientSingleton) -> None:
        if not isinstance(client_name, str) or not _KEBAB_OR_SNAKE_NAME_RE.fullmatch(client_name):
            raise ExtensionContributionError("client_name must be a lowercase identifier")
        if not isinstance(singleton, BaseClientSingleton):
            raise ExtensionContributionError("singleton must be a BaseClientSingleton")
        with self._lock:
            existing = self._state.client_overrides.get(client_name)
            if existing is singleton:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension client {client_name!r} is already registered")
            self._state.client_overrides[client_name] = singleton

    def register_scheduled_job(
        self,
        job_type: str,
        *,
        schedule: str,
        timezone: str,
        handler: ExtensionScheduledJobHandler,
    ) -> None:
        if not isinstance(job_type, str) or not _SNAKE_NAME_RE.fullmatch(job_type):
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
            existing = self._state.scheduled_jobs.get(job_type)
            if existing == contribution:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension scheduled job {job_type!r} is already registered")
            self._state.scheduled_jobs[job_type] = contribution

    def register_shutdown_hook(self, hook_id: str, hook: ExtensionShutdownHook) -> None:
        if not isinstance(hook_id, str) or not _DOTTED_ID_RE.fullmatch(hook_id):
            raise ExtensionContributionError("hook_id must be a lowercase identifier using dots or dashes")
        if not callable(hook) or not inspect.iscoroutinefunction(hook):
            raise ExtensionContributionError("shutdown hook must be an async callable")
        with self._lock:
            existing = self._state.shutdown_hooks.get(hook_id)
            if existing is hook:
                return
            if existing is not None:
                raise ExtensionContributionError(f"extension shutdown hook {hook_id!r} is already registered")
            self._state.shutdown_hooks[hook_id] = hook

    def apply_client_overrides(self) -> None:
        """Install extension clients after built-in import-time discovery completes."""
        with self._lock:
            overrides = tuple(sorted(self._state.client_overrides.items()))
        for client_name, singleton in overrides:
            base_client.register_client(client_name, singleton, replace=True)

    def client_overrides(self) -> Mapping[str, BaseClientSingleton]:
        with self._lock:
            return dict(self._state.client_overrides)

    def scheduled_jobs(self) -> tuple[ExtensionScheduledJobContribution, ...]:
        with self._lock:
            return tuple(self._state.scheduled_jobs[job_type] for job_type in sorted(self._state.scheduled_jobs))

    def shutdown_hooks(self) -> tuple[tuple[str, ExtensionShutdownHook], ...]:
        with self._lock:
            return tuple(sorted(self._state.shutdown_hooks.items()))

    def platform_model_specs(self) -> dict[str, ModelSpec]:
        return dict(self._model_specs)

    def platform_model_spec(self, model_id: str) -> ModelSpec | None:
        return self._model_specs.get(model_id)

    def production_model_pricing_for_model(self, model_id: str) -> ExtensionModelPricingProvenance | None:
        return self._model_pricing.get(model_id)

    def platform_model_replacements(self) -> dict[str, str]:
        return dict(self._model_replacements)

    def agent_tool_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._state.agent_tool_defaults)

    def agent_relationship_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._state.agent_relationship_defaults)

    def agent_relationship_exclusions(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._state.agent_relationship_exclusions)

    def api_routers(self) -> tuple[ExtensionApiRouterContribution, ...]:
        with self._lock:
            return tuple(self._state.api_routers[router_id] for router_id in sorted(self._state.api_routers))

    def agent_artifact_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._state.agent_artifact_defaults)

    def streaming_tags(self) -> tuple[ExtensionStreamingTagsContribution, ...]:
        with self._lock:
            return tuple(self._state.streaming_tags[owner_id] for owner_id in sorted(self._state.streaming_tags))

    def catalog_exposure_policies(self) -> tuple[CatalogExposurePolicyContribution, ...]:
        with self._lock:
            return tuple(
                self._state.catalog_exposure_policies[policy_id]
                for policy_id in sorted(self._state.catalog_exposure_policies)
            )

    def hidden_catalog_tool_names(self) -> frozenset[str]:
        return self._hidden_catalog_tools

    def hidden_catalog_artifact_names(self) -> frozenset[str]:
        return self._hidden_catalog_artifacts

    def validate_streaming_tags(self, *, reserved_tags: Collection[str]) -> None:
        """Reject extension tags claimed by core or registered artifacts."""
        reserved = set(reserved_tags)
        with self._lock:
            claimed = {
                tag
                for contribution in self._state.streaming_tags.values()
                for tag in contribution.buffered_tags | contribution.unbuffered_tags
            }
        collisions = sorted(reserved & claimed)
        if collisions:
            raise ExtensionContributionError(f"Extension streaming tags collide with reserved tags: {collisions}")

    def validate_agent_tool_defaults(
        self,
        *,
        registered_agent_names: Collection[str] | None = None,
        registered_tool_names: Collection[str],
    ) -> None:
        tools = frozenset(registered_tool_names)
        defaults = self.agent_tool_defaults()

        unknown_agents = (
            sorted(set(defaults) - set(registered_agent_names)) if registered_agent_names is not None else []
        )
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
            defaults = dict(self._state.agent_relationship_defaults)
            exclusions = dict(self._state.agent_relationship_exclusions)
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

    def validate_agent_artifact_defaults(
        self,
        *,
        registered_agent_names: Collection[str],
        registered_artifact_names: Collection[str],
    ) -> None:
        agents = frozenset(registered_agent_names)
        artifacts = frozenset(registered_artifact_names)
        with self._lock:
            defaults = dict(self._state.agent_artifact_defaults)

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
            checks = tuple(sorted(self._state.readiness_checks.items()))
        for check_id, check in checks:
            try:
                result = check()
                if result is not None:
                    raise TypeError("readiness checks must return None")
            except Exception as exc:  # noqa: BLE001 - customer checks can raise arbitrary configuration errors
                safe_error = redact_text(str(exc))
                raise ExtensionReadinessError(f"Extension readiness check {check_id!r} failed: {safe_error}") from exc

    def snapshot(self) -> ExtensionContributionState:
        with self._lock:
            return self._state.copy()

    def restore(self, snapshot: ExtensionContributionState) -> None:
        with self._lock:
            self._state = snapshot.copy()
            self._refresh_read_views()


extension_contribution_registry = ExtensionContributionRegistry()


def register_resource_policy(
    resource_type: Literal["skill", "artifact_type"],
    resource_name: str,
    *,
    default_agents: Iterable[str],
    excluded_agents: Iterable[str] = (),
    admin_only: bool = False,
    default_for_new_agent: bool = False,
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
        default_for_new_agent=default_for_new_agent,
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


def register_api_router(
    router_id: str,
    router: APIRouter,
    *,
    mount: ExtensionApiRouterMount,
    public_routes: Mapping[tuple[str, str], str] | None = None,
) -> None:
    """Register an extension router under the explicit API v1 or fixed-path namespace.

    Every route must depend on the host's principal check (``Depends(get_current_principal)`` or
    ``get_current_user`` from ``app.extension_api``). A route that is deliberately public, or verifies its own
    credential, is listed in ``public_routes`` as ``{("GET", "/router/path"): "why no principal is needed"}``.
    """
    extension_contribution_registry.register_api_router(router_id, router, mount=mount, public_routes=public_routes)


def register_agent_artifact_defaults(agent_name: str, artifact_names: Iterable[str]) -> None:
    """Add default artifact assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_artifact_defaults(agent_name, artifact_names)


def register_streaming_tags(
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


def register_readiness_check(check_id: str, check: ExtensionReadinessCheck) -> None:
    """Register a synchronous, side-effect-free configuration check."""
    extension_contribution_registry.register_readiness_check(check_id, check)


def register_client(client_name: str, singleton: BaseClientSingleton) -> None:
    """Contribute a client that takes ownership after built-in discovery."""
    extension_contribution_registry.register_client(client_name, singleton)


def register_scheduled_job(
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


def register_shutdown_hook(hook_id: str, hook: ExtensionShutdownHook) -> None:
    """Register one bounded async cleanup callback owned by an extension."""
    extension_contribution_registry.register_shutdown_hook(hook_id, hook)


def register_platform_model_policy(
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
    "ExtensionApiRouterMount",
    "ExtensionContributionError",
    "ExtensionModelPricingSource",
    "ExtensionReadinessCheck",
    "ExtensionScheduledJobHandler",
    "ExtensionShutdownHook",
    "register_agent_artifact_defaults",
    "register_agent_relationship_defaults",
    "register_agent_tool_defaults",
    "register_api_router",
    "register_catalog_exposure_policy",
    "register_client",
    "register_platform_model_policy",
    "register_readiness_check",
    "register_resource_policy",
    "register_scheduled_job",
    "register_shutdown_hook",
    "register_streaming_tags",
    "register_tool_runtime_policy",
]
