"""Authenticated identity primitives shared by every AgentFlow entry point."""

from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor
from agentflow_core.utils.principal_ref import (
    PrincipalKind,
    PrincipalRef,
    canonical_principal_id,
    parse_canonical_principal_id,
)

__all__ = [
    "AuthenticatedPrincipal",
    "DelegatedActor",
    "PrincipalKind",
    "PrincipalRef",
    "canonical_principal_id",
    "parse_canonical_principal_id",
]
