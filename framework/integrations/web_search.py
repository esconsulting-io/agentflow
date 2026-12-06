"""Web search provider ids and the per-tenant provider selection rule."""

from __future__ import annotations

from typing import Literal

from config.settings import WEB_SEARCH_PROVIDER
from framework.integrations.manifests import INTEGRATION_SPECS, integration_providers_for_capability

WEB_SEARCH_CAPABILITY = "web_search"

WebSearchUnresolvedCase = Literal[
    "selected_unconfigured",
    "platform_default_invalid",
    "platform_default_unconfigured",
    "none_configured",
    "several_configured",
]


class WebSearchProviderUnresolved(Exception):
    """No single web search provider can serve the tenant.

    ``case`` names which selection rule failed; ``integration_id`` is the named provider missing its key, or ``None``
    when the fix is choosing or configuring any web search integration.
    """

    def __init__(self, case: WebSearchUnresolvedCase, message: str, *, integration_id: str | None = None) -> None:
        super().__init__(message)
        self.case = case
        self.integration_id = integration_id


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


async def resolve_web_search_provider(selected: str | None, *, tenant_id: str | None) -> str:
    """The provider the tenant searches with.

    In order: the tenant's selection; else its only provider with a tenant key; else the deployment default
    ``WEB_SEARCH_PROVIDER``; else the only provider with a platform key. A named provider without a resolvable key is
    an error, never a switch to another provider.
    """
    # Imported here: tenant_config_service imports this module for validation, and availability's import graph
    # reaches tenant_config_service.
    from framework.integrations.availability import (  # noqa: PLC0415  # LAYER-1: cycle via framework.integrations.availability
        get_integration_availability,
    )

    if selected is not None:
        if not (await get_integration_availability(selected, tenant_id=tenant_id)).configured:
            raise WebSearchProviderUnresolved(
                "selected_unconfigured",
                f"{_display_name(selected)} is this tenant's selected web search provider but has no key - an admin "
                "can add its key in Integrations settings.",
                integration_id=selected,
            )
        return selected

    availability = {
        provider_id: await get_integration_availability(provider_id, tenant_id=tenant_id)
        for provider_id in web_search_provider_ids()
    }
    tenant_keyed = [provider_id for provider_id, state in availability.items() if state.source == "tenant"]
    if len(tenant_keyed) == 1:
        return tenant_keyed[0]
    if tenant_keyed:
        raise WebSearchProviderUnresolved(
            "several_configured",
            f"Several web search providers have keys in this tenant ({_display_names(tenant_keyed)}) - an admin must "
            "choose the tenant's web search provider.",
        )

    default = WEB_SEARCH_PROVIDER
    if default is not None:
        if default not in availability:
            raise WebSearchProviderUnresolved(
                "platform_default_invalid",
                f"This deployment's WEB_SEARCH_PROVIDER is {default!r}, which is not a web search integration "
                f"({', '.join(sorted(availability))}) - the operator must correct it.",
            )
        if not availability[default].configured:
            raise WebSearchProviderUnresolved(
                "platform_default_unconfigured",
                f"{_display_name(default)} is this deployment's default web search provider but the deployment has "
                "no key for it - an admin can add its key in Integrations settings.",
                integration_id=default,
            )
        return default

    platform_keyed = [provider_id for provider_id, state in availability.items() if state.configured]
    if not platform_keyed:
        raise WebSearchProviderUnresolved(
            "none_configured",
            "No web search provider key is configured for this tenant - an admin can add one in Integrations settings.",
        )
    if len(platform_keyed) > 1:
        raise WebSearchProviderUnresolved(
            "several_configured",
            f"This deployment supplies keys for several web search providers ({_display_names(platform_keyed)}) - "
            "an admin must choose the tenant's web search provider, or the operator must set WEB_SEARCH_PROVIDER.",
        )
    return platform_keyed[0]


def _display_name(provider_id: str) -> str:
    return INTEGRATION_SPECS[provider_id].display_name


def _display_names(provider_ids: list[str]) -> str:
    return ", ".join(_display_name(provider_id) for provider_id in provider_ids)


__all__ = [
    "WEB_SEARCH_CAPABILITY",
    "WebSearchProviderUnresolved",
    "WebSearchUnresolvedCase",
    "resolve_web_search_provider",
    "validate_web_search_provider",
    "web_search_provider_ids",
]
