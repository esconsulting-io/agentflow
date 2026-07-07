from typing import Any

from artifacts._recommendation_task_actions import RECOMMENDATION_TASK_CREATED_ACTIONS
from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="account_recommendations",
    label="Account Recommendations",
    icon="sparkles",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="The persisted set of recommended next actions for an account. Surface it by emitting the ref tag after generate_account_recommendations returns a cache_id; use when the user wants suggested plays for an account.",
    actions=RECOMMENDATION_TASK_CREATED_ACTIONS,
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Account Recommendations:** `<account_recommendations ref="CACHE_ID" />` - emit after
    `generate_account_recommendations` returns a cache_id. Use only for persisted recommended account actions; do not
    hand-author recommendation JSON.
    """
    recs = result.get("recommendations", [])
    total = len(recs)
    # An empty list is a successful "nothing to recommend" outcome (the account
    # data was too thin to ground a next action), not an error — say so plainly.
    summary: dict[str, Any] = {
        "title": "Recommendations",
        "subtitle": f"{total} item{'s' if total != 1 else ''}" if total else "Nothing to recommend right now",
        "account_id": result.get("account_id"),
        "total": total,
        "preview": [
            {"title": r.get("title"), "type": r.get("type"), "description": r.get("description")}
            for r in recs[:2]
            if isinstance(r, dict)
        ],
    }
    return summary


register_cached_tool(tool_name="generate_account_recommendations", summarizer=summarize)
