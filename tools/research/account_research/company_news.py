"""
Company news tool for generating news digest artifacts.

Orchestrates multiple research sources (Perplexity web search, NewsAPI, SEC
filings, public social/community posts, job postings, and technographics) in
parallel, then synthesizes results via LLM into a structured digest.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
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
from framework.security.redaction import redact_text, redact_value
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

COMPANY_NEWS_CACHE_MAX_AGE_DAYS = 1
SYNTHESIS_INPUT_MAX_CHARS = 60_000
SYNTHESIS_SOURCE_TEXT_MAX_CHARS = 4_000
_SYNTHESIS_TRUNCATION_NOTICE = "\n\n[Research data truncated to fit the company news synthesis input budget.]"
COMPANY_NEWS_WEB_RESULTS = 5
COMPANY_NEWS_NEWSAPI_RESULTS = 5
COMPANY_NEWS_SOCIAL_RESULTS = 5
COMPANY_NEWS_JOB_RESULTS = 10
COMPANY_NEWS_FRESH_SOURCE_LIMIT = 20
COMPANY_NEWS_SOURCE_TOTAL_TIMEOUT_SECONDS = 18.0
COMPANY_NEWS_SOURCE_TIMEOUTS_SECONDS = {
    "web_search": 15.0,
    "newsapi": 10.0,
    "sec": 12.0,
    "x": 10.0,
    "reddit": 10.0,
    "job_postings": 12.0,
    "technology_stack": 8.0,
}
_FIELD_IO_ERRORS = (ToolError, RuntimeError, ValueError, KeyError, TypeError, ConnectionError, TimeoutError)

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
6. Use the Source Freshness Priority section to prefer newer source URLs when there are duplicates or conflicts
7. If SEC filings are available, highlight key financial disclosures
8. Treat job postings, public X posts, Reddit discussions, and technology stack data as signals, not news
9. Do not infer headcount growth, purchasing intent, or strategy from job postings without saying it is an inference
10. If no recent news is found, state that clearly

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
    company_name = str(account.get("accountName") or "").strip()
    domain = str(account.get("website") or "").strip() or None
    if not company_name:
        raise ToolError(
            f"Could not resolve company name for account {account_id}.",
            tool_name="company_news",
            error_type="NOT_FOUND",
        )

    if not force_refresh:
        yield ToolProgress(phase="checking_cache", status="Checking for existing company news")
        cached = await _read_cached_company_news(
            account_id=account_id,
            company_name=company_name,
            domain=domain,
        )
        if cached is not None:
            yield ToolProgress(phase="cached", status="Using the cached company news digest")
            yield cached
            return

    search_query = _build_search_query(company_name, domain)

    yield ToolProgress(phase="researching", status="Searching news, filings, social, jobs, and technology signals")
    source_results = await _fetch_company_news_sources(
        company_name=company_name,
        domain=domain,
        search_query=search_query,
    )
    web_result = source_results["web_search"]
    newsapi_result = source_results["newsapi"]
    sec_result = source_results["sec"]
    x_result = source_results["x"]
    reddit_result = source_results["reddit"]
    jobs_result = source_results["job_postings"]
    tech_result = source_results["technology_stack"]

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

    fresh_sources = _collect_fresh_sources(web_payload, sec_filings, public_signals)
    combined_text = _build_synthesis_input(company_name, web_payload, sec_filings, public_signals, fresh_sources)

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
    sources = _normalize_sources_with_freshness(sources, fresh_sources)

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        yield ToolProgress(phase="saving", status="Saving the company news digest")
        payload = json.dumps(
            {
                "account_id": account_id,
                "company_name": company_name,
                "summary": summary_text,
                "sources": sources,
                "fresh_sources": fresh_sources,
                "sec_filings": sec_filings,
                "public_signals": public_signals,
                "search_query": search_query,
                "provider": "multi_source",
                "generated_at": generated_at,
            }
        )
        await write_account_field(account_id, "company_news", payload, tool_name="company_news")
        await write_account_field(
            account_id,
            "company_news_generated_at",
            generated_at,
            tool_name="company_news",
        )
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to persist company news fields: {e}")

    yield ToolProgress(phase="complete", status="Company news ready")
    yield {
        "account_id": account_id,
        "company_name": company_name,
        "domain": domain,
        "summary": summary_text,
        "sources": sources,
        "fresh_sources": fresh_sources,
        "sec_filings": sec_filings,
        "public_signals": public_signals,
        "search_query": search_query,
        "provider": "multi_source",
        "generated_at": generated_at,
        "cached_at": generated_at,
    }


async def _read_cached_company_news(
    *,
    account_id: str,
    company_name: str,
    domain: str | None,
) -> dict[str, Any] | None:
    try:
        cached = await read_account_field(account_id, "company_news", tool_name="company_news")
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached company news for {account_id}: {e}")
        return None
    if not cached:
        return None

    try:
        parsed = json.loads(cached)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None

    try:
        generated_at = await read_account_field(
            account_id,
            "company_news_generated_at",
            tool_name="company_news",
        )
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached company news timestamp for {account_id}: {e}")
        return None
    generated_at = generated_at or parsed.get("generated_at")
    if not _is_cache_fresh(generated_at, max_age_days=COMPANY_NEWS_CACHE_MAX_AGE_DAYS):
        return None

    return {
        "account_id": parsed.get("account_id") or account_id,
        "company_name": parsed.get("company_name") or company_name,
        "domain": parsed.get("domain") or domain,
        "summary": summary.strip(),
        "sources": parsed.get("sources", []),
        "fresh_sources": parsed.get("fresh_sources", []),
        "sec_filings": parsed.get("sec_filings", []),
        "public_signals": parsed.get("public_signals", {}),
        "search_query": parsed.get("search_query", ""),
        "provider": parsed.get("provider", "multi_source"),
        "generated_at": generated_at or "",
        "cached_at": generated_at or "",
        "cached": True,
    }


async def _fetch_company_news_sources(
    *,
    company_name: str,
    domain: str | None,
    search_query: str,
) -> dict[str, Any]:
    source_coroutines = {
        "web_search": search_web_text(
            query=search_query,
            num_results=COMPANY_NEWS_WEB_RESULTS,
            include_metadata=True,
        ),
        "newsapi": fetch_company_news_newsapi(
            company_name=company_name,
            lookback_days=30,
            max_results=COMPANY_NEWS_NEWSAPI_RESULTS,
        ),
        "sec": fetch_company_filings_sec(company_name=company_name, company_domain=domain),
        "x": search_company_x_mentions(company_name=company_name, max_results=COMPANY_NEWS_SOCIAL_RESULTS),
        "reddit": search_company_reddit(
            company_name=company_name,
            time_filter="month",
            limit=COMPANY_NEWS_SOCIAL_RESULTS,
        ),
        "job_postings": search_company_job_postings(
            company_name=company_name,
            domain_or_url=domain,
            posted_within_days=90,
            limit=COMPANY_NEWS_JOB_RESULTS,
        ),
        "technology_stack": _fetch_technology_signals(domain),
    }

    tasks = {
        name: asyncio.create_task(
            _run_source_with_timeout(
                name,
                coroutine,
                timeout=COMPANY_NEWS_SOURCE_TIMEOUTS_SECONDS.get(name, 10.0),
            )
        )
        for name, coroutine in source_coroutines.items()
    }
    done, pending = await asyncio.wait(
        tasks.values(),
        timeout=COMPANY_NEWS_SOURCE_TOTAL_TIMEOUT_SECONDS,
    )

    results: dict[str, Any] = {}
    task_names = {task: name for name, task in tasks.items()}
    for task in done:
        name = task_names[task]
        if task.cancelled():
            results[name] = TimeoutError(f"{name} was cancelled")
            continue
        exc = task.exception()
        if exc is not None:
            results[name] = exc
        else:
            results[name] = task.result()

    for task in pending:
        name = task_names[task]
        task.cancel()
        results[name] = TimeoutError(f"{name} timed out after {COMPANY_NEWS_SOURCE_TOTAL_TIMEOUT_SECONDS:.0f}s")

    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    for name in source_coroutines:
        results.setdefault(name, TimeoutError(f"{name} did not complete"))

    return results


async def _run_source_with_timeout(name: str, coroutine: Any, *, timeout: float) -> Any:
    try:
        return await asyncio.wait_for(coroutine, timeout=timeout)
    except TimeoutError:
        return TimeoutError(f"{name} timed out after {timeout:.0f}s")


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
    redacted = redact_value(signals, max_depth=5, max_items=75, max_string=1_000)
    return redacted if isinstance(redacted, dict) else signals


def _list_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _extract_newsapi_articles(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, BaseException) or not isinstance(result, dict) or not result.get("success"):
        return []
    articles = []
    for article in _list_value(result.get("articles"))[:5]:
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
    for post in _list_value(result.get("posts"))[:5]:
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
    for post in _list_value(result.get("posts"))[:5]:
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
    for job in _list_value(result.get("jobs"))[:10]:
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
        "active_technologies": _list_value(result.get("active_technologies"))[:20],
        "historical_technologies": _list_value(result.get("historical_technologies"))[:10],
        "categories": _list_value(result.get("categories"))[:10],
        "used_live_detection": result.get("used_live_detection"),
    }


def _extract_signal_errors(results: dict[str, Any]) -> list[dict[str, str]]:
    errors = []
    for source, result in results.items():
        if isinstance(result, BaseException):
            errors.append({"source": source, "error": redact_text(str(result), max_chars=500)})
        elif isinstance(result, dict) and not result.get("success"):
            error = result.get("error")
            if isinstance(error, str) and error:
                errors.append({"source": source, "error": redact_text(error, max_chars=500)})
    return errors


def _collect_fresh_sources(
    web_result: dict[str, Any],
    sec_filings: list[dict[str, Any]],
    public_signals: dict[str, Any],
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []

    for item in web_result.get("results", [])[:COMPANY_NEWS_FRESH_SOURCE_LIMIT]:
        if not isinstance(item, dict):
            continue
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        source_url = metadata.get("source_url") or _first_value(metadata.get("source_urls"))
        source_title = metadata.get("source_title") or "Web search result"
        sources.append(
            _fresh_source(
                title=source_title,
                url=source_url,
                snippet=preview_text(item.get("content"), max_chars=500),
                published_date=metadata.get("source_date"),
                source_type="web_search",
            )
        )

    for article in public_signals.get("newsapi_articles") or []:
        if not isinstance(article, dict):
            continue
        sources.append(
            _fresh_source(
                title=article.get("title") or "News article",
                url=article.get("url"),
                snippet=article.get("description"),
                published_date=article.get("published_at"),
                source_type="newsapi",
            )
        )

    for filing in sec_filings:
        if not isinstance(filing, dict):
            continue
        form_type = filing.get("form_type") or "SEC filing"
        sources.append(
            _fresh_source(
                title=f"{form_type} filing",
                url=filing.get("filing_url"),
                snippet=f"{form_type} filed {filing.get('filing_date') or 'unknown date'}",
                published_date=filing.get("filing_date"),
                source_type="sec",
            )
        )

    for post in public_signals.get("x_posts") or []:
        if not isinstance(post, dict):
            continue
        author = post.get("author") if isinstance(post.get("author"), dict) else {}
        username = author.get("username") or "X post"
        sources.append(
            _fresh_source(
                title=f"X post by {username}",
                url=post.get("url"),
                snippet=post.get("text"),
                published_date=post.get("created_at"),
                source_type="x",
            )
        )

    for post in public_signals.get("reddit_posts") or []:
        if not isinstance(post, dict):
            continue
        sources.append(
            _fresh_source(
                title=post.get("title") or "Reddit discussion",
                url=post.get("permalink") or post.get("url"),
                snippet=post.get("selftext"),
                published_date=post.get("created_at"),
                source_type="reddit",
            )
        )

    for job in public_signals.get("job_postings") or []:
        if not isinstance(job, dict):
            continue
        sources.append(
            _fresh_source(
                title=job.get("title") or "Public job posting",
                url=job.get("url"),
                snippet=f"{job.get('source_domain') or 'job source'}; {job.get('location') or 'location not listed'}",
                published_date=job.get("date_posted"),
                source_type="job_posting",
            )
        )

    return _dedupe_and_sort_fresh_sources(sources)[:COMPANY_NEWS_FRESH_SOURCE_LIMIT]


def _fresh_source(
    *,
    title: Any,
    url: Any,
    snippet: Any,
    published_date: Any,
    source_type: str,
) -> dict[str, Any]:
    return {
        "title": str(title or "").strip(),
        "url": str(url or "").strip(),
        "snippet": preview_text(snippet, max_chars=500) or "",
        "published_date": str(published_date or "").strip() or None,
        "source_type": source_type,
    }


def _dedupe_and_sort_fresh_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        title = source.get("title")
        url = source.get("url")
        if not title and not url:
            continue
        key = str(url or f"{source.get('source_type')}:{title}:{source.get('published_date')}").lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(source)

    return sorted(
        deduped,
        key=lambda source: _source_datetime(source.get("published_date")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )


def _normalize_sources_with_freshness(
    sources: list[dict[str, Any]],
    fresh_sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    fresh_by_url = {source.get("url"): source for source in fresh_sources if source.get("url")}
    normalized: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for source in sources:
        if not isinstance(source, dict):
            continue
        url = str(source.get("url") or "").strip()
        fresh = fresh_by_url.get(url, {})
        normalized_source = {
            "title": str(source.get("title") or fresh.get("title") or "Source").strip(),
            "url": url,
            "snippet": str(source.get("snippet") or fresh.get("snippet") or "").strip(),
            "published_date": source.get("published_date") or fresh.get("published_date"),
        }
        normalized.append(normalized_source)
        if url:
            seen_urls.add(url)

    for fresh in fresh_sources:
        url = fresh.get("url") or ""
        if url and url in seen_urls:
            continue
        normalized.append(
            {
                "title": fresh.get("title") or "Source",
                "url": url,
                "snippet": fresh.get("snippet") or "",
                "published_date": fresh.get("published_date"),
            }
        )
        if url:
            seen_urls.add(url)
        if len(normalized) >= COMPANY_NEWS_FRESH_SOURCE_LIMIT:
            break

    return normalized[:COMPANY_NEWS_FRESH_SOURCE_LIMIT]


def _first_value(value: Any) -> Any:
    if isinstance(value, list | tuple) and value:
        return value[0]
    return value


def _source_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None

    candidate = value.strip()
    if not candidate:
        return None
    if candidate.upper().endswith("Z"):
        candidate = f"{candidate[:-1]}+00:00"

    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed = datetime.strptime(candidate[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_cache_fresh(generated_at: Any, *, max_age_days: int) -> bool:
    generated_at_dt = _parse_cache_timestamp(generated_at)
    if generated_at_dt is None:
        return False
    return datetime.now(timezone.utc) - generated_at_dt <= timedelta(days=max_age_days)


def _parse_cache_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if candidate.upper().endswith("Z"):
        candidate = f"{candidate[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# LLM synthesis helpers
# ---------------------------------------------------------------------------


def _build_synthesis_input(
    company_name: str,
    web_result: dict[str, Any],
    sec_filings: list[dict[str, Any]],
    public_signals: dict[str, Any] | None = None,
    fresh_sources: list[dict[str, Any]] | None = None,
) -> str:
    sections: list[str] = [f"Research data for {company_name}:\n"]

    if fresh_sources:
        sections.append("## Source Freshness Priority\n")
        for source in fresh_sources[:COMPANY_NEWS_FRESH_SOURCE_LIMIT]:
            title = source.get("title") or "Untitled source"
            source_type = source.get("source_type") or "source"
            published = source.get("published_date") or "Unknown date"
            url = source.get("url") or ""
            sections.append(f"- {published}; {source_type}: {title}")
            if url:
                sections.append(f"  URL: {url}")
            if source.get("snippet"):
                sections.append(f"  {source['snippet']}")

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
        raise ToolError(
            "LLM returned an empty company news synthesis.",
            tool_name="company_news",
            error_type="PARSE_ERROR",
        )
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ToolError(
            "LLM returned malformed company news synthesis.",
            tool_name="company_news",
            error_type="PARSE_ERROR",
        ) from exc
    if not isinstance(parsed, dict):
        raise ToolError(
            "LLM returned malformed company news synthesis.",
            tool_name="company_news",
            error_type="PARSE_ERROR",
        )

    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ToolError(
            "LLM returned an incomplete company news synthesis.",
            tool_name="company_news",
            error_type="PARSE_ERROR",
        )

    raw_sources = parsed.get("sources")
    if not isinstance(raw_sources, list):
        raise ToolError(
            "LLM returned company news sources in an invalid format.",
            tool_name="company_news",
            error_type="PARSE_ERROR",
        )

    sources = []
    for source in raw_sources:
        if not isinstance(source, dict):
            continue
        normalized_source = _normalize_synthesis_source(source)
        if normalized_source["title"] or normalized_source["url"] or normalized_source["snippet"]:
            sources.append(normalized_source)
    return summary.strip(), sources


def _normalize_synthesis_source(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": str(source.get("title") or "").strip(),
        "url": str(source.get("url") or "").strip(),
        "snippet": str(source.get("snippet") or "").strip(),
        "published_date": source.get("published_date") if source.get("published_date") else None,
    }


def _truncate_synthesis_input(text: str, max_chars: int = SYNTHESIS_INPUT_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_SYNTHESIS_TRUNCATION_NOTICE):
        return text[:max_chars]
    return f"{text[: max_chars - len(_SYNTHESIS_TRUNCATION_NOTICE)].rstrip()}{_SYNTHESIS_TRUNCATION_NOTICE}"
