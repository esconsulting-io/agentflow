"""
Churn likelihood tool backed by the Core API's saved churn model scores.

The API training pipeline writes the latest account-level score to
``synclyAccount.metrics.churnLikelihood``. This tool reads that payload through
GraphQL and returns the same snake_case shape consumed by the SPA table cell and
the dedicated AgentFlow artifact.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from math import isfinite
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql

_TOOL_NAME = "get_churn_likelihood"
_DEFAULT_THRESHOLDS = {"low_max": 0.333, "medium_max": 0.666}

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
    account_id: str,
) -> dict[str, Any]:
    """
    Fetch the saved churn likelihood score for an account.

    Returns a 0-100 score, risk band, contributing factors, a 12-week
    trajectory, and a short trend summary. Emit the result as a
    ``<churn_likelihood ref="CACHE_ID" />`` artifact tag.

    Args:
        account_id: The Syncly account ID.
    """
    if not isinstance(account_id, str) or not account_id.strip():
        raise ToolError("account_id is required.", tool_name=_TOOL_NAME, error_type="INVALID_ARGUMENT")
    account_id = account_id.strip()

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

    metrics = _coerce_mapping(account.get("metrics")) if isinstance(account, dict) else None
    payload = (
        _coerce_mapping(_first_present(metrics, "churnLikelihood", "churn_likelihood"))
        if isinstance(metrics, dict)
        else None
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "No churn likelihood score is saved for this account yet. "
            "Train the churn model and let inference sync scores before requesting the artifact.",
            tool_name=_TOOL_NAME,
            error_type="NOT_FOUND",
            details={"account_id": account_id},
        )

    return _normalize_payload(account_id, account, payload)


def _coerce_mapping(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _first_present(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _normalize_payload(
    account_id: str,
    account: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    score = _coerce_score(_first_present(payload, "churn_score", "churnScore"))
    risk_band = _first_present(payload, "risk_band", "riskBand")
    if risk_band not in _VALID_RISK_BANDS:
        raise ToolError(
            "Saved churn likelihood payload is missing a valid risk_band.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
            details={"account_id": account_id, "risk_band": risk_band},
        )

    trajectory = _coerce_number_list(payload.get("trajectory"))
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = _build_summary(risk_band, trajectory)

    cached_at = _first_present(payload, "cached_at", "cachedAt")
    if not isinstance(cached_at, str) or not cached_at:
        cached_at = account.get("updatedAt") or datetime.now(UTC).isoformat()

    return {
        "account_id": account.get("accountId") or account_id,
        "account_name": account.get("accountName"),
        "website": account.get("website"),
        "churn_score": score,
        "risk_band": risk_band,
        "factors": _coerce_factor_list(payload.get("factors")),
        "trajectory": trajectory,
        "thresholds": _coerce_thresholds(payload.get("thresholds")),
        "summary": summary,
        "model_uuid": _first_present(payload, "model_uuid", "modelUuid"),
        "cached_at": cached_at,
    }


def _coerce_score(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        raise ToolError(
            "Saved churn likelihood payload is missing a numeric churn_score.",
            tool_name=_TOOL_NAME,
            error_type="INVALID_PAYLOAD",
        )
    return round(max(0, min(100, float(value))))


def _coerce_number_list(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    numbers: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not isfinite(float(item)):
            continue
        numbers.append(round(max(0, min(100, float(item)))))
    return numbers


def _coerce_factor_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [factor for factor in value if isinstance(factor, dict)]


def _coerce_thresholds(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        return dict(_DEFAULT_THRESHOLDS)

    low_raw = value.get("low_max")
    medium_raw = value.get("medium_max")
    if isinstance(low_raw, bool) or isinstance(medium_raw, bool):
        return dict(_DEFAULT_THRESHOLDS)

    try:
        low = float(low_raw)
        medium = float(medium_raw)
    except (TypeError, ValueError):
        return dict(_DEFAULT_THRESHOLDS)

    if not isfinite(low) or not isfinite(medium) or not 0 < low < medium < 1:
        return dict(_DEFAULT_THRESHOLDS)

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
