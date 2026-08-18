"""Tools that may reach the public internet during fixture-backed evaluation.

Live-external research tools use fixture stubs whenever the active fixture world
defines that tool, matching other eval tools. Worlds that omit a live-external tool
still execute the real implementation (for example ``demo`` has no ``search_web``).
"""

from __future__ import annotations

from framework.evals.builtin_fixture_sets import register_builtin_eval_fixture_sets
from framework.extensions.eval_fixture_sets import (
    EvalFixtureSetError,
    EvalFixtureToolPolicy,
    eval_fixture_set_registry,
)
from tools.goals import GOAL_STATE_TOOL_NAMES

# Internal tools that must reach live conversation/cache storage during fixture eval.
FIXTURE_EVAL_ALWAYS_LIVE_TOOLS: frozenset[str] = frozenset(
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


def should_execute_real_tool(tool_name: str, *, fixture_set: str | None = None) -> bool:
    if tool_name in FIXTURE_EVAL_ALWAYS_LIVE_TOOLS:
        return True
    if tool_name in GOAL_STATE_TOOL_NAMES:
        return True
    if fixture_set is not None:
        register_builtin_eval_fixture_sets()
        contribution = eval_fixture_set_registry.get(fixture_set)
        if contribution is not None and contribution.live_tool_policy is not None:
            policy = contribution.live_tool_policy(tool_name)
            if policy is not None:
                if not isinstance(policy, EvalFixtureToolPolicy):
                    raise EvalFixtureSetError("eval fixture live_tool_policy must return EvalFixtureToolPolicy or None")
                return policy == EvalFixtureToolPolicy.LIVE
        if is_live_external_tool(tool_name):
            from framework.evals.dispatcher import fixture_set_includes_tool

            return not fixture_set_includes_tool(fixture_set, tool_name)
    return is_live_external_tool(tool_name)


def is_fixture_tool_usable(tool_name: str, *, fixture_set: str) -> bool:
    """Return whether a model can successfully execute ``tool_name`` in a fixture run."""
    if should_execute_real_tool(tool_name, fixture_set=fixture_set):
        return True
    from framework.evals.dispatcher import fixture_set_includes_tool

    return fixture_set_includes_tool(fixture_set, tool_name)


__all__ = [
    "EVAL_LIVE_EXTERNAL_TOOLS",
    "FIXTURE_EVAL_ALWAYS_LIVE_TOOLS",
    "is_fixture_tool_usable",
    "is_live_external_tool",
    "should_execute_real_tool",
]
