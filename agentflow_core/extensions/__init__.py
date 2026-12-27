"""Public API for AgentFlow extension authors.

Host code imports loaders, registries, and resolvers from their defining modules.

This facade resolves each public name from its defining module on first access (PEP 562), so importing
``framework.extensions`` or one of its submodules does not load every contribution contract, integration
registry, and runtime service at once. That eager load used to put the package on most of the framework's
import-time cycles.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentflow_core.agents.delegation_events import bind_current_delegation_event_target
    from agentflow_core.budget.contributions import (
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
        register_scoped_cache_coverage,
    )
    from agentflow_core.evals.environments import (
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
    )
    from agentflow_core.execution.delegation_event_contract import DelegatedExecutionTarget, DelegationEventConflict
    from agentflow_core.execution.runtime_session_tokens import RuntimeSessionError
    from agentflow_core.extension_settings import SettingsField, SettingsSection, register_settings_section
    from agentflow_core.extensions.contracts import (
        EXTENSION_API_VERSION,
        AgentFlowExtension,
        EvaluationQuestionSetContribution,
        ExtensionMigrationSet,
        InvalidExtensionError,
    )
    from agentflow_core.extensions.contributions import (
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
    from agentflow_core.extensions.eval_environment_registry import register_eval_environment
    from agentflow_core.extensions.request_profiles import (
        RequestUserProfile,
        RequestUserProfileProvider,
        register_request_user_profile_provider,
    )
    from agentflow_core.extensions.runtime_session_service import (
        MachineRuntimeSessionRequest,
        RuntimeSessionResult,
        issue_machine_runtime_session,
    )
    from agentflow_core.extensions.setup import AgentFlowAPI
    from agentflow_core.extensions.workflow_events import (
        DuplicateWorkflowEventProviderError,
        WorkflowEventProvider,
        WorkflowEventProviderError,
        WorkflowEventProviderUnavailableError,
        register_workflow_event_provider,
    )
    from agentflow_core.integration_subject import SharedIntegrationSubject
    from agentflow_core.integrations.manifests import (
        register_integration_manifest,
        register_integration_manifest_bindings,
    )
    from agentflow_core.integrations.native_provisioners import (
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
    from agentflow_core.integrations.probes import ProbeResult, register_integration_probe
    from agentflow_core.integrations.shared_provider import (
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
        parse_shared_integration_grant_result,
        register_shared_integration_provider,
    )
    from agentflow_core.plugins.contracts import (
        AdminAuthProvider,
        AuthPrincipal,
        AuthProvider,
        ConversationScopePolicy,
        MachineTokenMatcher,
        PersonalScopePolicy,
        PluginProviderUnavailableError,
        RuntimeAuthProvider,
        ScopeDirectoryError,
        ScopeDirectoryLoadingError,
        ScopeDirectoryProvider,
        ScopeOption,
        ScopePath,
        ScopeRef,
        ScopeResolver,
        ScopeWriteRequest,
        TenantAccess,
        TenantDirectoryProvider,
        TenantMapping,
        TenantMappingProvider,
        TransactionalScopeWriteValidator,
        ValidatedScopePathResolver,
    )
    from agentflow_core.plugins.registry import (
        DuplicatePluginProviderError,
        InvalidPluginProviderError,
        PluginRegistryError,
        register_admin_auth_provider,
        register_machine_auth_provider,
        register_runtime_auth_provider,
        register_scope_directory_provider,
        register_scope_resolver,
        register_tenant_mapping_provider,
    )
    from agentflow_core.plugins.scope_levels import ScopeLevel
    from agentflow_core.plugins.scope_management import (
        ManagedScope,
        ScopeCreate,
        ScopeGrantChange,
        ScopeGrantList,
        ScopeGrantQuery,
        ScopeGrantTarget,
        ScopeManagement,
        ScopeManagementConflict,
        ScopeManagementDenied,
        ScopeRename,
    )
    from agentflow_core.provider_catalog.integrations import (
        IntegrationAgentBinding,
        IntegrationField,
        IntegrationManifest,
        IntegrationProbeBinding,
        IntegrationToolBinding,
    )
    from agentflow_core.scoping.extension_settings import read_settings
    from agentflow_core.security.public_fetch_policy import PublicFetchPolicyError, register_public_fetch_policy
    from agentflow_core.utils.principal_ref import PrincipalRef

__all__ = [
    # Extension descriptor
    "EXTENSION_API_VERSION",
    "AgentFlowAPI",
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
    "SettingsField",
    "SettingsSection",
    "register_settings_section",
    "read_settings",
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
    # Authentication, scope directory and resolution, and tenant mapping providers
    "AdminAuthProvider",
    "AuthPrincipal",
    "AuthProvider",
    "DuplicatePluginProviderError",
    "InvalidPluginProviderError",
    "MachineTokenMatcher",
    "PluginProviderUnavailableError",
    "PluginRegistryError",
    "RuntimeAuthProvider",
    "ScopeDirectoryError",
    "ScopeDirectoryLoadingError",
    "ScopeDirectoryProvider",
    "ScopeLevel",
    "ScopeCreate",
    "ScopeRename",
    "ManagedScope",
    "ScopeGrantTarget",
    "ScopeGrantQuery",
    "ScopeGrantList",
    "ScopeGrantChange",
    "ScopeManagementConflict",
    "ScopeManagementDenied",
    "ScopeManagement",
    "ScopeOption",
    "ScopePath",
    "ScopeRef",
    "ConversationScopePolicy",
    "PersonalScopePolicy",
    "ScopeResolver",
    "ScopeWriteRequest",
    "TenantAccess",
    "TenantDirectoryProvider",
    "TenantMapping",
    "TenantMappingProvider",
    "TransactionalScopeWriteValidator",
    "ValidatedScopePathResolver",
    "register_admin_auth_provider",
    "register_machine_auth_provider",
    "register_runtime_auth_provider",
    "register_scope_directory_provider",
    "register_scope_resolver",
    "register_tenant_mapping_provider",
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
    "register_scoped_cache_coverage",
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
    "WorkflowEventProvider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderUnavailableError",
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

_EXPORT_MODULES: dict[str, str] = {
    "AgentFlowAPI": "agentflow_core.extensions.setup",
    **dict.fromkeys(
        [
            "ScopeCreate",
            "ScopeRename",
            "ManagedScope",
            "ScopeGrantTarget",
            "ScopeGrantQuery",
            "ScopeGrantList",
            "ScopeGrantChange",
            "ScopeManagementConflict",
            "ScopeManagementDenied",
            "ScopeManagement",
        ],
        "agentflow_core.plugins.scope_management",
    ),
    "ScopeLevel": "agentflow_core.plugins.scope_levels",
    **dict.fromkeys(
        ["SettingsField", "SettingsSection", "register_settings_section"], "agentflow_core.extension_settings"
    ),
    "read_settings": "agentflow_core.scoping.extension_settings",
    **dict.fromkeys(["RuntimeSessionError"], "agentflow_core.execution.runtime_session_tokens"),
    **dict.fromkeys(
        [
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
            "register_scoped_cache_coverage",
        ],
        "agentflow_core.budget.contributions",
    ),
    **dict.fromkeys(
        [
            "AgentFlowExtension",
            "EXTENSION_API_VERSION",
            "EvaluationQuestionSetContribution",
            "ExtensionMigrationSet",
            "InvalidExtensionError",
        ],
        "agentflow_core.extensions.contracts",
    ),
    **dict.fromkeys(
        [
            "ExtensionApiRouterMount",
            "ExtensionContributionError",
            "ExtensionModelPricingSource",
            "ExtensionReadinessCheck",
            "ExtensionScheduledJobHandler",
            "ExtensionShutdownHook",
            "register_agent_artifact_defaults",
            "register_agent_relationship_defaults",
            "register_agent_tool_defaults",
            "register_api_router",
            "register_catalog_exposure_policy",
            "register_client",
            "register_platform_model_policy",
            "register_readiness_check",
            "register_resource_policy",
            "register_scheduled_job",
            "register_shutdown_hook",
            "register_streaming_tags",
            "register_tool_runtime_policy",
        ],
        "agentflow_core.extensions.contributions",
    ),
    **dict.fromkeys(
        ["DelegatedExecutionTarget", "DelegationEventConflict"], "agentflow_core.execution.delegation_event_contract"
    ),
    **dict.fromkeys(
        [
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
        ],
        "agentflow_core.evals.environments",
    ),
    "SharedIntegrationSubject": "agentflow_core.integration_subject",
    **dict.fromkeys(["register_eval_environment"], "agentflow_core.extensions.eval_environment_registry"),
    **dict.fromkeys(
        ["RequestUserProfile", "RequestUserProfileProvider", "register_request_user_profile_provider"],
        "agentflow_core.extensions.request_profiles",
    ),
    **dict.fromkeys(
        [
            "DuplicateWorkflowEventProviderError",
            "WorkflowEventProvider",
            "WorkflowEventProviderError",
            "WorkflowEventProviderUnavailableError",
            "register_workflow_event_provider",
        ],
        "agentflow_core.extensions.workflow_events",
    ),
    **dict.fromkeys(["PrincipalRef"], "agentflow_core.utils.principal_ref"),
    **dict.fromkeys(
        [
            "IntegrationAgentBinding",
            "IntegrationField",
            "IntegrationManifest",
            "IntegrationProbeBinding",
            "IntegrationToolBinding",
        ],
        "agentflow_core.provider_catalog.integrations",
    ),
    **dict.fromkeys(
        [
            "register_integration_manifest",
            "register_integration_manifest_bindings",
        ],
        "agentflow_core.integrations.manifests",
    ),
    **dict.fromkeys(
        [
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
        ],
        "agentflow_core.integrations.native_provisioners",
    ),
    **dict.fromkeys(["ProbeResult", "register_integration_probe"], "agentflow_core.integrations.probes"),
    **dict.fromkeys(
        [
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
            "parse_shared_integration_grant_result",
            "register_shared_integration_provider",
        ],
        "agentflow_core.integrations.shared_provider",
    ),
    **dict.fromkeys(
        [
            "AdminAuthProvider",
            "AuthPrincipal",
            "AuthProvider",
            "MachineTokenMatcher",
            "PluginProviderUnavailableError",
            "RuntimeAuthProvider",
            "ScopeDirectoryError",
            "ScopeDirectoryLoadingError",
            "ScopeDirectoryProvider",
            "ScopeOption",
            "ScopePath",
            "ScopeRef",
            "ConversationScopePolicy",
            "PersonalScopePolicy",
            "ScopeResolver",
            "ScopeWriteRequest",
            "TenantAccess",
            "TenantDirectoryProvider",
            "TenantMapping",
            "TenantMappingProvider",
            "TransactionalScopeWriteValidator",
            "ValidatedScopePathResolver",
        ],
        "agentflow_core.plugins.contracts",
    ),
    **dict.fromkeys(
        [
            "DuplicatePluginProviderError",
            "InvalidPluginProviderError",
            "PluginRegistryError",
            "register_admin_auth_provider",
            "register_machine_auth_provider",
            "register_runtime_auth_provider",
            "register_scope_directory_provider",
            "register_scope_resolver",
            "register_tenant_mapping_provider",
        ],
        "agentflow_core.plugins.registry",
    ),
    **dict.fromkeys(
        ["PublicFetchPolicyError", "register_public_fetch_policy"], "agentflow_core.security.public_fetch_policy"
    ),
    **dict.fromkeys(["bind_current_delegation_event_target"], "agentflow_core.agents.delegation_events"),
    **dict.fromkeys(
        ["MachineRuntimeSessionRequest", "RuntimeSessionResult", "issue_machine_runtime_session"],
        "agentflow_core.extensions.runtime_session_service",
    ),
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
