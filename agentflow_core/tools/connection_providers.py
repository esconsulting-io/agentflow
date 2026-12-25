"""Register enabled connection manifests and validate their tools during tool discovery."""

from __future__ import annotations

import importlib

from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import AGENTFLOW_CONNECTION_PROVIDERS
from agentflow_core.connections.providers import (
    BUNDLED_CONNECTION_PROVIDERS_PACKAGE,
    ConnectionProviderConfigurationError,
    bundled_connection_provider,
    connection_provider_setting_names,
)
from agentflow_core.integrations.manifests import register_connection_provider
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS, IntegrationManifest
from agentflow_core.tools.registry import tool_registry

logger = get_logger()


def _validate_tool_bindings(manifest: IntegrationManifest) -> None:

    for binding in manifest.tool_bindings:
        registered = tool_registry.get_tool(binding.tool_name)
        if registered is None:
            raise ConnectionProviderConfigurationError(
                f"Connection provider {manifest.provider_id!r} binds unknown tool {binding.tool_name!r}"
            )
        if manifest.provider_id not in {requirement.provider for requirement in registered.connection_requirements}:
            raise ConnectionProviderConfigurationError(
                f"Connection provider {manifest.provider_id!r} binds tool {binding.tool_name!r}, which does not "
                "require a connection to it"
            )


def load_connection_providers(provider_ids: tuple[str, ...]) -> None:
    """Register each named bundled provider and import its tools. Idempotent per provider."""
    for provider_id in provider_ids:
        manifest = bundled_connection_provider(provider_id)
        missing = [name for name in connection_provider_setting_names(manifest) if not envvars.read_env(name)]
        if missing:
            raise ConnectionProviderConfigurationError(
                f"Connection provider {provider_id!r} is enabled but not configured; set: {', '.join(missing)}"
            )
        registered = CONNECTION_PROVIDERS.get(provider_id)
        if registered is None:
            register_connection_provider(manifest)
        elif registered is not manifest:
            raise ConnectionProviderConfigurationError(f"Connection provider {provider_id!r} is already registered")
        importlib.import_module(f"{BUNDLED_CONNECTION_PROVIDERS_PACKAGE}.{provider_id}.tools")
        _validate_tool_bindings(manifest)
        logger.info(
            "Loaded connection provider",
            event="connections.provider_loaded",
            data={"provider_id": provider_id, "tools": [binding.tool_name for binding in manifest.tool_bindings]},
        )


def load_enabled_connection_providers() -> None:
    """Load the providers ``AGENTFLOW_CONNECTION_PROVIDERS`` enables."""
    load_connection_providers(AGENTFLOW_CONNECTION_PROVIDERS)
