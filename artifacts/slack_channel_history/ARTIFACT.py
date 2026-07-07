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
    description="A rendered view of a Slack channel's message history. Surface it by emitting the ref tag when the tool result carries a cache_id, otherwise wrap the raw JSON payload inline in the same tag; use when the user wants to see a channel's recent messages.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Slack Channel History:** `<slack_channel_history ref="CACHE_ID" />` - emit after fetching Slack channel history
    when the tool result includes a cache_id. If the tool returns the raw payload without a cache_id, wrap that JSON in
    `<slack_channel_history>{...}</slack_channel_history>`. Do not hand-author message history.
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
