"""Contracts for replaceable AgentFlow providers, as Core host code uses them.

Extension authors import these contracts and the ``register_*`` helpers from ``framework.extensions``, the public
extension root that ``python -m framework.extensions.check_imports`` accepts. Host code reads the provider registry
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
    TenantAccess,
    TenantDirectoryProvider,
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
from framework.plugins.scope_levels import ScopeLevel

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
    "ScopeLevel",
    "ScopeOption",
    "ScopePath",
    "ScopeRef",
    "ScopeResolver",
    "ScopeWriteRequest",
    "TenantAccess",
    "TenantDirectoryProvider",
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
