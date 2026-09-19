"""Canonical human actor identity for eval-environment runs."""

from __future__ import annotations

from collections.abc import Mapping
import os
from typing import TYPE_CHECKING

from framework.identity.principal import AuthenticatedPrincipal, DelegatedActor, PrincipalRef

if TYPE_CHECKING:
    from starlette.requests import Request

EVAL_ENVIRONMENT_HEADER = "X-AgentFlow-Eval-Environment"
EVAL_GUARDRAILS_HEADER = "X-AgentFlow-Eval-Guardrails"
EVAL_ACTOR_PROVIDER = "agentflow-eval"
EVAL_ACTOR_ISSUER = "agentflow://eval-environment"
DEFAULT_EVAL_ACTOR_SUBJECT = "user-alex-001"
DEFAULT_EVAL_ACTOR_NAME = "Alex Morgan"
DEFAULT_EVAL_ACTOR_EMAIL = "alex.morgan@example.com"


def eval_actor_subject() -> str:
    return os.environ.get("EVAL_ACTOR_USER_ID", DEFAULT_EVAL_ACTOR_SUBJECT).strip() or DEFAULT_EVAL_ACTOR_SUBJECT


def eval_actor_name() -> str:
    return os.environ.get("EVAL_ACTOR_NAME", DEFAULT_EVAL_ACTOR_NAME).strip() or DEFAULT_EVAL_ACTOR_NAME


def eval_actor_email() -> str:
    return os.environ.get("EVAL_ACTOR_EMAIL", DEFAULT_EVAL_ACTOR_EMAIL).strip() or DEFAULT_EVAL_ACTOR_EMAIL


def eval_actor_identity() -> PrincipalRef:
    return PrincipalRef(
        provider=EVAL_ACTOR_PROVIDER,
        issuer=EVAL_ACTOR_ISSUER,
        subject=eval_actor_subject(),
        kind="human",
    )


def principal_for_eval_environment(
    principal: AuthenticatedPrincipal,
    *,
    eval_environment: str | None,
) -> AuthenticatedPrincipal:
    """Return the eval-environment actor when ``eval_environment`` is active."""
    if eval_environment is None:
        return principal

    actor_identity = eval_actor_identity()
    if (
        principal.identity.provider == EVAL_ACTOR_PROVIDER
        and principal.identity.issuer == EVAL_ACTOR_ISSUER
        and principal.identity.subject == actor_identity.subject
    ):
        return principal

    updates: dict[str, object] = {
        "identity": actor_identity,
        "name": eval_actor_name(),
        "email": eval_actor_email(),
    }

    if principal.principal_type == "machine":
        updates["credential_identity"] = principal.identity
        updates["delegated_actor"] = DelegatedActor(identity=actor_identity)
    else:
        updates["credential_identity"] = actor_identity
        updates["delegated_actor"] = None

    return principal.model_copy(update=updates)


def eval_environment_from_headers(headers: Mapping[str, str]) -> str | None:
    """Return the active eval environment from request headers, if any."""
    raw = headers.get(EVAL_ENVIRONMENT_HEADER)
    if raw is None:
        return None
    return raw


def eval_guardrails_enabled_from_header(value: str | None, *, eval_environment: str | None) -> bool | None:
    """Return whether eval guardrails are enabled for an eval-environment request."""
    if eval_environment is None:
        return None
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    if normalized in {"enabled", "on", "true", "1"}:
        return True
    if normalized in {"disabled", "off", "false", "0", ""}:
        return False
    return False


def eval_guardrails_enabled_from_headers(headers: Mapping[str, str]) -> bool | None:
    """Resolve eval guardrail enablement from the environment header."""
    eval_environment = eval_environment_from_headers(headers)
    return eval_guardrails_enabled_from_header(headers.get(EVAL_GUARDRAILS_HEADER), eval_environment=eval_environment)


def principal_for_eval_environment_request(
    principal: AuthenticatedPrincipal,
    request: Request | None,
) -> AuthenticatedPrincipal:
    """Align a request principal with the eval actor when the environment header is present."""
    if request is None:
        return principal
    eval_environment = eval_environment_from_headers(request.headers)
    return principal_for_eval_environment(principal, eval_environment=eval_environment)


def eval_actor_request_headers(*, auth_mode: str) -> dict[str, str]:
    """Optional client headers for eval replay.

    Eval-environment runs bind the eval actor on the server via
    ``principal_for_eval_environment`` when ``X-AgentFlow-Eval-Environment`` is set.
    Do not send ``snc-userid`` on dev-bypass replay: that header overrides the
    mock dev principal's subject and disables the bypass guard.
    """
    _ = auth_mode
    return {}


__all__ = [
    "DEFAULT_EVAL_ACTOR_EMAIL",
    "DEFAULT_EVAL_ACTOR_NAME",
    "DEFAULT_EVAL_ACTOR_SUBJECT",
    "EVAL_ENVIRONMENT_HEADER",
    "EVAL_GUARDRAILS_HEADER",
    "eval_actor_email",
    "eval_actor_identity",
    "eval_actor_name",
    "eval_actor_request_headers",
    "eval_actor_subject",
    "eval_environment_from_headers",
    "eval_guardrails_enabled_from_header",
    "eval_guardrails_enabled_from_headers",
    "principal_for_eval_environment",
    "principal_for_eval_environment_request",
]
