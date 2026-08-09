"""Public AgentFlow extension composition contract."""

from framework.extensions.contracts import EXTENSION_API_VERSION, AgentFlowExtension, InvalidExtensionError
from framework.extensions.contributions import (
    ExtensionApiRouterContribution,
    ExtensionApiRouterMount,
    ExtensionContributionError,
    ExtensionReadinessCheck,
    ExtensionReadinessError,
    register_agent_tool_defaults,
    register_extension_api_router,
    register_extension_readiness_check,
    register_new_agent_skill_defaults,
    register_new_agent_tool_recommendations,
)
from framework.extensions.loader import (
    ExtensionLoadError,
    ExtensionLoadResult,
    load_configured_extensions,
    load_extensions,
)
from framework.extensions.registry import (
    DuplicateExtensionError,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
)
from framework.integrations.manifests import (
    IntegrationAgentBinding,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    IntegrationToolBinding,
    register_integration_manifest,
)
from framework.integrations.probes import ProbeResult, register_integration_probe

__all__ = [
    "EXTENSION_API_VERSION",
    "AgentFlowExtension",
    "DuplicateExtensionError",
    "ExtensionApiRouterContribution",
    "ExtensionApiRouterMount",
    "ExtensionContributionError",
    "ExtensionLoadError",
    "ExtensionLoadResult",
    "ExtensionReadinessCheck",
    "ExtensionReadinessError",
    "ExtensionRegistry",
    "IntegrationAgentBinding",
    "IntegrationField",
    "IntegrationManifest",
    "IntegrationProbeBinding",
    "IntegrationToolBinding",
    "InvalidExtensionError",
    "LoadedExtension",
    "ProbeResult",
    "extension_registry",
    "load_configured_extensions",
    "load_extensions",
    "register_agent_tool_defaults",
    "register_extension_api_router",
    "register_extension_readiness_check",
    "register_new_agent_skill_defaults",
    "register_new_agent_tool_recommendations",
    "register_integration_manifest",
    "register_integration_probe",
]
