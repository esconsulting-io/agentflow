"""Public API for AgentFlow extension authors.

Host code imports loaders, registries, and resolvers from their defining modules.
"""

from typing import TYPE_CHECKING, Any

from framework.execution.runtime_session_tokens import RuntimeSessionError
from framework.extensions.budget_context import (
    BudgetGuardrailIdentityContributor,
    BudgetPrimaryContextProvider,
    BudgetReportingEntitlement,
    BudgetReportingEntitlementProvider,
    BudgetReportingSubjectLabelProvider,
    ScopedBudgetDefinitionValidator,
    ScopedBudgetFundingDefinition,
    ScopedBudgetFundingResolver,
    register_budget_guardrail_identity_contributor,
    register_budget_policy_template_default,
    register_budget_primary_context_provider,
    register_budget_reporting_entitlement_provider,
    register_budget_reporting_subject_label_provider,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
)
from framework.extensions.contracts import (
    EXTENSION_API_VERSION,
    AgentFlowExtension,
    EvaluationQuestionSetContribution,
    ExtensionMigrationSet,
    InvalidExtensionError,
)
from framework.extensions.contributions import (
    ExtensionApiRouterMount,
    ExtensionContributionError,
    ExtensionModelPricingSource,
    ExtensionReadinessCheck,
    ExtensionScheduledJobHandler,
    ExtensionShutdownHook,
    register_agent_artifact_defaults,
    register_agent_relationship_defaults,
    register_agent_tool_defaults,
    register_api_router,
    register_catalog_exposure_policy,
    register_client,
    register_platform_model_policy,
    register_readiness_check,
    register_resource_policy,
    register_scheduled_job,
    register_shutdown_hook,
    register_streaming_tags,
    register_tool_runtime_policy,
)
from framework.extensions.delegation_events import DelegatedExecutionTarget, DelegationEventConflict
from framework.extensions.eval_environments import (
    EvalEnvironmentArgumentPhase,
    EvalEnvironmentArgumentRequest,
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentAttemptPreparer,
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentAttemptVerifier,
    EvalEnvironmentContribution,
    EvalEnvironmentDataset,
    EvalEnvironmentError,
    EvalEnvironmentInteractionHandler,
    EvalEnvironmentInteractionOutcome,
    EvalEnvironmentInteractionRequest,
    EvalEnvironmentJudgeAttemptPreparer,
    EvalEnvironmentJudgeAttemptRequest,
    EvalEnvironmentKeyResolver,
    EvalEnvironmentMetadataSubjectResolver,
    EvalEnvironmentReferenceGuidance,
    EvalEnvironmentReferenceGuidanceProvider,
    register_eval_environment,
)
from framework.extensions.request_profiles import (
    RequestUserProfile,
    RequestUserProfileProvider,
    register_request_user_profile_provider,
)
from framework.extensions.workflow_events import (
    DuplicateWorkflowEventProviderError,
    DurableWorkflowEventProvider,
    GoalWorkflowPrimitiveType,
    WorkflowEventProvider,
    WorkflowEventProviderError,
    WorkflowEventProviderUnavailableError,
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    durable_workflow_event_provider,
    register_workflow_event_provider,
)
from framework.identity.principal import PrincipalRef
from framework.integrations.manifests import (
    IntegrationAgentBinding,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    IntegrationToolBinding,
    register_integration_manifest,
    register_integration_manifest_bindings,
)
from framework.integrations.native_provisioners import (
    NativeAgentBindingState,
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationProvisioner,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    NativeProvisioningState,
    NativeProvisioningStateValue,
    NativeToolBindingState,
    register_native_integration_provisioner,
    require_native_integration_manifest,
)
from framework.integrations.probes import ProbeResult, register_integration_probe
from framework.integrations.shared_provider import (
    DuplicateSharedIntegrationProviderError,
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationCapabilityGrant,
    SharedIntegrationConsumer,
    SharedIntegrationGrant,
    SharedIntegrationGrantReason,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantRequirement,
    SharedIntegrationGrantResult,
    SharedIntegrationProvider,
    SharedIntegrationProviderUnavailableError,
    SharedIntegrationSubject,
    parse_shared_integration_grant_result,
    register_shared_integration_provider,
)
from framework.security.public_fetch_policy import PublicFetchPolicyError, register_public_fetch_policy

if TYPE_CHECKING:
    from framework.services.delegation_events import bind_current_delegation_event_target
    from framework.services.runtime_session_service import (
        MachineRuntimeSessionRequest,
        RuntimeSessionResult,
        issue_machine_runtime_session,
    )

