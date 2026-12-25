"""Validate evaluation environment selection for internal requests and goal seeds."""

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.identity.principal import AuthenticatedPrincipal


def validate_eval_environment_header(eval_environment: str | None) -> str | None:
    """Return the `X-AgentFlow-Eval-Environment` value when it names a registered eval environment; 422 otherwise."""
    if eval_environment is None:
        return None
    if eval_environment_registry.get(eval_environment) is None:
        raise ApiError(422, ErrorCode.EVALUATION_ENVIRONMENT_INVALID, f"Unknown eval environment {eval_environment!r}.")
    return eval_environment


def require_goal_seed_environment(principal: AuthenticatedPrincipal, environment: str) -> None:
    require_scoped_machine_principal(
        principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Eval-backed goal seed requires a machine eval principal.",
    )
    validate_eval_environment_header(environment)
