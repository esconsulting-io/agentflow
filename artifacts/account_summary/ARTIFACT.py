from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    type="account_summary",
    label="Account Summary",
    icon="document_text",
    default_status="Done",
    streaming_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Structured account briefing with recommendations produced by the account_summary tool.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Account Summary:**
    `<account_summary ref="CACHE_ID" />` — emit after `account_summary` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    recs = result.get("recommendations", [])
    summary_text = result.get("summary", "")
    return {
        "account_id": result.get("account_id"),
        "account_name": result.get("account_name"),
        "summary_preview": summary_text[:200] if isinstance(summary_text, str) else "",
        "recommendation_count": len(recs),
        "recommendation_types": [r.get("type") for r in recs if isinstance(r, dict) and r.get("type")],
    }


register_cached_tool(tool_name="account_summary", summarizer=summarize)