__all__ = [
    # Extension descriptor
    "EXTENSION_API_VERSION",
    "AgentFlowExtension",
    "EvaluationQuestionSetContribution",
    "ExtensionMigrationSet",
    "InvalidExtensionError",
    # Agent, tool, artifact, and resource defaults
    "ExtensionContributionError",
    "register_agent_artifact_defaults",
    "register_agent_relationship_defaults",
    "register_agent_tool_defaults",
    "register_catalog_exposure_policy",
    "register_resource_policy",
    "register_tool_runtime_policy",
    # HTTP routers, clients, scheduled jobs, and process lifecycle
    "ExtensionApiRouterMount",
    "ExtensionReadinessCheck",
    "ExtensionScheduledJobHandler",
    "ExtensionShutdownHook",
    "register_api_router",
    "register_client",
    "register_readiness_check",
    "register_scheduled_job",
    "register_shutdown_hook",
    # Streaming
    "register_streaming_tags",
    # Models and pricing
    "ExtensionModelPricingSource",
    "register_platform_model_policy",
    # Public web fetches
    "PublicFetchPolicyError",
    "register_public_fetch_policy",
    # Budgets
    "BudgetGuardrailIdentityContributor",
    "BudgetPrimaryContextProvider",
    "BudgetReportingEntitlement",
    "BudgetReportingEntitlementProvider",
    "BudgetReportingSubjectLabelProvider",
    "ScopedBudgetDefinitionValidator",
    "ScopedBudgetFundingDefinition",
    "ScopedBudgetFundingResolver",
    "register_budget_guardrail_identity_contributor",
    "register_budget_policy_template_default",
    "register_budget_primary_context_provider",
    "register_budget_reporting_entitlement_provider",
    "register_budget_reporting_subject_label_provider",
    "register_scoped_budget_definition_validator",
    "register_scoped_budget_funding_resolver",
    # Evaluation environments
    "EvalEnvironmentArgumentPhase",
    "EvalEnvironmentArgumentRequest",
    "EvalEnvironmentAttemptPhase",
    "EvalEnvironmentAttemptPreparer",
    "EvalEnvironmentAttemptRequest",
    "EvalEnvironmentAttemptResources",
    "EvalEnvironmentAttemptVerifier",
    "EvalEnvironmentContribution",
    "EvalEnvironmentDataset",
    "EvalEnvironmentError",
    "EvalEnvironmentInteractionHandler",
    "EvalEnvironmentInteractionOutcome",
    "EvalEnvironmentInteractionRequest",
    "EvalEnvironmentJudgeAttemptPreparer",
    "EvalEnvironmentJudgeAttemptRequest",
    "EvalEnvironmentKeyResolver",
    "EvalEnvironmentMetadataSubjectResolver",
    "EvalEnvironmentReferenceGuidance",
    "EvalEnvironmentReferenceGuidanceProvider",
    "register_eval_environment",
    # Integrations
    "IntegrationAgentBinding",
    "IntegrationField",
    "IntegrationManifest",
    "IntegrationProbeBinding",
    "IntegrationToolBinding",
    "ProbeResult",
    "register_integration_manifest",
    "register_integration_manifest_bindings",
    "register_integration_probe",
    # Native integration provisioning
    "NativeAgentBindingState",
    "NativeIntegrationAvailability",
    "NativeIntegrationInstallResult",
    "NativeIntegrationProvisioner",
    "NativeIntegrationState",
    "NativeIntegrationTestResult",
    "NativeProvisioningState",
    "NativeProvisioningStateValue",
    "NativeToolBindingState",
    "register_native_integration_provisioner",
    "require_native_integration_manifest",
    # Shared integrations
    "DuplicateSharedIntegrationProviderError",
    "SharedIntegrationActionRequest",
    "SharedIntegrationActionResult",
    "SharedIntegrationCapabilityGrant",
    "SharedIntegrationConsumer",
    "SharedIntegrationGrant",
    "SharedIntegrationGrantReason",
    "SharedIntegrationGrantRequest",
    "SharedIntegrationGrantRequirement",
    "SharedIntegrationGrantResult",
    "SharedIntegrationProvider",
    "SharedIntegrationProviderUnavailableError",
    "SharedIntegrationSubject",
    "parse_shared_integration_grant_result",
    "register_shared_integration_provider",
    # Request user profiles
    "RequestUserProfile",
    "RequestUserProfileProvider",
    "register_request_user_profile_provider",
    # Workflow events
    "DuplicateWorkflowEventProviderError",
    "GoalWorkflowPrimitiveType",
    "WorkflowEventProvider",
    "DurableWorkflowEventProvider",
    "durable_workflow_event_provider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderUnavailableError",
    "WorkflowEventWaitCancellation",
    "WorkflowEventWaitHandle",
    "WorkflowEventWaitRequest",
    "register_workflow_event_provider",
    # Delegated executions
    "DelegatedExecutionTarget",
    "DelegationEventConflict",
    "bind_current_delegation_event_target",
    # Machine runtime sessions
    "MachineRuntimeSessionRequest",
    "PrincipalRef",
    "RuntimeSessionError",
    "RuntimeSessionResult",
    "issue_machine_runtime_session",
]


def __getattr__(name: str) -> Any:
    if name == "bind_current_delegation_event_target":
        from framework.services.delegation_events import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.delegation_events
            bind_current_delegation_event_target,
        )

        return bind_current_delegation_event_target
    # Runtime issuance depends on services which themselves use extension registries.
    # Load this facade only when requested to avoid initializing runtime infrastructure
    # while the extension contribution contracts are being imported.
    if name in {
        "MachineRuntimeSessionRequest",
        "RuntimeSessionResult",
        "issue_machine_runtime_session",
    }:
        from framework.services import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.runtime_session_service
            runtime_session_service,
        )

        return getattr(runtime_session_service, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
