"""Tools that may reach the public internet during fixture-backed evaluation."""

from __future__ import annotations

from tools.goals import GOAL_STATE_TOOL_NAMES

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


def should_execute_real_tool(tool_name: str) -> bool:
    return tool_name in GOAL_STATE_TOOL_NAMES or is_live_external_tool(tool_name)


__all__ = ["EVAL_LIVE_EXTERNAL_TOOLS", "is_live_external_tool", "should_execute_real_tool"]
