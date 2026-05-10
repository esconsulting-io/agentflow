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
    description="Account health assessment produced by the get_account_health tool.",
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Account Health:**
    `<account_health ref="CACHE_ID" />` — emit after `get_account_health` returns. The tool result carries a
    `cache_id`; the self-closing ref tag resolves to the full payload at render time.
    If the summary is insufficient, call `get_cached_result(cache_id="CACHE_ID")`; still render with the same ref tag.
    To revise: add `id="art_xxx"` attribute.
    """
    risk_level = result.get("risk_level")
    health_score = result.get("health_score")
    signals = result.get("signals") if isinstance(result.get("signals"), list) else []
    risk_factors = result.get("risk_factors") if isinstance(result.get("risk_factors"), list) else []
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
        "cached_at": result.get("cached_at"),
        "signal_count": len(signals),
        "risk_factor_count": len(risk_factors),
    }


register_cached_tool(tool_name="get_account_health", summarizer=summarize)
