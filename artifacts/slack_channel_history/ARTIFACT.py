from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="slack_channel_history",
    label="Slack Channel History",
    icon="chat",
    default_status="Loaded",
    in_progress_status="Loading",
    supports_streaming=False,
    display_mode="canvas",
    description="Channel history loaded from a Slack tool result.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Slack Channel History:**
    `<slack_channel_history ref="CACHE_ID" />` — use this after fetching channel history. When the tool result includes a `cache_id`, emit the self-closing ref tag. The system resolves the full payload automatically.
    For small uncached results, wrap the full JSON payload: `<slack_channel_history>{...}</slack_channel_history>`
    To revise: add `id="art_xxx"` attribute.
    """
    items = result.get("messages", [])
    total = len(items)
    return {
        "title": "Slack channel history",
        "subtitle": f"{total} message{'s' if total != 1 else ''}",
        "total": total,
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }
