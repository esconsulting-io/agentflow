"""Requester-scoped integration availability and credentials for trusted installation code."""

from agentflow_core.connections.workspace_keys import resolve_external_api_key
from agentflow_core.integrations.availability import register_integration_availability_resolver
from agentflow_core.integrations.availability_cache import resolve_request_cached_integration_availability
from agentflow_core.integrations.dependency_metadata import (
    ToolIntegrationDependency,
    ToolIntegrationDependencyAvailability,
)
from agentflow_core.integrations.probes import get_registered_integration_probe
from agentflow_core.integrations.shared_grants import SharedIntegrationGrant, resolve_shared_integration_grant
from agentflow_core.integrations.shared_provider import (
    require_shared_integration_provider,
    validate_shared_integration_grant_result,
)
from agentflow_core.provider_catalog.availability_types import IntegrationAvailability
from agentflow_core.provider_catalog.grant_requirements import register_shared_integration_requirement
from agentflow_core.provider_catalog.integrations import get_integration_manifest, is_integration_provider_id

__all__ = [
    "IntegrationAvailability",
    "SharedIntegrationGrant",
    "ToolIntegrationDependency",
    "ToolIntegrationDependencyAvailability",
    "get_integration_manifest",
    "get_registered_integration_probe",
    "is_integration_provider_id",
    "register_integration_availability_resolver",
    "resolve_external_api_key",
    "resolve_request_cached_integration_availability",
    "register_shared_integration_requirement",
    "require_shared_integration_provider",
    "resolve_shared_integration_grant",
    "validate_shared_integration_grant_result",
]
