"""Deprecated import path for AgentFlow bearer-token authentication; removed in ES-1136.

The implementation moved to the provider-neutral ``app.middleware.auth`` package. This module keeps every name it
used to make public importable for external extensions during the deprecation window, and warns once on import.

Extensions import ``get_current_principal``, ``get_current_user``, ``security`` and ``AuthenticatedPrincipal`` from
``app.extension_api``. Core code imports from the ``app.middleware.auth`` module that defines each name.
"""

from __future__ import annotations

import warnings

from agentflow_core.app.middleware.auth.claims import CLAIM_KEY_PREFIX, parse_special_keys
from agentflow_core.app.middleware.auth.dependencies import (
    cached_rate_limit_subject,
    get_current_principal,
    get_current_user,
    get_optional_user,
    is_delegated_principal,
    security,
    verified_tenant_from_token,
)
from agentflow_core.app.middleware.auth.headers import (
    TENANT_HEADER,
    USER_ID_HEADER,
    IdentityHeader,
    IdentityHeaderValue,
    read_identity_header,
    selected_scope_from_headers,
)
from agentflow_core.app.middleware.auth.principals import AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE, build_user_principal
from agentflow_core.app.middleware.auth.routing import TokenKind, verify_token_for_request
from agentflow_core.app.middleware.auth.runtime_session import load_runtime_snapshot
from agentflow_core.app.middleware.auth.trust import Auth0TrustEntry, AuthServiceTrustConfig
from agentflow_core.app.middleware.auth.verifiers import (
    MACHINE_TOKEN_CLASSIFICATION_DETAIL,
    MACHINE_TOKEN_ON_USER_PATH_DETAIL,
)
from agentflow_core.config.settings import (
    AUTH0_CLAIM_KEY,
    AUTH0_CLAIM_NAMESPACE,
    AUTH0_LEGACY_CLAIM_KEY,
    AUTH0_LEGACY_CLAIM_NAMESPACES,
    settings,
)
from agentflow_core.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor
from agentflow_core.plugins.contracts import AuthPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef

__all__ = [
    "AUTH0_CLAIM_KEY",
    "AUTH0_CLAIM_NAMESPACE",
    "AUTH0_KEY_PREFIX",
    "AUTH0_LEGACY_CLAIM_KEY",
    "AUTH0_LEGACY_CLAIM_NAMESPACES",
    "AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE",
    "MACHINE_TOKEN_CLASSIFICATION_DETAIL",
    "MACHINE_TOKEN_ON_USER_PATH_DETAIL",
    "RUNTIME_SESSION_TOKEN_USE",
    "TENANT_HEADER",
    "USER_ID_HEADER",
    "Auth0TrustEntry",
    "AuthPrincipal",
    "AuthServiceTrustConfig",
    "AuthenticatedPrincipal",
    "DelegatedActor",
    "IdentityHeader",
    "IdentityHeaderValue",
    "PrincipalRef",
    "TokenKind",
    "build_user_principal",
    "cached_rate_limit_subject",
    "get_current_principal",
    "get_current_user",
    "get_optional_user",
    "is_delegated_principal",
    "load_runtime_snapshot",
    "parse_special_keys",
    "read_identity_header",
    "security",
    "selected_scope_from_headers",
    "settings",
    "verified_tenant_from_token",
    "verify_token_for_request",
]

AUTH0_KEY_PREFIX = CLAIM_KEY_PREFIX

warnings.warn(
    "app.middleware.auth0_middleware is deprecated and will be removed: extensions import get_current_principal, "
    "get_current_user, security and AuthenticatedPrincipal from app.extension_api.",
    DeprecationWarning,
    stacklevel=2,
)
