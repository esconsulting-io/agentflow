"""
Company news tool for generating news digest artifacts.

Uses LiteLLM web search grounding (Gemini) to find and summarize recent
news about a company. Falls back to the existing NewsAPI + Google Search
source tools if web search grounding is unavailable.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import litellm

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.serialization import safe_json_loads
from tools.internal.field_writer import write_account_field
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

# ---------------------------------------------------------------------------
# GQL query (reuse the lightweight account lookup)
# ---------------------------------------------------------------------------

ACCOUNT_LOOKUP_QUERY = """\
query AccountLookup($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    id
    uuid
    name
    domain
  }
}"""

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

NEWS_SYSTEM_PROMPT = """\
You are a business news analyst providing concise, factual summaries about companies.

Your task is to search for and summarize recent news about the requested company. Follow these guidelines:

1. Focus on factual, verifiable information from reputable sources
2. Prioritize recent news (within the last 30 days when possible)
3. Include specific dates when available
4. Mention the source of key information
5. Organize information by importance and recency
6. If no recent news is found, state that clearly
7. Avoid speculation or unverified claims

Keep your response professional, concise, and focused on business-relevant information.

You MUST respond with valid JSON containing:
- "summary": A 2-3 paragraph news digest
- "sources": An array of source objects, each with "title", "url", "snippet", and optionally "published_date"

Example:
{
  "summary": "...",
  "sources": [
    {"title": "Article Title", "url": "https://...", "snippet": "Brief excerpt", "published_date": "2026-01-15"}
  ]
}"""


def _build_search_query(company_name: str, domain: str | None = None) -> str:
    query = f"Find the latest news and developments about {company_name}"
    if domain:
        query += f" (website: {domain})"
    query += """. Focus on:
- Recent company announcements and press releases
- Financial news and earnings reports
- Product launches and updates
- Leadership changes
- Industry developments affecting the company
- Partnerships and acquisitions

