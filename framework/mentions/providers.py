from __future__ import annotations

from html import escape
from typing import Any, Protocol, runtime_checkable

from framework.integrations.availability import get_integration_availability
from framework.integrations.manifests import get_integration_manifest, is_integration_provider_id
from framework.mentions.models import (
    MentionDataObject,
    MentionDefinition,
    MentionHydrationResult,
    MentionOption,
    MentionOptionHover,
    MentionSearchContext,
)


@runtime_checkable
class MentionDataObjectCatalogProvider(Protocol):
    """Optional provider capability for installation-owned data-object catalogs."""

    key: str

    async def list_data_objects(self) -> list[MentionDataObject]: ...


class MentionProviderError(RuntimeError):
    pass


class MentionSourceUnavailableError(MentionProviderError):
    pass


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

    def validate_configurable_source(self, source_config: dict[str, Any]) -> None:
        self.validate_source_config(source_config)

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


class StaticOptionsMentionProvider(MentionSearchProvider):
    key = "static"
    label = "Static options"
    description = "Simple configured options, useful for previews and test fixtures."
    config_schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["id", "name"],
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "subtitle": {"type": "string"},
                        "icon": {"type": "string"},
                        "icon_color": {"type": "string"},
                    },
                    "additionalProperties": True,
                },
                "default": [],
            }
        },
        "additionalProperties": False,
    }

    def validate_source_config(self, source_config: dict[str, Any]) -> None:
        unknown_keys = sorted(set(source_config) - {"options"})
        if unknown_keys:
            raise MentionProviderError(
                f"static provider source_config has unsupported keys: {', '.join(unknown_keys)}."
            )
        options = source_config.get("options", [])
        if not isinstance(options, list):
            raise MentionProviderError("static provider source_config.options must be an array.")
        for index, item in enumerate(options):
            if not isinstance(item, dict):
                raise MentionProviderError(f"static provider source_config.options[{index}] must be an object.")
            for key in ("id", "name"):
                value = item.get(key)
                if not isinstance(value, str) or value != value.strip() or not value:
                    raise MentionProviderError(
                        f"static provider source_config.options[{index}].{key} must be a non-empty string."
                    )
            for key in ("subtitle", "icon", "icon_color"):
                value = item.get(key)
                if value is not None and (not isinstance(value, str) or value != value.strip() or not value):
                    raise MentionProviderError(
                        f"static provider source_config.options[{index}].{key} must be a non-empty string."
                    )

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        _ = context
        self.validate_source_config(definition.source_config)
        options = definition.source_config.get("options", [])
        normalized_query = query.casefold().strip()
        results: list[MentionOption] = []
        for item in options:
            item_id = item["id"]
            name = item["name"]
            haystack = f"{name} {item.get('subtitle') or ''}".casefold()
            if normalized_query and normalized_query not in haystack:
                continue
            results.append(
                MentionOption(
                    id=item_id,
                    name=name,
                    subtitle=item.get("subtitle"),
                    icon=item.get("icon") or definition.icon,
                    icon_color=item.get("icon_color") or definition.icon_color,
                    metadata={
                        k: v for k, v in item.items() if k not in {"id", "name", "subtitle", "icon", "icon_color"}
                    },
                )
            )
            if len(results) >= limit:
                break
        return results

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        _ = ref
        self.validate_source_config(definition.source_config)
        for item in definition.source_config.get("options", []):
            if item["id"] == ref_id:
                return MentionHydrationResult(id=ref_id, name=item["name"], fields=item)
        return None


class PlaceholderMentionProvider(MentionSearchProvider):
    generic_search_available = False
    generic_hydration_available = False
    custom_config_available = False

    def __init__(self, *, key: str, label: str, description: str) -> None:
        self.key = key
        self.label = label
        self.description = description

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        _ = (definition, query, limit, context)
        raise MentionProviderError(
            f"Mention provider '{self.key}' is served by an existing picker or needs a developer adapter."
        )

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        _ = (definition, ref_id, ref)
        raise MentionProviderError(
            f"Mention provider '{self.key}' is served by an existing resolver or needs a developer adapter."
        )


_PROVIDERS: dict[str, MentionSearchProvider] = {"static": StaticOptionsMentionProvider()}


def is_mention_provider_registered(provider_key: str) -> bool:
    return provider_key in _PROVIDERS


def register_placeholder_mention_provider(key: str, label: str, description: str) -> None:
    _PROVIDERS[key] = PlaceholderMentionProvider(key=key, label=label, description=description)


def register_mention_provider(provider: MentionSearchProvider) -> None:
    if provider.integration_id is not None and not is_integration_provider_id(provider.integration_id):
        raise ValueError(
            f"Mention provider '{provider.key}' references unknown integration id '{provider.integration_id}'."
        )
    _PROVIDERS[provider.key] = provider


