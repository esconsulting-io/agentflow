"""Registries for extension contributions without an existing decorator seam."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import inspect
import re
import threading
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter
from fastapi import APIRouter

from framework.base_client import BaseClientSingleton, register_client
from framework.security.redaction import redact_text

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
class ExtensionContributionSnapshot:
    agent_tool_defaults: Mapping[str, frozenset[str]]
    agent_artifact_defaults: Mapping[str, frozenset[str]]
    agent_relationship_defaults: Mapping[str, frozenset[str]]
    api_routers: Mapping[str, ExtensionApiRouterContribution]
    new_agent_tool_recommendations: tuple[str, ...]
    new_agent_skill_defaults: tuple[str, ...]
    readiness_checks: Mapping[str, ExtensionReadinessCheck]
    client_overrides: Mapping[str, BaseClientSingleton]
    scheduled_jobs: Mapping[str, ExtensionScheduledJobContribution]
    shutdown_hooks: Mapping[str, ExtensionShutdownHook]


class ExtensionContributionRegistry:
    """Process-wide contributions from explicitly configured extensions."""

    def __init__(self) -> None:
        self._agent_tool_defaults: dict[str, frozenset[str]] = {}
        self._agent_artifact_defaults: dict[str, frozenset[str]] = {}
        self._agent_relationship_defaults: dict[str, frozenset[str]] = {}
        self._api_routers: dict[str, ExtensionApiRouterContribution] = {}
        self._new_agent_tool_recommendations: list[str] = []
        self._new_agent_skill_defaults: list[str] = []
        self._readiness_checks: dict[str, ExtensionReadinessCheck] = {}
        self._client_overrides: dict[str, BaseClientSingleton] = {}
        self._scheduled_jobs: dict[str, ExtensionScheduledJobContribution] = {}
        self._shutdown_hooks: dict[str, ExtensionShutdownHook] = {}
        self._lock = threading.RLock()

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

    def register_agent_relationship_defaults(self, parent_agent_name: str, child_agent_names: Iterable[str]) -> None:
        for field_name, value in (("parent_agent_name", parent_agent_name),):
            if not isinstance(value, str) or not value or value != value.strip():
                raise ExtensionContributionError(f"{field_name} must be a non-empty exact AgentFlow agent name")
        children = frozenset(child_agent_names)
        if not children:
            raise ExtensionContributionError("child_agent_names must not be empty")
        invalid_children = sorted(
            repr(name) for name in children if not isinstance(name, str) or not name or name != name.strip()
        )
        if invalid_children:
            raise ExtensionContributionError(
                f"child_agent_names must contain non-empty exact AgentFlow agent names: {invalid_children}"
            )
        if parent_agent_name in children:
            raise ExtensionContributionError("an agent relationship cannot make an agent its own child")
        with self._lock:
            self._agent_relationship_defaults[parent_agent_name] = (
                self._agent_relationship_defaults.get(parent_agent_name, frozenset()) | children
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

    def agent_tool_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_tool_defaults)

    def agent_relationship_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_relationship_defaults)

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
        unknown_parents = sorted(set(defaults) - registered)
        unknown_children_by_parent = {
            parent_name: sorted(child_names - registered)
            for parent_name, child_names in defaults.items()
            if child_names - registered
        }
        if unknown_parents or unknown_children_by_parent:
            raise ExtensionContributionError(
                "Extension agent relationship defaults reference unregistered agents: "
                f"unknown_parents={unknown_parents}, unknown_children_by_parent={unknown_children_by_parent}"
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
                agent_tool_defaults=dict(self._agent_tool_defaults),
                agent_artifact_defaults=dict(self._agent_artifact_defaults),
                agent_relationship_defaults=dict(self._agent_relationship_defaults),
                api_routers=dict(self._api_routers),
                new_agent_tool_recommendations=tuple(self._new_agent_tool_recommendations),
                new_agent_skill_defaults=tuple(self._new_agent_skill_defaults),
                readiness_checks=dict(self._readiness_checks),
                client_overrides=dict(self._client_overrides),
                scheduled_jobs=dict(self._scheduled_jobs),
                shutdown_hooks=dict(self._shutdown_hooks),
            )

    def restore(self, snapshot: ExtensionContributionSnapshot) -> None:
        with self._lock:
            self._agent_tool_defaults.clear()
            self._agent_tool_defaults.update(snapshot.agent_tool_defaults)
            self._agent_artifact_defaults.clear()
            self._agent_artifact_defaults.update(snapshot.agent_artifact_defaults)
            self._agent_relationship_defaults.clear()
            self._agent_relationship_defaults.update(snapshot.agent_relationship_defaults)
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


extension_contribution_registry = ExtensionContributionRegistry()


def register_agent_tool_defaults(agent_name: str, tool_names: Iterable[str]) -> None:
    """Add default tool assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_tool_defaults(agent_name, tool_names)


def register_agent_relationship_defaults(parent_agent_name: str, child_agent_names: Iterable[str]) -> None:
    """Add code-owned default child relationships for an extension agent."""
    extension_contribution_registry.register_agent_relationship_defaults(parent_agent_name, child_agent_names)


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


__all__ = [
    "ExtensionApiRouterContribution",
    "ExtensionApiRouterMount",
    "ExtensionContributionError",
    "ExtensionReadinessCheck",
    "ExtensionReadinessError",
    "ExtensionScheduledJobContribution",
    "ExtensionScheduledJobHandler",
    "ExtensionShutdownHook",
    "extension_contribution_registry",
    "register_agent_artifact_defaults",
    "register_agent_relationship_defaults",
    "register_agent_tool_defaults",
    "register_extension_api_router",
    "register_extension_client",
    "register_extension_readiness_check",
    "register_extension_scheduled_job",
    "register_extension_shutdown_hook",
    "register_new_agent_skill_defaults",
    "register_new_agent_tool_recommendations",
]
