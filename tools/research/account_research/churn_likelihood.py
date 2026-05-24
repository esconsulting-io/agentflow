"""
Churn likelihood tool backed by the Core API's saved churn model scores.

The API training pipeline writes the latest account-level score to
``synclyAccount.metrics.churnLikelihood``. This tool reads that payload through
GraphQL and returns the same snake_case shape consumed by the SPA table cell and
the dedicated AgentFlow artifact.
"""

from __future__ import annotations

from math import isfinite
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql
from tools.research.account_research._contracts import AccountId, require_account_id

_TOOL_NAME = "get_churn_likelihood"
ACCOUNT_CHURN_LIKELIHOOD_QUERY = """\
query AccountChurnLikelihood($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    accountId
    accountName
    website
    metrics
    updatedAt
  }
}"""

_VALID_RISK_BANDS = {"low", "medium", "high"}


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Churn Likelihood",
    tags=["account", "churn", "intelligence", "artifact", "graphql"],
    group="Account Intelligence",
    icon="presentation_chart_bar",
)
async def get_churn_likelihood(
    account_id: AccountId,
) -> dict[str, Any]:
    """
    Fetch the saved churn likelihood score for an account.

    Returns a 0-100 score, risk band, contributing factors, a 12-week
    trajectory, and a short trend summary. Emit the result as a
    ``<churn_likelihood ref="CACHE_ID" />`` artifact tag.

    Args:
        account_id: The Syncly account ID.
    """
    account_id = require_account_id(account_id, tool_name=_TOOL_NAME)

    response = await execute_graphql(
        "AccountChurnLikelihood",
        ACCOUNT_CHURN_LIKELIHOOD_QUERY,
        {"accountId": account_id},
        tool_name=_TOOL_NAME,
    )

    account = (response or {}).get("synclyAccount")
    if not account:
        raise ToolError(
            f"No account found for account_id={account_id}.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
        )

    metrics = account.get("metrics") if isinstance(account, dict) else None
    payload = metrics.get("churnLikelihood") if isinstance(metrics, dict) else None
    if not isinstance(payload, dict):
        raise ToolError(
            "No churn likelihood score is saved for this account yet. "
            "Train the churn model and let inference sync scores before requesting the artifact.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
            details={"account_id": account_id},
        )

    return _build_payload(account_id, account, payload)


def _build_payload(
    account_id: str,
    account: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    returned_account_id = require_account_id(account.get("accountId"), tool_name=_TOOL_NAME)
    score = _require_score(payload.get("churn_score"))
    risk_band = payload.get("risk_band")
    if risk_band not in _VALID_RISK_BANDS:
        raise ToolError(
            "Saved churn likelihood payload is missing a valid risk_band.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
            details={"account_id": account_id, "risk_band": risk_band},
        )

    trajectory = _require_score_list(payload.get("trajectory"), field_name="trajectory")
    summary = _build_summary(risk_band, trajectory)

    cached_at = payload.get("cached_at")
    if not isinstance(cached_at, str) or not cached_at:
        raise ToolError(
            "Saved churn likelihood payload is missing cached_at.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
            details={"account_id": account_id},
        )

    model_uuid = payload.get("model_uuid")
    if not isinstance(model_uuid, str) or not model_uuid:
        raise ToolError(
            "Saved churn likelihood payload is missing model_uuid.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
            details={"account_id": account_id},
        )

    return {
        "account_id": returned_account_id,
        "account_name": account.get("accountName"),
        "website": account.get("website"),
        "churn_score": score,
        "risk_band": risk_band,
        "factors": _require_factor_list(payload.get("factors")),
        "trajectory": trajectory,
        "thresholds": _require_thresholds(payload.get("thresholds")),
        "summary": summary,
        "model_uuid": model_uuid,
        "cached_at": cached_at,
    }


def _require_score(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        raise ToolError(
            "Saved churn likelihood payload is missing a numeric churn_score.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    score = float(value)
    if not 0 <= score <= 100:
        raise ToolError(
            "Saved churn likelihood payload churn_score must be between 0 and 100.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    return round(score)


def _require_score_list(value: Any, *, field_name: str) -> list[int]:
    if not isinstance(value, list):
        raise ToolError(
            f"Saved churn likelihood payload {field_name} must be a list of scores.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    numbers: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not isfinite(float(item)):
            raise ToolError(
                f"Saved churn likelihood payload {field_name} must contain numeric scores.",
                tool_name=_TOOL_NAME,
                error_type="INVALID_PAYLOAD",
            )
        score = float(item)
        if not 0 <= score <= 100:
            raise ToolError(
                f"Saved churn likelihood payload {field_name} scores must be between 0 and 100.",
                tool_name=_TOOL_NAME,
                error_type="INVALID_PAYLOAD",
            )
        numbers.append(round(score))
    return numbers


def _require_factor_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ToolError(
            "Saved churn likelihood payload factors must be a list.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    if not all(isinstance(factor, dict) for factor in value):
        raise ToolError(
            "Saved churn likelihood payload factors must contain objects.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    return [dict(factor) for factor in value]


def _require_thresholds(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ToolError(
            "Saved churn likelihood payload thresholds must be an object.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )

    low_raw = value.get("low_max")
    medium_raw = value.get("medium_max")
    if (
        isinstance(low_raw, bool)
        or isinstance(medium_raw, bool)
        or not isinstance(low_raw, (int, float))
        or not isinstance(medium_raw, (int, float))
    ):
        raise ToolError(
            "Saved churn likelihood payload thresholds must be numeric.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )

    low = float(low_raw)
    medium = float(medium_raw)
    if not isfinite(low) or not isfinite(medium) or not 0 < low < medium < 1:
        raise ToolError(
            "Saved churn likelihood payload thresholds must satisfy 0 < low_max < medium_max < 1.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )

    return {"low_max": low, "medium_max": medium}


def _build_summary(risk_band: str, trajectory: list[int]) -> str:
    if len(trajectory) < 2:
        return f"Risk is {risk_band.title()} based on the latest saved churn model score."

    delta = trajectory[-1] - trajectory[0]
    if delta > 5:
        movement = "climbing"
    elif delta < -5:
        movement = "falling"
    else:
        movement = "holding steady"

    return f"Risk is {risk_band.title()} and {movement} - {delta:+d} points over the last {len(trajectory)} weeks."
