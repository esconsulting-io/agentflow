from typing import Any

from framework.artifacts import artifact


@artifact(
    type="slack_thread_history",
    label="Slack Thread History",
    icon="chat",
    default_status="Loaded",
    streaming_status="Loading",
    description="Thread replies loaded from a Slack tool result.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Slack Thread History:**
    `<slack_thread_history ref="CACHE_ID" />` — use this after fetching thread replies. When the tool result includes a `cache_id`, emit the self-closing ref tag. The system resolves the full payload automatically.
    For small uncached results, wrap the full JSON payload: `<slack_thread_history>{...}</slack_thread_history>`
    To revise: add `id="art_xxx"` attribute.
    """
    items = result.get("messages", [])
    return {
        "total": len(items),
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }
