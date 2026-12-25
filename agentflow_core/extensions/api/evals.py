"""What a tool or client needs to behave correctly inside an evaluation run.

``guard_business_egress`` must be called by any adapter that reaches a live business system, so evaluation runs fail
closed instead of touching real data. Fixture engines, eval account helpers and reference clocks stay private.
"""

from agentflow_core.evals.context import active_eval_environment, guard_business_egress

__all__ = [
    "active_eval_environment",
    "guard_business_egress",
]
