from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool

_MODEL_VISIBLE_SOURCE_LIMIT = 3


def _summarize_sources(raw_sources: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_sources, list):
        return []

    sources: list[dict[str, Any]] = []
    for raw_source in raw_sources:
        if not isinstance(raw_source, dict):
            continue
        title = raw_source.get("title")
        url = raw_source.get("url")
        published_date = raw_source.get("published_date")
        if not isinstance(title, str) or not title.strip():
            continue
        if not isinstance(url, str) or not url.strip():
            continue
        sources.append(
            {
                "title": title,
                "url": url,
                "published_date": published_date if isinstance(published_date, str) else None,
            }
        )
        if len(sources) == _MODEL_VISIBLE_SOURCE_LIMIT:
            break
    return sources


@artifact(
    artifact_type="company_news",
    label="Company News",
    icon="newspaper",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=True,
    stream_progress=True,
    progress_updates=(
        ("account", "Loading company details..."),
        ("research", "Searching news, filings, and public signals..."),
        ("synthesis", "Synthesizing the company digest..."),
        ("sources", "Preparing source links..."),
    ),
    display_mode="panel",
    description=(
        "Company news digest synthesized from web search, NewsAPI, SEC filings, X, Reddit, "
        "job postings, and technology signals. Surface it by emitting the ref tag after the "
        "company_news tool returns a cache_id; use when the user wants recent news on a company."
    ),
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Company News:** `<company_news ref="CACHE_ID" />` - emit after the `company_news` tool returns a cache_id.
    Use only for the cached company-news digest payload; do not hand-author source lists or news JSON.
    """
    summary_text = result.get("summary", "")
    raw_company = result.get("company_name")
    company = raw_company.strip() if isinstance(raw_company, str) and raw_company.strip() else None
    title = f"{company} news" if company else "Company news"
    # Separate caps for the two audiences: the agent reads the 200-char
    # ``summary_preview`` on replay; the chip subtitle only shows the first
    # 80 chars of the raw text.
    summary_preview = summary_text[:200]
    subtitle = summary_text[:80] if summary_text else None
    return {
        "title": title,
        "subtitle": subtitle,
        "account_id": result.get("account_id"),
        "company_name": company,
        "summary_preview": summary_preview,
        "source_count": len(result.get("sources", [])),
        "generated_at": result.get("generated_at"),
        "cached": result.get("cached") is True,
        "sources": _summarize_sources(result.get("sources", [])),
    }


register_cached_tool(tool_name="company_news", summarizer=summarize)
