from typing import Any

from artifacts._activity_timeline_shared import summarize_activity_timeline
from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="account_activity_timeline",
    label="Account Activity Timeline",
    icon="calendar",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Chronological, interleaved email + meeting history for one account. Surface it by emitting the ref tag after get_account_activity_timeline returns a cache_id; use when the user wants to review an account's recent engagement.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Account Activity Timeline:** `<account_activity_timeline ref="CACHE_ID" />` - emit after
    `get_account_activity_timeline` returns a cache_id. Use only for the cached account timeline payload; do not
    hand-author timeline JSON or use this for non-account activity.
    """
    return {"title": "Account activity timeline", **summarize_activity_timeline(result)}


register_cached_tool(tool_name="get_account_activity_timeline", summarizer=summarize)
