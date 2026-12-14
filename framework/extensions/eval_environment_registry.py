"""Register extension contributions in the same registry the eval runtime reads."""

from framework.evals.environment_registry import EvalEnvironmentRegistry, eval_environment_registry
from framework.evals.environments import EvalEnvironmentContribution


def register_eval_environment(contribution: EvalEnvironmentContribution) -> None:
    """Register an eval environment from an extension's explicit registration callback."""
    eval_environment_registry.register(contribution)


__all__ = [
    "EvalEnvironmentRegistry",
    "eval_environment_registry",
    "register_eval_environment",
]
