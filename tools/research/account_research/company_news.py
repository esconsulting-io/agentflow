"""
Company news tool for generating news digest artifacts.

Orchestrates multiple research sources (Perplexity web search, NewsAPI, SEC
filings, public social/community posts, job postings, and technographics) in
parallel, then synthesizes results via LLM into a structured digest.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
from typing import Any

from config.settings import (
    DEFAULT_TOOL_LLM_MODEL,
    DEFAULT_TOOL_LLM_TEMPERATURE,
    DEFAULT_TOOL_MAX_TOKENS,
    MAIN_AGENT_NAME,
)
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql
from tools.internal.field_writer import read_account_field, write_account_field
from tools.records.records_tools import GET_ACCOUNT_QUERY as SYNCLY_ACCOUNT
from tools.research.account_research.sources._utils import preview_text
from tools.research.account_research.sources.news_api import fetch_company_news_newsapi
from tools.research.account_research.sources.reddit import search_company_reddit
from tools.research.account_research.sources.sec_edgar import fetch_company_filings_sec
from tools.research.account_research.sources.technology_checker import get_company_technology_stack
from tools.research.account_research.sources.theirstack import search_company_job_postings
from tools.research.account_research.sources.x_api import search_company_x_mentions
from tools.research.search_web import search_web_text

logger = get_logger()

SYNTHESIS_INPUT_MAX_CHARS = 60_000
SYNTHESIS_SOURCE_TEXT_MAX_CHARS = 4_000
_SYNTHESIS_TRUNCATION_NOTICE = "\n\n[Research data truncated to fit the company news synthesis input budget.]"

# Source objects returned alongside the synthesis summary.
# Field names match SYNTHESIS_SYSTEM_PROMPT and the frontend renderer
# (snc-spa CompanyNewsTag reads `published_date`, not `date`).
_COMPANY_NEWS_SCHEMA = strict_json_schema(
    "company_news_synthesis",
    properties={
        "summary": {"type": "string"},
        "sources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "snippet": {"type": "string"},
                    "published_date": {"type": ["string", "null"]},
                },
                "required": ["title", "url", "snippet", "published_date"],
                "additionalProperties": False,
            },
        },
    },
    required=["summary", "sources"],
)

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

SYNTHESIS_SYSTEM_PROMPT = """\
You are a business news analyst providing concise, factual summaries about companies.

You will receive research data gathered from multiple sources (web search, NewsAPI, SEC filings, public X posts, \
Reddit discussions, public job postings, and technology stack data). Synthesize this into a unified company news \
and public account-signal digest.

Guidelines:
1. Focus on factual, verifiable information from reputable sources
2. Prioritize recent news (within the last 30 days when possible)
3. Include specific dates when available
4. Mention the source of key information
5. Organize by importance and recency
6. If SEC filings are available, highlight key financial disclosures
7. Treat job postings, public X posts, Reddit discussions, and technology stack data as signals, not news
8. Do not infer headcount growth, purchasing intent, or strategy from job postings without saying it is an inference
9. If no recent news is found, state that clearly

