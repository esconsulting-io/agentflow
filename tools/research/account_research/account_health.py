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
from framework.utils.graphql_helper import execute_graphql
from tools.research.account_research._contracts import AccountId, require_account_id

_TOOL_NAME = "get_account_health"
_VALID_RISK_LEVELS = {"low", "medium", "high"}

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


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Health",
    tags=["account", "health", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="presentation_chart_bar",
)
async def get_account_health(
    account_id: AccountId,
) -> dict[str, Any]:
    """
    Fetch the health assessment for an account.

    Returns risk level, health score, assessment text, signals, and risk factors.
    Emit the result as an ``<account_health ref="CACHE_ID" />`` artifact tag.

    Args:
        account_id: The Syncly account ID.
    """
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)
    health_data = await execute_graphql(
        "AccountHealth",
        ACCOUNT_HEALTH_QUERY,
        {"accountId": account_id},
        tool_name=_TOOL_NAME,
    )

    health = (health_data or {}).get("accountHealth")
    if not health:
        raise ToolError(
            f"No health data returned for account {account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        )
    if not isinstance(health, dict):
        raise ToolError(
            f"Health data for account {account_id} had an invalid shape.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )

    risk_level = health.get("riskLevel")
    health_score = health.get("healthScore")
    assessment = health.get("assessment")
    cached_at = health.get("cachedAt")
    signals = health.get("signals")
    risk_factors = health.get("riskFactors")
    if risk_level not in _VALID_RISK_LEVELS:
        raise ToolError(
            "Health payload is missing a valid riskLevel.", tool_name=_TOOL_NAME, error_type="INVALID_PAYLOAD"
        )
    if isinstance(health_score, bool) or not isinstance(health_score, int) or not 0 <= health_score <= 100:
        raise ToolError(
            "Health payload is missing a valid healthScore.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    if not isinstance(assessment, str) or not assessment:
        raise ToolError(
            "Health payload is missing assessment.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    if not isinstance(cached_at, str) or not cached_at:
        raise ToolError(
            "Health payload is missing cachedAt.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    if not isinstance(signals, list) or not all(
        isinstance(signal, dict)
        and isinstance(signal.get("name"), str)
        and isinstance(signal.get("value"), str)
        and isinstance(signal.get("status"), str)
        for signal in signals
    ):
        raise ToolError(
            "Health payload signals must be complete objects.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    if not isinstance(risk_factors, list) or not all(
        isinstance(risk_factor, dict)
        and isinstance(risk_factor.get("label"), str)
        and isinstance(risk_factor.get("severity"), str)
        for risk_factor in risk_factors
    ):
        raise ToolError(
            "Health payload riskFactors must be complete objects.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )

    return {
        "account_id": account_id,
        "risk_level": risk_level,
        "health_score": health_score,
        "assessment": assessment,
        "signals": [{"name": s.get("name"), "value": s.get("value"), "status": s.get("status")} for s in signals],
        "risk_factors": [{"label": rf.get("label"), "severity": rf.get("severity")} for rf in risk_factors],
        "cached_at": cached_at,
    }
