"""
Churn likelihood tool returning deterministic mock churn data.

Picks a per-account RNG seeded by ``account_id`` so the same account always
gets the same payload across calls, then samples factors from a curated risk
and protective pool, generates a 12-week trajectory ending at the current
score, and writes a one-sentence trend summary.

There is no real model behind this yet — replace ``_mock_churn_payload`` with
a real model call when one is available.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import random
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


_RISK_FACTORS: list[dict[str, str]] = [
    {
        "name": "Logins dropped 60%",
        "explanation": "Logins dropped 60% in the last 30 days — usually a strong signal that users are disengaging.",
        "impact": "high",
    },
    {
        "name": "Champion left the company",
        "explanation": (
            "Their champion (VP Engineering) left the company this month. "
            "Without an internal advocate, renewals get harder."
        ),
        "impact": "high",
    },
    {
        "name": "Active user count dropped 40%",
        "explanation": (
            "Active user count dropped 40% over the last 60 days, concentrated in the team that uses the product most."
        ),
        "impact": "high",
    },
    {
        "name": "Support tickets tripled",
        "explanation": "Support ticket volume tripled this quarter, suggesting friction with the product.",
        "impact": "medium",
    },
    {
        "name": "NPS dropped 9 → 4",
        "explanation": "NPS dropped from 9 to 4 in the latest survey, signaling growing dissatisfaction.",
        "impact": "medium",
    },
    {
        "name": "Renewal in 45d, no sponsor",
        "explanation": "Renewal is 45 days out and no executive sponsor has been engaged yet.",
        "impact": "medium",
    },
    {
        "name": "Negative sentiment in recent emails",
        "explanation": "Sentiment turned negative in 5 of the last 7 customer emails.",
        "impact": "medium",
    },
    {
        "name": "Last QBR was 6 months ago",
        "explanation": "Last QBR was 6 months ago — typical cadence is quarterly, so the relationship has gone quiet.",
        "impact": "low",
    },
]

_PROTECTIVE_FACTORS: list[dict[str, str]] = [
    {
        "name": "Adopted automation feature",
        "explanation": "They adopted the new automation feature 2 weeks ago — typically a strong retention signal.",
        "impact": "low",
    },
    {
        "name": "Expansion conversation in pipeline",
        "explanation": (
            "An expansion conversation has been in the pipeline for 3 weeks, signaling continued investment."
        ),
        "impact": "medium",
    },
    {
        "name": "Upgraded to Pro last quarter",
        "explanation": "Upgraded to Pro tier last quarter — investing more in the product reduces churn risk.",
        "impact": "medium",
    },
    {
        "name": "Champion got promoted",
        "explanation": "Their champion was promoted to Director — increases their internal influence over the renewal.",
        "impact": "low",
    },
]

_IMPACT_RANGE: dict[str, tuple[int, int]] = {
    "high": (12, 22),
    "medium": (5, 11),
    "low": (2, 4),
}

_HIGH_RISK_THRESHOLD = 65
_MEDIUM_RISK_THRESHOLD = 30


def _band_for(score: int) -> str:
    if score >= _HIGH_RISK_THRESHOLD:
        return "high"
    if score >= _MEDIUM_RISK_THRESHOLD:
        return "medium"
    return "low"


def _summarize_churn_likelihood(result: dict, _tool_name: str) -> dict:
    return {
        "account_id": result.get("account_id"),
        "churn_score": result.get("churn_score"),
        "risk_band": result.get("risk_band"),
        "factor_count": len(result.get("factors", [])),
    }


@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Churn Likelihood",
    tags=["account", "churn", "intelligence", "artifact"],
    group="Account Intelligence",
    icon="presentation_chart_bar",
    cache_ref=True,
    summarizer=_summarize_churn_likelihood,
)
async def get_churn_likelihood(
    account_id: str,
) -> dict[str, Any]:
    """
    Estimate churn likelihood for an account.

    Returns a 0-100 score, risk band, contributing factors with signed
    contribution values, a 12-week trajectory, and a short trend summary.
    Emit the result as a ``<churn_likelihood ref="CACHE_ID" />`` artifact tag.

    Mock data: deterministic per ``account_id`` until a real model is wired in.

    Args:
        account_id: The Syncly account ID.
    """
    digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()
    seed = int(digest, 16) % (2**32)
    rng = random.Random(seed)
    return _mock_churn_payload(account_id, rng)


def _mock_churn_payload(account_id: str, rng: random.Random) -> dict[str, Any]:
    churn_score = rng.randint(15, 92)
    risk_band = _band_for(churn_score)

    if risk_band == "high":
        risk_count, protective_count = 5, 1
    elif risk_band == "medium":
        risk_count, protective_count = 3, 2
    else:
        risk_count, protective_count = 1, 3

    risk_pool = rng.sample(_RISK_FACTORS, k=risk_count)
    protective_pool = rng.sample(_PROTECTIVE_FACTORS, k=protective_count)

    factors: list[dict[str, Any]] = []
    for f in risk_pool:
        lo, hi = _IMPACT_RANGE[f["impact"]]
        factors.append(
            {
                "name": f["name"],
                "explanation": f["explanation"],
                "direction": "raises",
                "impact": f["impact"],
                "contribution": rng.randint(lo, hi),
            }
        )
    for f in protective_pool:
        lo, hi = _IMPACT_RANGE[f["impact"]]
        factors.append(
            {
                "name": f["name"],
                "explanation": f["explanation"],
                "direction": "lowers",
                "impact": f["impact"],
                "contribution": -rng.randint(lo, hi),
            }
        )
    factors.sort(key=lambda f: -abs(f["contribution"]))

    trajectory = _mock_trajectory(churn_score, rng)
    summary = _mock_summary(risk_band, trajectory)

    return {
        "account_id": account_id,
        "churn_score": churn_score,
        "risk_band": risk_band,
        "factors": factors,
        "trajectory": trajectory,
        "summary": summary,
        "cached_at": datetime.now(UTC).isoformat(),
    }


def _mock_trajectory(end_score: int, rng: random.Random) -> list[int]:
    """12 weekly scores ending at ``end_score`` with a smooth ramp + small noise."""
    drift = rng.randint(-25, 35)
    start_score = max(5, min(95, end_score - drift))
    series: list[int] = []
    for week in range(12):
        progress = week / 11
        base = start_score + (end_score - start_score) * progress
        noise = rng.randint(-3, 3)
        series.append(max(0, min(100, round(base + noise))))
    series[-1] = end_score
    return series


def _mock_summary(risk_band: str, trajectory: list[int]) -> str:
    delta = trajectory[-1] - trajectory[0]
    if delta > 5:
        movement = "climbing"
    elif delta < -5:
        movement = "falling"
    else:
        movement = "holding steady"

    points = f"{delta:+d} points"
    band_label = risk_band.title()

    if risk_band == "high":
        crossover = next(
            (i for i, s in enumerate(trajectory) if s >= _HIGH_RISK_THRESHOLD),
            None,
        )
        if crossover is not None and 0 < crossover < 11:
            weeks_ago = 11 - crossover
            return f"Risk crossed into High {weeks_ago} weeks ago and is {movement} — {points} over the last 12 weeks."

    return f"Risk is {band_label} and {movement} — {points} over the last 12 weeks."
