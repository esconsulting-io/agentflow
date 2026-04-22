from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    type="company_news",
    label="Company News",
    icon="newspaper",
    default_status="Done",
    streaming_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Company news digest synthesized from web search + SEC filings by the company_news tool.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Company News:**
    `<company_news ref="CACHE_ID" />` — emit after `company_news` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    summary_text = result.get("summary", "")
    return {
        "account_id": result.get("account_id"),
        "company_name": result.get("company_name"),
        "summary_preview": summary_text[:200] if isinstance(summary_text, str) else "",
        "source_count": len(result.get("sources", [])),
    }


register_cached_tool(tool_name="company_news", summarizer=summarize)