def _register_core_mention_providers() -> None:
    from framework.mentions.core_providers import get_core_mention_providers
    from framework.mentions.http_provider import HttpMentionProvider

    for provider in [*get_core_mention_providers(), HttpMentionProvider()]:
        register_mention_provider(provider)


_register_core_mention_providers()


def list_provider_metadata() -> list[dict[str, Any]]:
    return [
        {
            "key": provider.key,
            "label": provider.label,
            "description": provider.description,
            "generic_search_available": provider.generic_search_available,
            "generic_hydration_available": provider.generic_hydration_available,
            "custom_config_available": provider.custom_config_available,
            "config_schema": provider.config_schema,
            "integration_id": provider.integration_id,
        }
        for provider in sorted(_PROVIDERS.values(), key=lambda item: item.label.lower())
    ]


def get_provider(provider_key: str) -> MentionSearchProvider:
    provider = _PROVIDERS.get(provider_key)
    if provider is None:
        raise MentionProviderError(f"Mention provider '{provider_key}' is not registered.")
    return provider


def get_data_object_catalog_provider() -> MentionDataObjectCatalogProvider:
    """Return the one configured data-object catalog provider."""
    providers = [provider for provider in _PROVIDERS.values() if isinstance(provider, MentionDataObjectCatalogProvider)]
    if not providers:
        raise MentionProviderError("No data-object mention catalog provider is registered.")
    if len(providers) > 1:
        provider_keys = ", ".join(sorted(provider.key for provider in providers))
        raise MentionProviderError(f"Multiple data-object mention catalog providers are registered: {provider_keys}.")
    return providers[0]


async def _mention_provider_unavailable_reason(provider: MentionSearchProvider) -> str | None:
    if provider.integration_id is None:
        return None
    availability = await get_integration_availability(provider.integration_id)
    if availability.configured:
        return None
    if availability.reason is not None:
        return availability.reason
    integration = get_integration_manifest(provider.integration_id)
    return f"{integration.display_name} integration is not configured."


async def require_mention_provider_available(provider: MentionSearchProvider) -> None:
    reason = await _mention_provider_unavailable_reason(provider)
    if reason is not None:
        raise MentionSourceUnavailableError(reason)


async def filter_available_mention_definitions(
    definitions: list[MentionDefinition],
) -> list[MentionDefinition]:
    availability_by_provider: dict[str, bool] = {}
    for definition in definitions:
        provider = get_provider(definition.provider_key)
        if provider.integration_id is None or provider.key in availability_by_provider:
            continue
        availability_by_provider[provider.key] = await _mention_provider_unavailable_reason(provider) is None
    return [
        definition
        for definition in definitions
        if get_provider(definition.provider_key).integration_id is None
        or availability_by_provider[definition.provider_key]
    ]


async def search_mentions(
    definition: MentionDefinition,
    *,
    query: str,
    limit: int,
    context: MentionSearchContext | None = None,
) -> list[dict[str, Any]]:
    provider = get_provider(definition.provider_key)
    await require_mention_provider_available(provider)
    results = await provider.search(definition, query=query, limit=limit, context=context)
    return [result.model_dump(mode="json") for result in results]


def _render_template(template: str, fields: dict[str, Any]) -> str:
    result = template
    for key, value in fields.items():
        if isinstance(value, (dict, list, tuple, set)):
            rendered = escape(str(value))
        else:
            rendered = escape("" if value is None else str(value))
        result = result.replace("{" + key + "}", rendered)
    return result


async def hydrate_mention(
    definition: MentionDefinition,
    *,
    ref_id: str,
    ref: dict[str, Any] | None = None,
) -> MentionHydrationResult | None:
    """Resolve a ref through its provider's scoped ``hydrate``; ``None`` when it is absent or not visible."""
    provider = get_provider(definition.provider_key)
    await require_mention_provider_available(provider)
    return await provider.hydrate(definition, ref_id=ref_id, ref=ref)


async def hydrate_mention_context(
    definition: MentionDefinition,
    *,
    ref_id: str,
    ref: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    hydrated = await hydrate_mention(definition, ref_id=ref_id, ref=ref)
    if hydrated is None:
        return None
    fields = {**hydrated.fields, "id": hydrated.id, "name": hydrated.name}
    template = definition.enrichment_config.get("template")
    if isinstance(template, str) and template.strip():
        content = _render_template(template, fields)
    else:
        tag_attrs = f'type="{escape(definition.key)}" id="{escape(hydrated.id)}" name="{escape(hydrated.name)}"'
        lines = [f"<dynamic_mention_context {tag_attrs}>"]
        for key, value in fields.items():
            if key in {"id", "name"} or value in (None, ""):
                continue
            lines.append(f"- {escape(str(key))}: {escape(str(value))}")
        lines.append("</dynamic_mention_context>")
        content = "\n".join(lines)
    return {
        "system": "dynamic",
        "type": definition.key,
        "ref_id": ref_id,
        "id": hydrated.id,
        "name": hydrated.name,
        "mention_type_id": definition.id,
        "content": hydrated.content or content,
    }
