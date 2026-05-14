from __future__ import annotations

from html import escape
from typing import Any

from framework.mentions.models import MentionDefinition, MentionHydrationResult, MentionOption


class MentionProviderError(RuntimeError):
    pass


class MentionSearchProvider:
    """Developer-authored adapter for a searchable mention source."""

    key: str
    label: str
    description: str
    generic_search_available = True
    generic_hydration_available = True
    custom_config_available = True

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
    ) -> list[MentionOption]:
        _ = (definition, query, limit)
        return []

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref_name: str = "",
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        _ = definition
        return MentionHydrationResult(id=ref_id, name=ref_name or ref_id, fields=dict(ref or {}))


class StaticOptionsMentionProvider(MentionSearchProvider):
    key = "static"
    label = "Static options"
    description = "Simple configured options, useful for previews and test fixtures."

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
    ) -> list[MentionOption]:
        options = definition.source_config.get("options")
        if not isinstance(options, list):
            return []
        normalized_query = query.casefold().strip()
        results: list[MentionOption] = []
        for item in options:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or item.get("label") or "").strip()
            if not item_id or not name:
                continue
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
                    metadata={k: v for k, v in item.items() if k not in {"id", "name", "label", "subtitle"}},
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
        ref_name: str = "",
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        options = definition.source_config.get("options")
        if isinstance(options, list):
            for item in options:
                if isinstance(item, dict) and str(item.get("id") or "") == ref_id:
                    return MentionHydrationResult(
                        id=ref_id,
                        name=str(item.get("name") or item.get("label") or ref_name or ref_id),
                        fields=item,
                    )
        return await super().hydrate(definition, ref_id=ref_id, ref_name=ref_name, ref=ref)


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
    ) -> list[MentionOption]:
        _ = (definition, query, limit)
        raise MentionProviderError(
            f"Mention provider '{self.key}' is served by an existing picker or needs a developer adapter."
        )

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref_name: str = "",
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        _ = (definition, ref_id, ref_name, ref)
        raise MentionProviderError(
            f"Mention provider '{self.key}' is served by an existing resolver or needs a developer adapter."
        )


_PROVIDERS: dict[str, MentionSearchProvider] = {
    "static": StaticOptionsMentionProvider(),
}


def _register_placeholder(key: str, label: str, description: str) -> None:
    _PROVIDERS[key] = PlaceholderMentionProvider(key=key, label=label, description=description)


for _key, _label, _description in (
    ("knowledge_base", "Knowledge bases", "Existing AgentFlow knowledge base picker."),
    ("file", "Files", "Existing AgentFlow file picker and document viewer."),
    ("crm", "CRM records", "Existing account, opportunity, and contact mention provider."),
    ("meetings", "Meetings", "Existing meeting mention provider."),
    ("emails", "Emails", "Existing email and email-thread mention provider."),
    ("slack", "Slack", "Existing Slack directory and history provider."),
    ("syncly_issue", "Syncly issues", "Developer adapter for Syncly Issue/IssueStatus GraphQL."),
    ("entity_schema", "Entity schema rows", "Developer adapter for generic entity schema / entity upload rows."),
):
    _register_placeholder(_key, _label, _description)


def list_provider_metadata() -> list[dict[str, Any]]:
    return [
        {
            "key": provider.key,
            "label": provider.label,
            "description": provider.description,
            "generic_search_available": provider.generic_search_available,
            "generic_hydration_available": provider.generic_hydration_available,
            "custom_config_available": provider.custom_config_available,
        }
        for provider in sorted(_PROVIDERS.values(), key=lambda item: item.label.lower())
    ]


def get_provider(provider_key: str) -> MentionSearchProvider:
    provider = _PROVIDERS.get(provider_key)
    if provider is None:
        raise MentionProviderError(f"Mention provider '{provider_key}' is not registered.")
    return provider


async def search_mentions(definition: MentionDefinition, *, query: str, limit: int) -> list[dict[str, Any]]:
    provider = get_provider(definition.provider_key)
    results = await provider.search(definition, query=query, limit=limit)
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


async def hydrate_mention_context(
    definition: MentionDefinition,
    *,
    ref_id: str,
    ref_name: str = "",
    ref: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    provider = get_provider(definition.provider_key)
    hydrated = await provider.hydrate(definition, ref_id=ref_id, ref_name=ref_name, ref=ref)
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
        "id": hydrated.id,
        "name": hydrated.name,
        "mention_type_id": definition.id,
        "content": hydrated.content or content,
    }
