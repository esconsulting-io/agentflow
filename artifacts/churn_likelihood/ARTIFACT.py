from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="churn_likelihood",
    label="Churn Likelihood",
    icon="presentation_chart_bar",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Churn-likelihood assessment with the contributing risk factors. Surface it by emitting the ref tag after get_churn_likelihood returns a cache_id; use when the user asks about an account's churn risk.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Churn Likelihood:** `<churn_likelihood ref="CACHE_ID" />` - emit after `get_churn_likelihood` returns a
    cache_id. Use only for the cached churn-risk payload; do not hand-author churn scores or factor JSON.
    """
    churn_score = result.get("churn_score")
    risk_band = result.get("risk_band")
    subtitle_parts = []
    if risk_band:
        subtitle_parts.append(f"{risk_band} risk")
    if churn_score is not None:
        subtitle_parts.append(f"{churn_score}%")
    return {
        "title": "Churn Likelihood",
        "subtitle": " · ".join(subtitle_parts) if subtitle_parts else None,
        "account_id": result.get("account_id"),
        "churn_score": churn_score,
        "risk_band": risk_band,
        "factor_count": len(result.get("factors", [])),
    }


register_cached_tool(tool_name="get_churn_likelihood", summarizer=summarize)
