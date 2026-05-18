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
    description="Thread replies loaded from a Slack tool result.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Slack Thread History:**
    `<slack_thread_history ref="CACHE_ID" />` — use this after fetching thread replies. When the tool result includes a `cache_id`, emit the self-closing ref tag. The system resolves the full payload automatically.
    For small uncached results, wrap the full JSON payload: `<slack_thread_history>{...}</slack_thread_history>`
    To revise: add `id="art_xxx"` attribute.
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
