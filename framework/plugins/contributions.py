"""Small registries for contributions owned by configured extension modules.

Extension modules are explicitly imported from ``AGENTFLOW_EXTENSION_MODULES``.
They use the helpers in this module only for the two contribution types that
cannot already register themselves through AgentFlow's existing decorators or
provider registries: bundled tool defaults and configuration readiness checks.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
import re
import threading

from framework.security.redaction import redact_text

ExtensionReadinessCheck = Callable[[], None]

_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_CHECK_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")


class ExtensionContributionError(ValueError):
    """Raised when a configured module declares an invalid contribution."""


class ExtensionReadinessError(RuntimeError):
    """Raised when required extension configuration is unavailable."""


@dataclass(frozen=True, slots=True)
class ExtensionContributionSnapshot:
    agent_tool_defaults: Mapping[str, frozenset[str]]
    readiness_checks: Mapping[str, ExtensionReadinessCheck]


class ExtensionContributionRegistry:
    """Process-wide contributions from the explicitly configured modules."""

    def __init__(self) -> None:
        self._agent_tool_defaults: dict[str, frozenset[str]] = {}
        self._readiness_checks: dict[str, ExtensionReadinessCheck] = {}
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

    def agent_tool_defaults(self) -> dict[str, frozenset[str]]:
        with self._lock:
            return dict(self._agent_tool_defaults)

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

    def validate_readiness(self) -> None:
        with self._lock:
            checks = tuple(sorted(self._readiness_checks.items()))
        for check_id, check in checks:
            try:
                result = check()
                if result is not None:
                    raise TypeError("readiness checks must return None")
            except Exception as exc:  # noqa: BLE001 - configured checks can raise arbitrary configuration errors
                safe_error = redact_text(str(exc))
                raise ExtensionReadinessError(f"Extension readiness check {check_id!r} failed: {safe_error}") from exc

    def snapshot(self) -> ExtensionContributionSnapshot:
        with self._lock:
            return ExtensionContributionSnapshot(
                agent_tool_defaults=dict(self._agent_tool_defaults),
                readiness_checks=dict(self._readiness_checks),
            )

    def restore(self, snapshot: ExtensionContributionSnapshot) -> None:
        with self._lock:
            self._agent_tool_defaults.clear()
            self._agent_tool_defaults.update(snapshot.agent_tool_defaults)
            self._readiness_checks.clear()
            self._readiness_checks.update(snapshot.readiness_checks)


extension_contribution_registry = ExtensionContributionRegistry()


def register_agent_tool_defaults(agent_name: str, tool_names: Iterable[str]) -> None:
    """Add default tool assignments for a code-registered customer agent."""
    extension_contribution_registry.register_agent_tool_defaults(agent_name, tool_names)


def register_extension_readiness_check(check_id: str, check: ExtensionReadinessCheck) -> None:
    """Register a synchronous, side-effect-free configuration check."""
    extension_contribution_registry.register_readiness_check(check_id, check)


__all__ = [
    "ExtensionContributionError",
    "ExtensionReadinessCheck",
    "ExtensionReadinessError",
    "extension_contribution_registry",
    "register_agent_tool_defaults",
    "register_extension_readiness_check",
]