Respond with valid JSON:
- "summary": A 2-3 paragraph news digest
- "sources": Array of source objects with "title", "url", "snippet", and optionally "published_date"\
"""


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
    agent=MAIN_AGENT_NAME,
    label="Get Company News",
    tags=["research", "news", "company", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="newspaper",
)
def company_news(
    account_id: str,
    force_refresh: bool = False,
) -> AwaitableToolStream:
    """
    Search for and summarize recent news and public account signals about a company.

    Orchestrates multiple research sources in parallel (web search, NewsAPI,
    SEC filings, public X posts, Reddit discussions, job postings, and
    technographics), then synthesizes results via LLM into a structured digest.
    Emit the result as a ``<company_news ref="CACHE_ID" />`` artifact tag.

    Returns cached results when available unless force_refresh is True.

    Args:
        account_id: The Syncly account ID.
        force_refresh: Skip cached results and regenerate.

    Returns:
        Company news digest payload.
    """
    return AwaitableToolStream(lambda: _company_news_stream(account_id=account_id, force_refresh=force_refresh))


async def _company_news_stream(
    *,
    account_id: str,
    force_refresh: bool,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    yield ToolProgress(phase="loading_account", status="Loading account details")
    data = await execute_graphql(
        "GetSynclyAccount",
        SYNCLY_ACCOUNT,
        {"accountId": account_id},
        tool_name="company_news",
    )
    account = (data or {}).get("synclyAccount") or {}
    company_name = account.get("accountName")
    domain: str | None = account.get("website")
    if not company_name:
        raise ToolError(
            f"Could not resolve company name for account {account_id}.",
            tool_name="company_news",
            error_type="NOT_FOUND",
        )

    if not force_refresh:
        yield ToolProgress(phase="checking_cache", status="Checking for existing company news")
        cached = await read_account_field(account_id, "company_news", tool_name="company_news")
        if cached:
            try:
                parsed = json.loads(cached)
                if isinstance(parsed, dict) and parsed.get("summary"):
                    generated_at = await read_account_field(
                        account_id, "company_news_generated_at", tool_name="company_news"
                    )
                    yield ToolProgress(phase="cached", status="Using the cached company news digest")
                    yield {
                        "account_id": account_id,
                        "company_name": company_name,
                        "domain": domain,
                        "summary": parsed["summary"],
                        "sources": parsed.get("sources", []),
                        "sec_filings": parsed.get("sec_filings", []),
                        "public_signals": parsed.get("public_signals", {}),
                        "search_query": parsed.get("search_query", ""),
                        "provider": parsed.get("provider", "multi_source"),
                        "generated_at": generated_at or "",
                        "cached_at": generated_at or "",
                        "cached": True,
                    }
                    return
            except (json.JSONDecodeError, TypeError):
                pass

    search_query = _build_search_query(company_name, domain)

    yield ToolProgress(phase="researching", status="Searching news, filings, social, jobs, and technology signals")
    web_result, newsapi_result, sec_result, x_result, reddit_result, jobs_result, tech_result = await asyncio.gather(
        search_web_text(query=search_query, num_results=5, include_metadata=True),
        fetch_company_news_newsapi(company_name=company_name, lookback_days=30, max_results=5),
        fetch_company_filings_sec(company_name=company_name),
        search_company_x_mentions(company_name=company_name, max_results=5),
        search_company_reddit(company_name=company_name, time_filter="month", limit=5),
        search_company_job_postings(
            company_name=company_name,
            domain_or_url=domain,
            posted_within_days=90,
            limit=10,
        ),
        _fetch_technology_signals(domain),
        return_exceptions=True,
    )

    web_payload = web_result if isinstance(web_result, dict) else {"results": []}
    sec_filings = _extract_sec_filings(sec_result)
    public_signals = _extract_public_signals(
        web_result=web_result,
        newsapi_result=newsapi_result,
        x_result=x_result,
        reddit_result=reddit_result,
        jobs_result=jobs_result,
        tech_result=tech_result,
    )

    combined_text = _build_synthesis_input(company_name, web_payload, sec_filings, public_signals)

    yield ToolProgress(phase="synthesizing", status="Synthesizing the company news digest")
    from framework.llm.llm_protocol import LLMService
    from framework.services import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service", LLMService)
    response = await llm_service.create_chat_completion(
        model=DEFAULT_TOOL_LLM_MODEL,
        messages=[
            {"role": "system", "content": SYNTHESIS_SYSTEM_PROMPT},
            {"role": "user", "content": combined_text},
        ],
        temperature=DEFAULT_TOOL_LLM_TEMPERATURE,
        max_tokens=DEFAULT_TOOL_MAX_TOKENS,
        response_format=_COMPANY_NEWS_SCHEMA,
        stream=False,
        tenant_id=get_tenant_id(),
        model_use_case="tool",
    )
    content = response.choices[0].message.content or "" if response and response.choices else ""
    summary_text, sources = _parse_synthesis_response(content)

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        yield ToolProgress(phase="saving", status="Saving the company news digest")
        payload = json.dumps(
            {
                "summary": summary_text,
                "sources": sources,
                "sec_filings": sec_filings,
                "public_signals": public_signals,
                "search_query": search_query,
                "provider": "multi_source",
            }
        )
        await write_account_field(account_id, "company_news", payload, tool_name="company_news")
        await write_account_field(
            account_id,
            "company_news_generated_at",
            generated_at,
            tool_name="company_news",
        )
    except (RuntimeError, ValueError, KeyError) as e:
        logger.warning(f"Failed to persist company news fields: {e}")

    yield ToolProgress(phase="complete", status="Company news ready")
    yield {
        "account_id": account_id,
        "company_name": company_name,
        "domain": domain,
        "summary": summary_text,
        "sources": sources,
        "sec_filings": sec_filings,
        "public_signals": public_signals,
        "search_query": search_query,
        "provider": "multi_source",
        "generated_at": generated_at,
        "cached_at": generated_at,
    }


# ---------------------------------------------------------------------------
# Source data extraction
# ---------------------------------------------------------------------------


def _extract_sec_filings(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict):
        return []
    if not result.get("success"):
        return []
    return result.get("filings", [])


async def _fetch_technology_signals(domain: str | None) -> dict[str, Any]:
    if not domain:
        return {
            "success": False,
            "source": "TechnologyChecker",
            "error": "No company domain available",
        }
    return await get_company_technology_stack(
        domain_or_url=domain,
        include_company_data=False,
        live_fallback=False,
    )


def _extract_public_signals(
    *,
    web_result: Any,
    newsapi_result: Any,
    x_result: Any,
    reddit_result: Any,
    jobs_result: Any,
    tech_result: Any,
) -> dict[str, Any]:
    signals = {
        "newsapi_articles": _extract_newsapi_articles(newsapi_result),
        "x_posts": _extract_x_posts(x_result),
        "reddit_posts": _extract_reddit_posts(reddit_result),
        "reddit_summary": _extract_reddit_summary(reddit_result),
        "job_postings": _extract_job_postings(jobs_result),
        "job_posting_summary": _extract_job_posting_summary(jobs_result),
        "technology_stack": _extract_technology_stack(tech_result),
        "signal_errors": _extract_signal_errors(
            {
                "web_search": web_result,
                "newsapi": newsapi_result,
                "x": x_result,
                "reddit": reddit_result,
                "job_postings": jobs_result,
                "technology_stack": tech_result,
            }
        ),
    }
    return signals


def _extract_newsapi_articles(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return []
    articles = []
    for article in result.get("articles", [])[:5]:
        if not isinstance(article, dict):
            continue
        source = article.get("source") if isinstance(article.get("source"), dict) else {}
        articles.append(
            {
                "title": article.get("title"),
                "description": article.get("description"),
                "url": article.get("url"),
                "published_at": article.get("published_at"),
                "source": source.get("name"),
                "author": article.get("author"),
            }
        )
    return articles


def _extract_x_posts(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return []
    posts = []
    for post in result.get("posts", [])[:5]:
        if not isinstance(post, dict):
            continue
        author = post.get("author") if isinstance(post.get("author"), dict) else {}
        metrics = post.get("public_metrics") if isinstance(post.get("public_metrics"), dict) else {}
        posts.append(
            {
                "text": post.get("text"),
                "created_at": post.get("created_at"),
                "url": post.get("url"),
                "author": {
                    "name": author.get("name"),
                    "username": author.get("username"),
                    "verified": author.get("verified"),
                },
                "metrics": {
                    "replies": metrics.get("reply_count"),
                    "reposts": metrics.get("retweet_count"),
                    "likes": metrics.get("like_count"),
                    "quotes": metrics.get("quote_count"),
                },
            }
        )
    return posts


def _extract_reddit_posts(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return []
    posts = []
    for post in result.get("posts", [])[:5]:
        if not isinstance(post, dict):
            continue
        posts.append(
            {
                "title": post.get("title"),
                "selftext": preview_text(post.get("selftext"), max_chars=500),
                "subreddit": post.get("subreddit"),
                "author": post.get("author"),
                "score": post.get("score"),
                "upvote_ratio": post.get("upvote_ratio"),
                "num_comments": post.get("num_comments"),
                "created_at": post.get("created_utc"),
                "permalink": post.get("permalink"),
                "url": post.get("url"),
            }
        )
    return posts


def _extract_reddit_summary(result: Any) -> dict[str, Any]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return {}
    indicators = result.get("sentiment_indicators")
    return indicators if isinstance(indicators, dict) else {}


def _extract_job_postings(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return []
    jobs = []
    for job in result.get("jobs", [])[:10]:
        if not isinstance(job, dict):
            continue
        jobs.append(
            {
                "title": job.get("title"),
                "date_posted": job.get("date_posted"),
                "location": job.get("location"),
                "remote": job.get("remote"),
                "hybrid": job.get("hybrid"),
                "seniority": job.get("seniority"),
                "url": job.get("url"),
                "source_domain": job.get("source_domain"),
                "technology_slugs": job.get("technology_slugs") or [],
            }
        )
    return jobs


def _extract_job_posting_summary(result: Any) -> dict[str, Any]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return {}
    summary = result.get("hiring_signals")
    return summary if isinstance(summary, dict) else {}


def _extract_technology_stack(result: Any) -> dict[str, Any]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return {}
    return {
        "active_technologies": result.get("active_technologies", [])[:20],
        "historical_technologies": result.get("historical_technologies", [])[:10],
        "categories": result.get("categories", [])[:10],
        "used_live_detection": result.get("used_live_detection"),
    }


def _extract_signal_errors(results: dict[str, Any]) -> list[dict[str, str]]:
    errors = []
    for source, result in results.items():
        if isinstance(result, BaseException):
            errors.append({"source": source, "error": str(result)})
        elif isinstance(result, dict) and not result.get("success"):
            error = result.get("error")
            if isinstance(error, str) and error:
                errors.append({"source": source, "error": error})
    return errors


# ---------------------------------------------------------------------------
# LLM synthesis helpers
# ---------------------------------------------------------------------------


def _build_synthesis_input(
    company_name: str,
    web_result: dict[str, Any],
    sec_filings: list[dict[str, Any]],
    public_signals: dict[str, Any] | None = None,
) -> str:
    sections: list[str] = [f"Research data for {company_name}:\n"]

    web_results = web_result.get("results", [])
    if web_results:
        sections.append("## Web Search Results\n")
        for item in web_results:
            if isinstance(item, dict):
                content = preview_text(item.get("content"), max_chars=SYNTHESIS_SOURCE_TEXT_MAX_CHARS) or ""
                metadata = item.get("metadata", {})
                source_url = metadata.get("source_url", "")
                source_title = metadata.get("source_title", "")
                if content:
                    entry = content
                    if source_title and source_url:
                        entry = f"[{source_title}]({source_url})\n{content}"
                    elif source_title:
                        entry = f"{source_title}\n{content}"
                    sections.append(entry + "\n")
            elif isinstance(item, str):
                content = preview_text(item, max_chars=SYNTHESIS_SOURCE_TEXT_MAX_CHARS)
                if content:
                    sections.append(content + "\n")

    if sec_filings:
        sections.append("\n## SEC Filings\n")
        for filing in sec_filings[:10]:
            form = filing.get("form_type", "")
            date = filing.get("filing_date", "")
            url = filing.get("filing_url", "")
            sections.append(f"- {form} filed {date}: {url}")

    public_signals = public_signals or {}
    newsapi_articles = public_signals.get("newsapi_articles") or []
    if newsapi_articles:
        sections.append("\n## NewsAPI Articles\n")
        for article in newsapi_articles[:5]:
            source = article.get("source") or "Unknown source"
            published = article.get("published_at") or "Unknown date"
            sections.append(f"- {article.get('title') or 'Untitled article'} — {source}; published {published}")
            if article.get("description"):
                description = preview_text(article["description"], max_chars=1_000)
                if description:
                    sections.append(f"  {description}")
            if article.get("url"):
                sections.append(f"  URL: {article['url']}")

    x_posts = public_signals.get("x_posts") or []
    if x_posts:
        sections.append("\n## Public X Posts\n")
        for post in x_posts[:5]:
            author = post.get("author") if isinstance(post.get("author"), dict) else {}
            username = author.get("username")
            handle = f"@{username}" if username else "Unknown author"
            sections.append(f"- {post.get('created_at') or 'Unknown date'} {handle}: {post.get('text')}")
            if post.get("url"):
                sections.append(f"  URL: {post['url']}")

    reddit_posts = public_signals.get("reddit_posts") or []
    if reddit_posts:
        sections.append("\n## Reddit Discussions\n")
        for post in reddit_posts[:5]:
            subreddit = post.get("subreddit") or "unknown"
            created_at = post.get("created_at") or "Unknown date"
            sections.append(
                f"- r/{subreddit}; {created_at}; score {post.get('score')}; "
                f"comments {post.get('num_comments')}: {post.get('title')}"
            )
            if post.get("selftext"):
                sections.append(f"  {post['selftext']}")
            if post.get("permalink"):
                sections.append(f"  URL: {post['permalink']}")

    reddit_summary = public_signals.get("reddit_summary") or {}
    if reddit_summary:
        sections.append("\n## Reddit Discussion Summary\n")
        sections.append(json.dumps(reddit_summary, ensure_ascii=False))

    job_postings = public_signals.get("job_postings") or []
    if job_postings:
        sections.append("\n## Public Job Postings (Hiring Signals)\n")
        for job in job_postings[:10]:
            location = job.get("location") or "Location not listed"
            date = job.get("date_posted") or "Unknown date"
            workplace = "remote" if job.get("remote") else "hybrid" if job.get("hybrid") else "on-site/unspecified"
            sections.append(
                f"- {job.get('title') or 'Untitled role'} — {location}; {workplace}; posted {date}; "
                f"source: {job.get('source_domain') or 'unknown'}"
            )
            technologies = job.get("technology_slugs") or []
            if technologies:
                sections.append(f"  Mentioned technologies: {', '.join(technologies[:10])}")
            if job.get("url"):
                sections.append(f"  URL: {job['url']}")

    job_summary = public_signals.get("job_posting_summary") or {}
    if job_summary:
        sections.append("\n## Job Posting Summary\n")
        sections.append(json.dumps(job_summary, ensure_ascii=False))

    technology_stack = public_signals.get("technology_stack") or {}
    active_technologies = technology_stack.get("active_technologies") or []
    if active_technologies:
        sections.append("\n## Technology Stack Signals\n")
        for item in active_technologies[:20]:
            if not isinstance(item, dict):
                continue
            category = item.get("category") or "Uncategorized"
            sections.append(f"- {item.get('name')} ({category})")

    signal_errors = public_signals.get("signal_errors") or []
    if signal_errors:
        sections.append("\n## Unavailable Sources\n")
        for error in signal_errors:
            if not isinstance(error, dict):
                continue
            source = error.get("source") or "unknown"
            message = error.get("error") or "unavailable"
            sections.append(f"- {source}: {message}")

    return _truncate_synthesis_input("\n".join(sections))


def _parse_synthesis_response(content: str) -> tuple[str, list[dict[str, Any]]]:
    if not content.strip():
        return "", []
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return content, []
    if not isinstance(parsed, dict):
        return content, []
    summary = parsed.get("summary", content)
    raw_sources = parsed.get("sources", [])
    sources = raw_sources if isinstance(raw_sources, list) else []
    return summary, sources


def _truncate_synthesis_input(text: str, max_chars: int = SYNTHESIS_INPUT_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_SYNTHESIS_TRUNCATION_NOTICE):
        return text[:max_chars]
    return f"{text[: max_chars - len(_SYNTHESIS_TRUNCATION_NOTICE)].rstrip()}{_SYNTHESIS_TRUNCATION_NOTICE}"
