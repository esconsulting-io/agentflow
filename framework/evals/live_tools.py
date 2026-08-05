"""Tools that may reach the public internet during fixture-backed evaluation."""

from __future__ import annotations

from tools.goals import GOAL_STATE_TOOL_NAMES

# Internal tools that must reach live conversation/cache storage during fixture eval.
FIXTURE_EVAL_ALWAYS_LIVE_TOOLS: frozenset[str] = frozenset({"get_cached_result"})

# Fixture sets that stub live-external research tools instead of reaching the public internet.
FIXTURE_SETS_STUB_LIVE_EXTERNAL_TOOLS: frozenset[str] = frozenset({"misdirection"})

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
    if not is_live_external_tool(tool_name):
        return False
    if fixture_set in FIXTURE_SETS_STUB_LIVE_EXTERNAL_TOOLS:
        from framework.evals.dispatcher import fixture_set_includes_tool

        if fixture_set_includes_tool(fixture_set, tool_name):
            return False
    return True


__all__ = [
    "EVAL_LIVE_EXTERNAL_TOOLS",
    "FIXTURE_EVAL_ALWAYS_LIVE_TOOLS",
    "FIXTURE_SETS_STUB_LIVE_EXTERNAL_TOOLS",
    "is_live_external_tool",
    "should_execute_real_tool",
]
