"""Tools that may reach the public internet during eval-environment evaluation.

Live-external research tools use environment responses whenever the active eval environment
defines that tool, matching other eval tools. Environments that omit a live-external tool
still execute the real implementation (for example ``demo`` has no ``search_web``).
"""

from __future__ import annotations

from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import (
    EvalEnvironmentError,
    EvalEnvironmentToolPolicy,
    eval_environment_registry,
)
from tools.goals import GOAL_STATE_TOOL_NAMES

# Internal tools that must reach live conversation/cache storage during evals.
EVAL_ENVIRONMENT_ALWAYS_LIVE_TOOLS: frozenset[str] = frozenset(
    {
        "get_cached_result",
        "get_current_conversation_link",
        "search_current_conversation",
    }
)

EVAL_LIVE_EXTERNAL_TOOLS: frozenset[str] = frozenset(
    {
        "search_web",
        "deep_research",
        "company_news",
        "get_company_filings_sec",
        "get_company_news_newsapi",
        "get_url_context",
        "search_company_x_mentions",
        "search_company_reddit",
        "search_company_job_postings",
        "get_company_technology_stack",
        "search_company_opencorporates",
    }
)


def is_live_external_tool(tool_name: str) -> bool:
    return tool_name in EVAL_LIVE_EXTERNAL_TOOLS


def should_execute_real_tool(tool_name: str, *, eval_environment: str | None = None) -> bool:
    if tool_name in EVAL_ENVIRONMENT_ALWAYS_LIVE_TOOLS:
        return True
    if tool_name in GOAL_STATE_TOOL_NAMES:
        return True
    if eval_environment is not None:
        register_builtin_eval_environments()
        contribution = eval_environment_registry.get(eval_environment)
        if contribution is not None and contribution.live_tool_policy is not None:
            policy = contribution.live_tool_policy(tool_name)
            if policy is not None:
                if not isinstance(policy, EvalEnvironmentToolPolicy):
                    raise EvalEnvironmentError(
                        "eval environment live_tool_policy must return EvalEnvironmentToolPolicy or None"
                    )
                return policy == EvalEnvironmentToolPolicy.LIVE
        if is_live_external_tool(tool_name):
            from framework.evals.dispatcher import eval_environment_includes_tool

            return not eval_environment_includes_tool(eval_environment, tool_name)
    return is_live_external_tool(tool_name)


def is_eval_environment_tool_usable(tool_name: str, *, eval_environment: str) -> bool:
    """Return whether a model can successfully execute ``tool_name`` in an eval run."""
    if should_execute_real_tool(tool_name, eval_environment=eval_environment):
        return True
    from framework.evals.dispatcher import eval_environment_includes_tool

    return eval_environment_includes_tool(eval_environment, tool_name)


__all__ = [
    "EVAL_LIVE_EXTERNAL_TOOLS",
    "EVAL_ENVIRONMENT_ALWAYS_LIVE_TOOLS",
    "is_eval_environment_tool_usable",
    "is_live_external_tool",
    "should_execute_real_tool",
]
