"""
Account health tool for fetching health assessment data.

Queries the Core API's ``accountHealth`` GraphQL endpoint and returns
a structured health snapshot including risk level, signals, and risk factors.
"""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

ACCOUNT_HEALTH_QUERY = """\
query AccountHealth($accountId: ID!) {
  accountHealth(accountId: $accountId) {
    riskLevel
    healthScore
    assessment
    signals {
      name
      value
      status
    }
    riskFactors {
      label
      severity
    }
    cachedAt
  }
}"""


def _summarize_account_health(result: dict, _tool_name: str) -> dict:
    return {
        "account_id": result.get("account_id"),
        "risk_level": result.get("risk_level"),
        "health_score": result.get("health_score"),
        "signal_count": len(result.get("signals", [])),
        "risk_factor_count": len(result.get("risk_factors", [])),
    }


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Health",
    tags=["account", "health", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="presentation_chart_bar",
    cache_ref=True,
    summarizer=_summarize_account_health,
)
async def get_account_health(
    account_id: str,
) -> dict[str, Any]:
    """
    Fetch the health assessment for an account.

    Returns risk level, health score, assessment text, signals, and risk factors.
    Emit the result as an ``<account_health ref="CACHE_ID" />`` artifact tag.

    Args:
        account_id: The Syncly account ID.
    """
    health_data = await execute_graphql(
        "AccountHealth",
        ACCOUNT_HEALTH_QUERY,
        {"accountId": account_id},
        tool_name="get_account_health",
    )

    health = (health_data or {}).get("accountHealth")
    if not health:
        raise ToolError(
            f"No health data returned for account {account_id}.",
            tool_name="get_account_health",
            error_type="NOT_FOUND",
        )

    signals = health.get("signals") or []
    risk_factors = health.get("riskFactors") or []

    return {
        "account_id": account_id,
        "risk_level": health.get("riskLevel", "unknown"),
        "health_score": health.get("healthScore", 0),
        "assessment": health.get("assessment", ""),
        "signals": [
            {"name": s.get("name"), "value": s.get("value"), "status": s.get("status")}
            for s in signals
            if isinstance(s, dict)
        ],
        "risk_factors": [
            {"label": rf.get("label"), "severity": rf.get("severity")} for rf in risk_factors if isinstance(rf, dict)
        ],
        "cached_at": health.get("cachedAt", ""),
    }
