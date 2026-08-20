"""Canonical authenticated-principal builders for tests."""

from __future__ import annotations

from typing import Any, Literal

from framework.budget.providers import tenant_budget_context
from framework.identity.principal import (
    AuthenticatedPrincipal,
    DelegatedActor,
    PrincipalRef,
    parse_canonical_principal_id,
)

_TEST_PROVIDER = "agentflow-test"
_TEST_ISSUER = "https://identity.agentflow.test"


def canonical_test_user_id(subject: str, *, kind: Literal["human", "service"] | None = None) -> str:
    """Return the deterministic canonical ID for a test identity subject."""
    if subject.startswith("afp:v1:"):
        return parse_canonical_principal_id(subject).user_id
    resolved_kind = kind or ("service" if subject.startswith("svc|") else "human")
    return PrincipalRef(
        provider=_TEST_PROVIDER,
        issuer=_TEST_ISSUER,
        subject=subject,
        kind=resolved_kind,
    ).user_id


def authenticated_principal_fixture(
    *,
    user_id: str | None = None,
    principal_type: Literal["user", "machine"] = "user",
    identity: PrincipalRef | None = None,
    credential_identity: PrincipalRef | None = None,
    delegated_actor: DelegatedActor | None = None,
    **kwargs: Any,
) -> AuthenticatedPrincipal:
    """Build a verified-shape canonical principal without production aliases."""
    if identity is None:
        if user_id is None:
            raise ValueError("user_id or identity is required")
        if user_id.startswith("afp:v1:"):
            identity = parse_canonical_principal_id(user_id)
        else:
            identity = PrincipalRef(
                provider=_TEST_PROVIDER,
                issuer=_TEST_ISSUER,
                subject=user_id,
                kind="service" if principal_type == "machine" else "human",
            )
    # The middleware attaches a budget context to every credential it admits,
    # and endpoints that spend refuse a principal without one. A fixture that
    # omits it is not a shape production can produce, so default it here and
    # let a caller pass its own when the test is about the context itself.
    if "runtime_budget_context" not in kwargs:
        tenant_name = kwargs.get("tenant_name")
        if tenant_name:
            kwargs["runtime_budget_context"] = tenant_budget_context(tenant_name)
    return AuthenticatedPrincipal(
        identity=identity,
        credential_identity=credential_identity or identity,
        delegated_actor=delegated_actor,
        **kwargs,
    )


def set_full_context_fixture(
    bearer_token: str | None,
    tenant_id: str,
    user_id: str,
    agent_id: str | None = None,
    is_tenant_admin: bool = False,
    auth_principal: AuthenticatedPrincipal | None = None,
) -> AuthenticatedPrincipal:
    """Bind production context with a canonical principal for legacy-shaped tests."""
    from framework.context.tool_context import set_full_context

    principal = auth_principal or authenticated_principal_fixture(
        user_id=user_id,
        tenant_name=tenant_id,
        raw_token=bearer_token,
    )
    set_full_context(
        bearer_token=bearer_token,
        tenant_id=tenant_id,
        user_id=principal.user_id,
        agent_id=agent_id,
        is_tenant_admin=is_tenant_admin,
        auth_principal=principal,
    )
    return principal
