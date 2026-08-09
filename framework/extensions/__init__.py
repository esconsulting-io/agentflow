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
from framework.extensions.request_profiles import (
    RequestUserProfile,
    RequestUserProfileProvider,
    register_request_user_profile_provider,
)
from framework.extensions.workflow_events import (
    DuplicateWorkflowEventProviderError,
    GoalWorkflowPrimitiveType,
    WorkflowEventProvider,
    WorkflowEventProviderError,
    WorkflowEventProviderUnavailableError,
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    register_workflow_event_provider,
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
    "DuplicateWorkflowEventProviderError",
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
    "GoalWorkflowPrimitiveType",
    "RequestUserProfile",
    "RequestUserProfileProvider",
    "WorkflowEventProvider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderUnavailableError",
    "WorkflowEventWaitCancellation",
    "WorkflowEventWaitHandle",
    "WorkflowEventWaitRequest",
    "extension_registry",
    "load_configured_extensions",
    "load_extensions",
    "register_agent_tool_defaults",
    "register_extension_api_router",
    "register_extension_readiness_check",
    "register_new_agent_skill_defaults",
    "register_new_agent_tool_recommendations",
    "register_request_user_profile_provider",
    "register_integration_manifest",
    "register_integration_probe",
    "register_workflow_event_provider",
]
