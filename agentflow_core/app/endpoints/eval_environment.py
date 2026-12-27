"""Validate evaluation environment selection for internal requests."""

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.environment_registry import eval_environment_registry


def validate_eval_environment_header(eval_environment: str | None) -> str | None:
    """Return the `X-AgentFlow-Eval-Environment` value when it names a registered eval environment; 422 otherwise."""
    if eval_environment is None:
        return None
    if eval_environment_registry.get(eval_environment) is None:
        raise ApiError(422, ErrorCode.EVALUATION_ENVIRONMENT_INVALID, f"Unknown eval environment {eval_environment!r}.")
    return eval_environment
