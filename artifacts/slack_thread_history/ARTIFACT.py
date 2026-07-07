from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="slack_thread_history",
    label="Slack Thread History",
    icon="chat",
    default_status="Loaded",
    in_progress_status="Loading",
    supports_streaming=False,
    display_mode="canvas",
    description="A rendered view of a Slack thread's replies. Surface it by emitting the ref tag when the tool result carries a cache_id, otherwise wrap the raw JSON payload inline in the same tag; use when the user wants to see a thread's replies.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Slack Thread History:** `<slack_thread_history ref="CACHE_ID" />` - emit after fetching Slack thread replies
    when the tool result includes a cache_id. If the tool returns the raw payload without a cache_id, wrap that JSON in
    `<slack_thread_history>{...}</slack_thread_history>`. Do not hand-author thread replies.
    """
    items = result.get("messages", [])
    total = len(items)
    return {
        "title": "Slack thread history",
        "subtitle": f"{total} repl{'ies' if total != 1 else 'y'}",
        "total": total,
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }
