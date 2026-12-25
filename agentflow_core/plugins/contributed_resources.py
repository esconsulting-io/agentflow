"""Installation-specific resource defaults, catalog visibility and streaming tags."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import threading

from agentflow_core.plugins.scoped_config import ScopedConfigSectionHandler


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
class ResourcePolicyContribution:
    """Installation-owned default assignments and runtime access for one resource."""

    default_agents: tuple[str, ...]
    excluded_agents: tuple[str, ...]
    admin_only: bool
    default_for_new_agent: bool = False


class ContributedResources:
    """Read the current registry's resource policies and streaming tags without loading extensions."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.bind({}, {}, (), {})

    def bind(
        self,
        policies: Mapping[tuple[str, str], ResourcePolicyContribution],
        tags: Mapping[str, ExtensionStreamingTagsContribution],
        catalogs: Collection[CatalogExposurePolicyContribution],
        sections: Mapping[str, ScopedConfigSectionHandler],
    ) -> None:
        # The registry owns these maps and mutates them under our shared lock.
        # Snapshot restoration replaces the maps, so readers must follow the new state.
        with self.lock:
            self._policies = policies
            self._tags = tags
            self._sections = sections
            self._hidden_tools = frozenset(name for policy in catalogs for name in policy.hidden_tools)
            self._hidden_artifacts = frozenset(name for policy in catalogs for name in policy.hidden_artifacts)

    def resource_policy(self, resource_type: str, resource_name: str) -> ResourcePolicyContribution | None:
        with self.lock:
            return self._policies.get((resource_type, resource_name))

    def streaming_tags(self) -> tuple[ExtensionStreamingTagsContribution, ...]:
        with self.lock:
            return tuple(self._tags[owner_id] for owner_id in sorted(self._tags))

    def scoped_config_sections(self) -> dict[str, ScopedConfigSectionHandler]:
        with self.lock:
            return dict(self._sections)

    def hidden_catalog_tool_names(self) -> frozenset[str]:
        return self._hidden_tools

    def hidden_catalog_artifact_names(self) -> frozenset[str]:
        return self._hidden_artifacts


contributed_resources = ContributedResources()
