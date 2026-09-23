"""Select real tool execution or an eval-environment response by fixture membership."""

from __future__ import annotations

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
    if eval_environment is None:
        return True

    from framework.evals.dispatcher import eval_environment_includes_tool

    return not eval_environment_includes_tool(eval_environment, tool_name)


__all__ = [
    "EVAL_LIVE_EXTERNAL_TOOLS",
    "is_live_external_tool",
    "should_execute_real_tool",
]
