"""Manifest rules for tenant web search provider selection."""

from agentflow_core.provider_catalog.integrations import integration_providers_for_capability

WEB_SEARCH_CAPABILITY = "web_search"


def web_search_provider_ids() -> tuple[str, ...]:
    """Integration ids whose manifest declares the web search capability."""
    return integration_providers_for_capability(WEB_SEARCH_CAPABILITY)


def validate_web_search_provider(value: str | None) -> str | None:
    """Return ``value`` when it is ``None`` or a web search integration id; raise ``ValueError`` otherwise."""
    if value is None:
        return None
    provider_ids = web_search_provider_ids()
    if value not in provider_ids:
        raise ValueError(f"Unsupported web_search_provider {value!r}; valid values: {sorted(provider_ids)}")
    return value
