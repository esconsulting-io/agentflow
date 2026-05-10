from typing import Any

from artifacts._activity_timeline_shared import summarize_activity_timeline
from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="opportunity_activity_timeline",
    label="Opportunity Activity Timeline",
    icon="calendar",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Interleaved email + meeting timeline for an opportunity's parent account, produced by the get_opportunity_activity_timeline tool.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Opportunity Activity Timeline:**
    `<opportunity_activity_timeline ref="CACHE_ID" />` — emit after `get_opportunity_activity_timeline` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    return {"title": "Opportunity activity timeline", **summarize_activity_timeline(result)}


register_cached_tool(tool_name="get_opportunity_activity_timeline", summarizer=summarize)
