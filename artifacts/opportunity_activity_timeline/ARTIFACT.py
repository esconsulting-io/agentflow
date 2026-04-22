from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    type="opportunity_activity_timeline",
    label="Opportunity Activity Timeline",
    icon="calendar",
    default_status="Done",
    streaming_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Interleaved email + meeting timeline for an opportunity's parent account, produced by the get_opportunity_activity_timeline tool.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Opportunity Activity Timeline:**
    `<opportunity_activity_timeline ref="CACHE_ID" />` — emit after `get_opportunity_activity_timeline` returns. The tool result carries a `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    To revise: add `id="art_xxx"` attribute.
    """
    items = result.get("items", [])
    return {
        "scope": result.get("scope"),
        "scope_id": result.get("scope_id"),
        "total": result.get("total", len(items)),
        "types": result.get("types", []),
        "preview": [
            {"type": it.get("type"), "title": it.get("title"), "timestamp": it.get("timestamp")}
            for it in items[:3]
            if isinstance(it, dict)
        ],
    }


register_cached_tool(tool_name="get_opportunity_activity_timeline", summarizer=summarize)
