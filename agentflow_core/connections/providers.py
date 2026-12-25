"""Bundled connection providers under ``agentflow_core/bundled/connection_providers/<provider_id>/``.

Each provider is a package with two modules:

* ``provider.py`` defines ``PROVIDER``, the provider's ``IntegrationManifest`` (``credential_mode="connection"``).
  Its ``tool_bindings`` name the agents that receive the provider's tools by default.
* ``tools.py`` defines the provider's ``@tool(requires=[Connection(<provider_id>, ...)])`` functions.

``AGENTFLOW_CONNECTION_PROVIDERS`` names the providers a deployment offers. ``load_enabled_connection_providers``
runs before tool discovery: for every enabled provider it requires the platform OAuth client settings and public
settings the manifest names, registers the manifest, and imports its tools. A provider that is not enabled has no
manifest, no tools, and no default assignments.
Copy ``agentflow_core/bundled/connection_providers/_template/`` to add one.
"""

from __future__ import annotations

import importlib
import pkgutil

from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import AGENTFLOW_CONNECTION_PROVIDERS
from agentflow_core.provider_catalog.integrations import IntegrationManifest

BUNDLED_CONNECTION_PROVIDERS_PACKAGE = "agentflow_core.bundled.connection_providers"


class ConnectionProviderConfigurationError(RuntimeError):
    """An enabled connection provider is unknown, malformed, or missing an operator setting."""


def bundled_connection_provider_ids() -> tuple[str, ...]:
    """Provider ids of the bundled provider packages, skipping ``_``-prefixed templates."""
    package = importlib.import_module(BUNDLED_CONNECTION_PROVIDERS_PACKAGE)
    return tuple(
        sorted(
            name for _, name, is_pkg in pkgutil.iter_modules(package.__path__) if is_pkg and not name.startswith("_")
        )
    )


def bundled_connection_provider(provider_id: str) -> IntegrationManifest:
    """The manifest a bundled provider package defines, without registering it."""
    if provider_id not in bundled_connection_provider_ids():
        bundled = ", ".join(bundled_connection_provider_ids()) or "none"
        raise ConnectionProviderConfigurationError(
            f"AGENTFLOW_CONNECTION_PROVIDERS names an unknown connection provider; bundled providers: {bundled}"
        )
    module = importlib.import_module(f"{BUNDLED_CONNECTION_PROVIDERS_PACKAGE}.{provider_id}.provider")
    manifest = getattr(module, "PROVIDER", None)
    if not isinstance(manifest, IntegrationManifest) or manifest.connection is None:
        raise ConnectionProviderConfigurationError(
            f"connection_providers/{provider_id}/provider.py must define PROVIDER as a connection manifest"
        )
    if manifest.provider_id != provider_id:
        raise ConnectionProviderConfigurationError(
            f"connection_providers/{provider_id}/ defines provider {manifest.provider_id!r}; the folder name and "
            "provider_id must match"
        )
    return manifest


def connection_provider_setting_names(manifest: IntegrationManifest) -> tuple[str, ...]:
    """Every environment variable an enabled provider requires: its OAuth client and its public settings."""
    spec = manifest.connection
    if spec is None:
        raise ValueError(f"Provider {manifest.provider_id!r} has no connection section")
    names = [spec.oauth.client_id_env]
    if spec.oauth.client_secret_env is not None:
        names.append(spec.oauth.client_secret_env)
    names.extend(setting.env for setting in spec.public_settings)
    return tuple(names)


def connection_provider_public_settings(manifest: IntegrationManifest) -> dict[str, str]:
    """The provider's public settings by name, for the app to drive provider UI such as the Google Picker."""
    spec = manifest.connection
    if spec is None:
        raise ValueError(f"Provider {manifest.provider_id!r} has no connection section")
    values: dict[str, str] = {}
    for setting in spec.public_settings:
        value = envvars.read_env(setting.env)
        if not value:
            raise ConnectionProviderConfigurationError(f"{setting.env} is not configured")
        values[setting.name] = value
    return values


def enabled_connection_provider_agent_tools() -> dict[str, frozenset[str]]:
    """Default tool assignments of the enabled providers, by agent name, from their manifests' tool bindings."""
    assignments: dict[str, set[str]] = {}
    for provider_id in AGENTFLOW_CONNECTION_PROVIDERS:
        for binding in bundled_connection_provider(provider_id).tool_bindings:
            if binding.agent_name is not None:
                assignments.setdefault(binding.agent_name, set()).add(binding.tool_name)
    return {agent_name: frozenset(tool_names) for agent_name, tool_names in assignments.items()}


__all__ = [
    "BUNDLED_CONNECTION_PROVIDERS_PACKAGE",
    "ConnectionProviderConfigurationError",
    "bundled_connection_provider",
    "bundled_connection_provider_ids",
    "connection_provider_public_settings",
    "connection_provider_setting_names",
    "enabled_connection_provider_agent_tools",
]
