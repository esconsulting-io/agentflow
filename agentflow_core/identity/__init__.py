"""Authenticated identity primitives shared by every AgentFlow entry point."""

from framework.identity.principal import AuthenticatedPrincipal, DelegatedActor
from framework.utils.principal_ref import (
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
