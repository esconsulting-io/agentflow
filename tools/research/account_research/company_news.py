"""
Company news tool for generating news digest artifacts.

Orchestrates multiple research sources (Perplexity web search, SEC filings)
in parallel, then synthesizes results via LLM into a structured digest.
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
from tools.research.account_research.sources.sec_edgar import fetch_company_filings_sec
from tools.research.search_web import _search_web_impl

logger = get_logger()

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

You will receive research data gathered from multiple sources (web search, SEC filings). \
Synthesize this into a unified company news digest.

Guidelines:
1. Focus on factual, verifiable information from reputable sources
2. Prioritize recent news (within the last 30 days when possible)
3. Include specific dates when available
4. Mention the source of key information
5. Organize by importance and recency
6. If SEC filings are available, highlight key financial disclosures
7. If no recent news is found, state that clearly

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
    Search for and summarize recent news about a company.

    Orchestrates multiple research sources in parallel (web search, SEC filings),
    then synthesizes results via LLM into a structured digest.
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
                        "search_query": parsed.get("search_query", ""),
                        "provider": parsed.get("provider", "perplexity"),
                        "generated_at": generated_at or "",
                        "cached": True,
                    }
                    return
            except (json.JSONDecodeError, TypeError):
                pass

    search_query = _build_search_query(company_name, domain)

    yield ToolProgress(phase="researching", status="Searching the web and checking SEC filings")
    web_result, sec_result = await asyncio.gather(
        _search_web_impl(query=search_query, num_results=5, include_metadata=True),
        fetch_company_filings_sec(company_name=company_name),
        return_exceptions=True,
    )

    if isinstance(web_result, BaseException):
        raise web_result

    sec_filings = _extract_sec_filings(sec_result)

    combined_text = _build_synthesis_input(company_name, web_result, sec_filings)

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
                "search_query": search_query,
                "provider": "perplexity",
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
        "search_query": search_query,
        "provider": "perplexity",
        "generated_at": generated_at,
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


# ---------------------------------------------------------------------------
# LLM synthesis helpers
# ---------------------------------------------------------------------------


def _build_synthesis_input(
    company_name: str,
    web_result: dict[str, Any],
    sec_filings: list[dict[str, Any]],
) -> str:
    sections: list[str] = [f"Research data for {company_name}:\n"]

    web_results = web_result.get("results", [])
    if web_results:
        sections.append("## Web Search Results\n")
        for item in web_results:
            if isinstance(item, dict):
                content = item.get("content", "")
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
                sections.append(item + "\n")

    if sec_filings:
        sections.append("\n## SEC Filings\n")
        for filing in sec_filings[:10]:
            form = filing.get("form_type", "")
            date = filing.get("filing_date", "")
            url = filing.get("filing_url", "")
            sections.append(f"- {form} filed {date}: {url}")

    return "\n".join(sections)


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
