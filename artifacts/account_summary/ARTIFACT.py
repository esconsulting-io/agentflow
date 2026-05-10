from typing import Any

from artifacts._recommendation_task_actions import RECOMMENDATION_TASK_CREATED_ACTIONS
from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="account_summary",
    label="Account Summary",
    icon="document_text",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=True,
    stream_progress=True,
    progress_updates=(
        ("context", "Loading account context..."),
        ("analysis", "Synthesizing account activity..."),
        ("recommendations", "Drafting recommendations..."),
        ("polish", "Finalizing the briefing..."),
    ),
    display_mode="panel",
    description="Structured account briefing with recommendations produced by the account_summary tool.",
    actions=RECOMMENDATION_TASK_CREATED_ACTIONS,
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Account Summary:**
    `<account_summary ref="CACHE_ID" />` — emit after `account_summary` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    recs = result.get("recommendations", [])
    summary_text = result.get("summary", "") if isinstance(result.get("summary"), str) else ""
    raw_name = result.get("account_name")
    account_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    title = f"{account_name} summary" if account_name else "Account summary"
    # Separate caps for the two audiences: the agent reads the 200-char
    # ``summary_preview`` on replay; the chip subtitle only shows the first
    # 80 chars of the raw text.
    summary_preview = summary_text[:200]
    subtitle = summary_text[:80] if summary_text else None
    return {
        "title": title,
        "subtitle": subtitle,
        "account_id": result.get("account_id"),
        "account_name": account_name,
        "summary_preview": summary_preview,
        "recommendation_count": len(recs),
        "recommendation_types": [r.get("type") for r in recs if isinstance(r, dict) and r.get("type")],
    }


register_cached_tool(tool_name="account_summary", summarizer=summarize)
