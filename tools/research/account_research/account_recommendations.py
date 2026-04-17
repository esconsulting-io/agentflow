"""
Account recommendations tool for fetching cached recommendations.

Queries the Core API's ``accountSummary`` GraphQL endpoint for the
recommendations array. This is a lightweight read of previously generated
recommendations. For fresh generation, the agent should call
``account_summary`` instead.
"""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

ACCOUNT_RECOMMENDATIONS_QUERY = """\
query AccountRecommendations($accountId: ID!) {
  accountSummary(accountId: $accountId) {
    recommendations {
      title
      description
      type
      customType
      proposedAction
    }
    cachedAt
  }
}"""


def _summarize_account_recommendations(result: dict, _tool_name: str) -> dict:
    recs = result.get("recommendations", [])
    summary: dict[str, Any] = {
        "account_id": result.get("account_id"),
        "total": len(recs),
        "preview": [
            {"title": r.get("title"), "type": r.get("type"), "description": r.get("description")}
            for r in recs[:2]
            if isinstance(r, dict)
        ],
    }
    hint = result.get("hint")
    if hint:
        summary["hint"] = hint
    return summary


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Recommendations",
    tags=["account", "recommendations", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="sparkles",
    cache_ref=True,
    summarizer=_summarize_account_recommendations,
)
async def get_account_recommendations(
    account_id: str,
) -> dict[str, Any]:
    """
    Fetch cached recommendations for an account.

    Returns the recommendations array from the most recent account summary.
    Emit the result as an ``<account_recommendations ref="CACHE_ID" />`` artifact tag.

    For fresh recommendations, call ``account_summary`` instead — it runs
    the full LLM analysis and produces updated recommendations.

    Args:
        account_id: The Syncly account ID.
    """
    summary_data = await execute_graphql(
        "AccountRecommendations",
        ACCOUNT_RECOMMENDATIONS_QUERY,
        {"accountId": account_id},
        tool_name="get_account_recommendations",
    )

    summary = (summary_data or {}).get("accountSummary")
    if not summary or not summary.get("recommendations"):
        return {
            "account_id": account_id,
            "recommendations": [],
            "cached_at": "",
            "hint": "No cached recommendations found. Call account_summary to generate fresh recommendations first.",
        }

    return {
        "account_id": account_id,
        "recommendations": summary["recommendations"],
        "cached_at": summary.get("cachedAt", ""),
    }
