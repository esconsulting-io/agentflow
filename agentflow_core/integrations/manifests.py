"""Register extension integrations and validate their bindings against the loaded agent catalog."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import replace

from agentflow_core.provider_catalog.integrations import (
    CONNECTION_PROVIDERS,
    EXTERNAL_API_KEY_PROVIDERS,
    INTEGRATION_KEY_LOCATIONS,
    INTEGRATION_MANIFESTS,
    ExternalApiKeyProvider,
    IntegrationAgentBinding,
    IntegrationManifest,
    IntegrationToolBinding,
    _validate_identifier,
    get_integration_manifest,
)

# Installed extensions also inspect this registry and look up providers by exact ID.
__all__ = [
    "INTEGRATION_MANIFESTS",
    "get_integration_manifest",
    "register_connection_provider",
    "register_integration_manifest",
    "register_integration_manifest_bindings",
    "validate_integration_manifest_agent_bindings",
]


def validate_integration_manifest_agent_bindings(
    registered_agent_names: Collection[str],
    *,
    manifests: Mapping[str, IntegrationManifest] | None = None,
) -> None:
    """Validate manifest-declared agent references against registered code agents."""
    registered = frozenset(registered_agent_names)
    if not registered:
        raise ValueError("Cannot validate integration manifest agent bindings without registered agents")

    manifest_registry = INTEGRATION_MANIFESTS if manifests is None else manifests
    for manifest in manifest_registry.values():
        for binding in manifest.agent_bindings:
            _validate_registered_manifest_agent(
                provider_id=manifest.provider_id,
                field_name="agent_name",
                agent_name=binding.agent_name,
                registered_agent_names=registered,
            )
            if binding.parent_agent_name is not None:
                _validate_registered_manifest_agent(
                    provider_id=manifest.provider_id,
                    field_name="parent_agent_name",
                    agent_name=binding.parent_agent_name,
                    registered_agent_names=registered,
                )
        for binding in manifest.tool_bindings:
            if binding.agent_name is not None:
                _validate_registered_manifest_agent(
                    provider_id=manifest.provider_id,
                    field_name="tool_bindings.agent_name",
                    agent_name=binding.agent_name,
                    registered_agent_names=registered,
                )


def _validate_registered_manifest_agent(
    *,
    provider_id: str,
    field_name: str,
    agent_name: str,
    registered_agent_names: Collection[str],
) -> None:
    if agent_name not in registered_agent_names:
        supported = ", ".join(sorted(registered_agent_names))
        raise ValueError(
            f"Integration manifest {provider_id!r} references unknown {field_name} {agent_name!r}. "
            f"Registered agents: {supported}"
        )


def register_integration_manifest(manifest: IntegrationManifest) -> None:
    """Register one customer integration without replacing an existing provider."""
    if not isinstance(manifest, IntegrationManifest):
        raise TypeError("manifest must be an IntegrationManifest")
    if manifest.credential_mode == "connection":
        raise ValueError(f"Connection manifest {manifest.provider_id!r} registers with register_connection_provider")
    if manifest.provider_id in INTEGRATION_MANIFESTS or manifest.provider_id in CONNECTION_PROVIDERS:
        raise ValueError(f"Integration manifest {manifest.provider_id!r} is already registered")

    duplicate_key_ids = sorted(field.key_id for field in manifest.fields if field.key_id in INTEGRATION_KEY_LOCATIONS)
    if duplicate_key_ids:
        raise ValueError(
            f"Integration manifest {manifest.provider_id!r} reuses registered key ids: {duplicate_key_ids}"
        )

    INTEGRATION_MANIFESTS[manifest.provider_id] = manifest
    if not manifest.uses_external_api_keys:
        return
    for field in manifest.fields:
        EXTERNAL_API_KEY_PROVIDERS[field.key_id] = ExternalApiKeyProvider(
            id=field.key_id,
            display_name=field.display_name,
            env_vars=field.env_vars,
            category=manifest.category,
            description=field.description,
        )
        INTEGRATION_KEY_LOCATIONS[field.key_id] = (manifest.provider_id, field.field_id)


def register_connection_provider(manifest: IntegrationManifest) -> None:
    """Register a connection provider manifest without replacing an existing provider."""
    if not isinstance(manifest, IntegrationManifest) or manifest.connection is None:
        raise TypeError("connection providers are IntegrationManifest values with a connection section")
    if manifest.provider_id in CONNECTION_PROVIDERS or manifest.provider_id in INTEGRATION_MANIFESTS:
        raise ValueError(f"Integration manifest {manifest.provider_id!r} is already registered")
    CONNECTION_PROVIDERS[manifest.provider_id] = manifest


def register_integration_manifest_bindings(
    provider_id: str,
    *,
    tool_bindings: tuple[IntegrationToolBinding, ...] = (),
    agent_bindings: tuple[IntegrationAgentBinding, ...] = (),
) -> None:
    """Add extension-owned catalog bindings to an existing integration manifest."""
    _validate_identifier("provider_id", provider_id)
    if not isinstance(tool_bindings, tuple) or not all(
        isinstance(binding, IntegrationToolBinding) for binding in tool_bindings
    ):
        raise TypeError("tool_bindings must be a tuple of IntegrationToolBinding values")
    if not isinstance(agent_bindings, tuple) or not all(
        isinstance(binding, IntegrationAgentBinding) for binding in agent_bindings
    ):
        raise TypeError("agent_bindings must be a tuple of IntegrationAgentBinding values")
    if not tool_bindings and not agent_bindings:
        raise ValueError("at least one integration tool or agent binding is required")

    manifest = INTEGRATION_MANIFESTS.get(provider_id)
    if manifest is None:
        raise ValueError(f"Cannot add bindings to unregistered integration manifest {provider_id!r}")

    existing_tool_names = {binding.tool_name for binding in manifest.tool_bindings}
    requested_tool_names = [binding.tool_name for binding in tool_bindings]
    duplicate_tool_names = sorted(
        existing_tool_names.intersection(requested_tool_names)
        | {name for name, count in Counter(requested_tool_names).items() if count > 1}
    )
    if duplicate_tool_names:
        raise ValueError(f"Integration manifest {provider_id!r} has duplicate tool bindings: {duplicate_tool_names}")

    existing_agent_edges = {
        (binding.agent_name, binding.binding_type, binding.parent_agent_name) for binding in manifest.agent_bindings
    }
    requested_agent_edges = [
        (binding.agent_name, binding.binding_type, binding.parent_agent_name) for binding in agent_bindings
    ]
    duplicate_agent_edges = sorted(
        existing_agent_edges.intersection(requested_agent_edges)
        | {edge for edge, count in Counter(requested_agent_edges).items() if count > 1}
    )
    if duplicate_agent_edges:
        raise ValueError(f"Integration manifest {provider_id!r} has duplicate agent bindings: {duplicate_agent_edges}")

    INTEGRATION_MANIFESTS[provider_id] = replace(
        manifest,
        tool_bindings=(*manifest.tool_bindings, *tool_bindings),
        agent_bindings=(*manifest.agent_bindings, *agent_bindings),
    )
