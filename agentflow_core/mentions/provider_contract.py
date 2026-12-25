"""Implementation-independent contract for a searchable mention source."""

from __future__ import annotations

from typing import Any

from agentflow_core.mentions.models import (
    MentionDefinition,
    MentionHydrationResult,
    MentionOption,
    MentionOptionHover,
    MentionSearchContext,
)


class MentionProviderError(RuntimeError):
    """A mention provider cannot serve the request (misconfigured, unregistered, or upstream failure)."""


class MentionSearchProvider:
    """Developer-authored adapter for a searchable mention source."""

    key: str
    label: str
    description: str
    generic_search_available = True
    generic_hydration_available = True
    custom_config_available = True
    config_schema: dict[str, Any] = {}
    integration_id: str | None = None

    def validate_source_config(self, source_config: dict[str, Any]) -> None:
        _ = source_config

    async def validate_configurable_source_available(self, source_config: dict[str, Any]) -> None:
        _ = source_config

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        _ = (definition, query, limit, context)
        return []

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        """Resolve a ref id to its current name and fields, or ``None`` if it no longer exists.

        There is deliberately no default implementation: a provider that cannot
        look an id up must say so rather than echo the caller's stale label back
        as if it were freshly resolved.
        """
        _ = (definition, ref_id, ref)
        raise NotImplementedError(f"{type(self).__name__} does not implement mention hydration")

    async def hover(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
    ) -> MentionOptionHover | None:
        """Detail rows to show when someone hovers a badge of this type.

        Separate from ``hydrate`` because it is fetched lazily, on hover, rather
        than for every badge in a transcript: hover detail is entity content, and
        pulling it to render a pill is the cost this split exists to avoid.
        Providers with nothing configured return ``None``.
        """
        _ = (definition, ref_id)
        return None
