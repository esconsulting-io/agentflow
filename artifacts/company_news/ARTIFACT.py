from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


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
        "job postings, and technology signals by the company_news tool."
    ),
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Company News:**
    `<company_news ref="CACHE_ID" />` — emit after `company_news` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    summary_text = result.get("summary", "") if isinstance(result.get("summary"), str) else ""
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
    }


register_cached_tool(tool_name="company_news", summarizer=summarize)
