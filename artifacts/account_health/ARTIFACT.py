from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


@artifact(
    artifact_type="account_health",
    label="Account Health",
    icon="presentation_chart_bar",
    default_status="Done",
    in_progress_status="Analyzing",
    supports_streaming=False,
    display_mode="panel",
    description="Scored account-health assessment covering risk signals, engagement, and trajectory. Surface it by emitting the ref tag after get_account_health returns a cache_id; use when the user asks how an account is doing.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Account Health:** `<account_health ref="CACHE_ID" />` - emit after `get_account_health` returns a cache_id.
    Use only for the cached account-health payload; do not hand-author scores, signals, or risk-factor JSON.
    """
    risk_level = result.get("risk_level")
    health_score = result.get("health_score")
    signals = result.get("signals", [])
    risk_factors = result.get("risk_factors", [])
    subtitle_parts = []
    if risk_level:
        subtitle_parts.append(f"{risk_level} risk")
    if health_score is not None:
        subtitle_parts.append(f"score {health_score}")
    return {
        "title": "Account Health",
        "subtitle": " · ".join(subtitle_parts) if subtitle_parts else None,
        "account_id": result.get("account_id"),
        "risk_level": risk_level,
        "health_score": health_score,
        "assessment": result.get("assessment"),
        "signals": signals,
        "risk_factors": risk_factors,
        "generated_at": result.get("generated_at"),
        "signal_count": len(signals),
        "risk_factor_count": len(risk_factors),
    }


register_cached_tool(tool_name="get_account_health", summarizer=summarize)
