"""Bind the disposable Keycloak realm to the Northwind example for the browser smoke."""

import os

from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials

from agentflow_core.extensions import AgentFlowExtension, AuthPrincipal, register_runtime_auth_provider
from examples.northwind_extension.northwind_extension import extension as northwind


class KeycloakSignIn:
    async def authenticate(self, *, token: str | None, **kwargs) -> AuthPrincipal | None:
        from agentflow_core.app.middleware.auth import get_current_user
        from agentflow_core.identity.authorization import principal_is_signed_in_member
        from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal

        if not token:
            return None
        # Verify just the credential. Selection headers are not identity claims.
        request = Request({"type": "http", "method": "POST", "path": "/api/v1/auth/runtime/exchange", "headers": []})
        user = await get_current_user(request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
        if not principal_is_signed_in_member(user) or user.delegated_actor or user.is_internal_proxy:
            return None
        return to_plugin_auth_principal(user)


def register() -> None:
    if os.environ.get("ENVIRONMENT") != "development" or os.environ.get("LOCAL_DEVELOPMENT") != "true":
        raise RuntimeError("The browser fixture requires local development")
    northwind.TENANT = os.environ["TENANT"]
    # The immutable subjects are user ids in web/tests/oidc/realm.json.
    northwind.GRANTS = {
        ("keycloak", os.environ["E2E_OIDC_ISSUER"], "02053b9a-d0e4-47e2-9cf4-09276409a4ab"): northwind.LYON,
        ("keycloak", os.environ["E2E_OIDC_ISSUER"], "02053b9a-d0e4-47e2-9cf4-09276409a4ac"): northwind.AUSTIN,
    }
    northwind.register()
    register_runtime_auth_provider("northwind", KeycloakSignIn())


extension = AgentFlowExtension(id="northwind-browser", version="0.1.0", register=register)
