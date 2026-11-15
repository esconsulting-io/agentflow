"""Public contracts for replaceable AgentFlow providers.

Extension authors import from here. Host code reads the provider registry
from ``framework.plugins.registry``.
"""

from framework.plugins.contracts import (
    AdminAuthProvider,
    AuthPrincipal,
    AuthProvider,
    PluginProviderUnavailableError,
    PrincipalType,
    ResourceDecisionStrategy,
    RuntimeAuthProvider,
    ScopeDirectoryError,
    ScopeDirectoryLoadingError,
    ScopeDirectoryProvider,
    ScopeOption,
    ScopePath,
    ScopeRef,
    ScopeResolver,
    ScopeWriteRequest,
    TenantMapping,
    TenantMappingProvider,
    TransactionalScopeWriteValidator,
    ValidatedScopePathResolver,
)
from framework.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    DuplicatePluginProviderError,
    InvalidPluginProviderError,
    PluginRegistryError,
    register_admin_auth_provider,
    register_runtime_auth_provider,
    register_scope_directory_provider,
    register_scope_resolver,
    register_tenant_mapping_provider,
)

__all__ = [
    "DEFAULT_PROVIDER_ID",
    "AdminAuthProvider",
    "AuthPrincipal",
    "AuthProvider",
    "DuplicatePluginProviderError",
    "InvalidPluginProviderError",
    "PluginProviderUnavailableError",
    "PluginRegistryError",
    "PrincipalType",
    "ResourceDecisionStrategy",
    "RuntimeAuthProvider",
    "ScopeDirectoryError",
    "ScopeDirectoryLoadingError",
    "ScopeDirectoryProvider",
    "ScopeOption",
    "ScopePath",
    "ScopeRef",
    "ScopeResolver",
    "ScopeWriteRequest",
    "TenantMapping",
    "TenantMappingProvider",
    "TransactionalScopeWriteValidator",
    "ValidatedScopePathResolver",
    "register_admin_auth_provider",
    "register_runtime_auth_provider",
    "register_scope_directory_provider",
    "register_scope_resolver",
    "register_tenant_mapping_provider",
]