Summarize the most important and recent news in 2-3 paragraphs."""
    return query


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


@depends_on_client("graphql")
@tool(
    agent="ResearchAgent",
    label="Get Company News",
    tags=["research", "news", "company", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="newspaper",
)
async def company_news(
    account_id: str,
    company_name: str | None = None,
) -> dict[str, Any]:
    """
    Search for and summarize recent news about a company.

    Uses web search grounding to find real-time news, then returns a
    structured digest. The result should be emitted as a ``<company_news>``
    artifact tag.

    Args:
        account_id: The Salesforce/CRM account ID.
        company_name: Company name override. If omitted, looked up from the account record.
    """
    domain: str | None = None

    # Resolve company name if not provided
    account_uuid: str | None = None

    if not company_name:
        data = await execute_graphql(
            "AccountLookup",
            ACCOUNT_LOOKUP_QUERY,
            {"accountId": account_id},
            tool_name="company_news",
        )
        account = (data or {}).get("synclyAccount") or {}
        company_name = account.get("name")
        domain = account.get("domain")
        account_uuid = account.get("uuid")
        if not company_name:
            raise ToolError(
                f"Could not resolve company name for account {account_id}.",
                tool_name="company_news",
                error_type="NOT_FOUND",
            )

    search_query = _build_search_query(company_name, domain)

    # Attempt web-search-grounded LLM call via LiteLLM
    summary_text = ""
    sources: list[dict[str, Any]] = []
    provider = "unknown"

    try:
        provider = "gemini"
        response = await litellm.acompletion(
            model="gemini/gemini-2.0-flash",
            messages=[
                {"role": "system", "content": NEWS_SYSTEM_PROMPT},
                {"role": "user", "content": search_query},
            ],
            temperature=0.3,
            max_tokens=2048,
            response_format={"type": "json_object"},
            web_search_options={"search_context_size": "high"},
            drop_params=True,
        )

        content = ""
        if hasattr(response, "choices") and response.choices:
            content = response.choices[0].message.content or ""

        parsed = safe_json_loads(content, fallback={})
        if isinstance(parsed, dict):
            summary_text = parsed.get("summary", content)
            raw_sources = parsed.get("sources", [])
            sources = raw_sources if isinstance(raw_sources, list) else []
        else:
            summary_text = content
            sources = []

    except Exception as e:
        logger.warning(f"Web search grounding failed, falling back to research tools: {e}")
        summary_text, sources, provider = await _fallback_research(company_name, domain)

    try:
        if account_uuid:
            payload = json.dumps({
                "summary": summary_text,
                "sources": sources,
                "search_query": search_query,
                "provider": provider,
            })
            await write_account_field(account_uuid, "ai_company_news", payload, tool_name="company_news")
            await write_account_field(
                account_uuid,
                "ai_company_news_generated_at",
                datetime.now(timezone.utc).isoformat(),
                tool_name="company_news",
            )
        else:
            logger.info("Skipping field persistence: no Syncly UUID for account %s", account_id)
    except Exception as e:
        logger.warning("Failed to persist company news fields: %s", e)

    return {
        "account_id": account_id,
        "company_name": company_name,
        "domain": domain,
        "summary": summary_text,
        "sources": sources,
        "search_query": search_query,
        "provider": provider,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Fallback: use existing research source tools
# ---------------------------------------------------------------------------


async def _fallback_research(
    company_name: str, domain: str | None
) -> tuple[str, list[dict[str, Any]], str]:
    """
    Gather news via NewsAPI + Google Search, then summarise with a plain
    LLM call (no grounding needed since we supply the articles).
    """
    from tools.research.account_research.sources.google_search import fetch_company_web_results_google
    from tools.research.account_research.sources.news_api import fetch_company_news_newsapi

    articles: list[dict[str, Any]] = []

    # Gather from multiple sources in parallel
    import asyncio

    results = await asyncio.gather(
        _safe_call(fetch_company_news_newsapi, company_name=company_name, lookback_days=30),
        _safe_call(fetch_company_web_results_google, company_name=company_name, max_results=5),
        return_exceptions=True,
    )

    for result in results:
        if isinstance(result, dict) and result.get("success"):
            for article in result.get("articles", result.get("results", [])):
                articles.append(article)

    if not articles:
        return (
            f"No recent news found for {company_name}.",
            [],
            "fallback",
        )

    # Summarise the gathered articles with a plain LLM call
    articles_text = "\n\n".join(
        f"Title: {a.get('title', 'N/A')}\nSource: {_article_source(a)}\n"
        f"Date: {a.get('publishedAt', a.get('published_date', a.get('published_at', 'N/A')))}\n"
        f"Snippet: {a.get('description', a.get('snippet', a.get('content', 'N/A')))}"
        for a in articles[:10]
    )

    try:
        response = await litellm.acompletion(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": NEWS_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Based on the following articles about {company_name}, "
                        f"provide a news summary.\n\n{articles_text}"
                    ),
                },
            ],
            temperature=0.3,
            max_tokens=2048,
            response_format={"type": "json_object"},
            drop_params=True,
        )

        content = ""
        if hasattr(response, "choices") and response.choices:
            content = response.choices[0].message.content or ""

        parsed = safe_json_loads(content, fallback={})
        if isinstance(parsed, dict):
            summary = parsed.get("summary", content)
            raw_sources = parsed.get("sources", [])
            sources = raw_sources if isinstance(raw_sources, list) else []
        else:
            summary = content
            sources = []

        # Enrich sources from original articles if LLM didn't extract them
        if not sources:
            sources = [_normalize_source_article(a) for a in articles[:5]]
            sources = [s for s in sources if s]

        return summary, sources, "fallback"

    except Exception as e:
        logger.error(f"Fallback LLM summarisation failed: {e}")
        return (
            f"Found {len(articles)} articles about {company_name} but could not generate summary.",
            [s for s in (_normalize_source_article(a) for a in articles[:5]) if s],
            "fallback_raw",
        )


async def _safe_call(func, **kwargs) -> dict[str, Any]:
    """Call a research tool, returning empty dict on failure."""
    try:
        return await func(**kwargs)
    except Exception as e:
        logger.warning(f"Research source {func.__name__} failed: {e}")
        return {"success": False}


def _article_source(article: dict[str, Any]) -> str:
    source = article.get("source")
    if isinstance(source, dict):
        name = source.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if isinstance(source, str) and source.strip():
        return source.strip()
    for key in ("display_link", "url", "link"):
        value = article.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "N/A"


def _normalize_source_article(article: dict[str, Any]) -> dict[str, Any] | None:
    url = article.get("url") or article.get("link")
    if not isinstance(url, str) or not url.strip():
        return None
    return {
        "title": article.get("title", "") or url,
        "url": url.strip(),
        "snippet": article.get("description", article.get("snippet", article.get("content", ""))),
        "published_date": article.get("publishedAt", article.get("published_date", article.get("published_at"))),
    }

