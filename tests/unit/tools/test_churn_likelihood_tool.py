import json

import pytest

from framework.exceptions import ToolError
from tools.research.account_research import churn_likelihood


@pytest.mark.asyncio
async def test_get_churn_likelihood_reads_saved_graphql_payload(monkeypatch):
    captured = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "website": "https://acme.example",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": {
                    "churnLikelihood": {
                        "churn_score": 42.4,
                        "risk_band": "medium",
                        "factors": [{"name": "Usage", "contribution": 1.5}],
                        "trajectory": [31, 35.2, 42.4],
                        "thresholds": {"low_max": 0.25, "medium_max": 0.75},
                        "model_uuid": "model-1",
                        "cached_at": "2026-04-27T11:59:00Z",
                    },
                },
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    result = await churn_likelihood.get_churn_likelihood("acct-1")

    assert captured["operation_name"] == "AccountChurnLikelihood"
    assert captured["variables"] == {"accountId": "acct-1"}
    assert captured["kwargs"]["tool_name"] == "get_churn_likelihood"
    assert "synclyAccount" in captured["query"]
    assert result == {
        "account_id": "acct-1",
        "account_name": "Acme",
        "website": "https://acme.example",
        "churn_score": 42,
        "risk_band": "medium",
        "factors": [{"name": "Usage", "contribution": 1.5}],
        "trajectory": [31, 35, 42],
        "thresholds": {"low_max": 0.25, "medium_max": 0.75},
        "summary": "Risk is Medium and climbing - +11 points over the last 3 weeks.",
        "model_uuid": "model-1",
        "cached_at": "2026-04-27T11:59:00Z",
    }


@pytest.mark.asyncio
async def test_get_churn_likelihood_handles_null_factors(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": {
                    "churnLikelihood": {
                        "churn_score": 42,
                        "risk_band": "medium",
                        "factors": None,
                        "trajectory": [31, "bad", 42],
                    },
                },
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    result = await churn_likelihood.get_churn_likelihood("acct-1")

    assert result["factors"] == []
    assert result["trajectory"] == [31, 42]
    assert result["thresholds"] == {"low_max": 0.333, "medium_max": 0.666}
    assert result["summary"] == "Risk is Medium and climbing - +11 points over the last 2 weeks."


@pytest.mark.asyncio
async def test_get_churn_likelihood_errors_when_score_not_synced(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "metrics": {},
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="No churn likelihood score is saved"):
        await churn_likelihood.get_churn_likelihood("acct-1")


@pytest.mark.asyncio
async def test_get_churn_likelihood_accepts_serialized_camel_case_payload(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": json.dumps(
                    {
                        "churnLikelihood": {
                            "churnScore": 72.2,
                            "riskBand": "high",
                            "factors": [],
                            "trajectory": [55, 62, 72.2],
                            "modelUuid": "model-2",
                            "cachedAt": "2026-04-27T11:59:00Z",
                        },
                    }
                ),
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    result = await churn_likelihood.get_churn_likelihood(" acct-1 ")

    assert result["churn_score"] == 72
    assert result["risk_band"] == "high"
    assert result["model_uuid"] == "model-2"
    assert result["cached_at"] == "2026-04-27T11:59:00Z"


@pytest.mark.asyncio
async def test_get_churn_likelihood_accepts_snake_case_metric_key(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": {
                    "churn_likelihood": {
                        "churn_score": 12,
                        "risk_band": "low",
                    },
                },
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    result = await churn_likelihood.get_churn_likelihood("acct-1")

    assert result["churn_score"] == 12
    assert result["risk_band"] == "low"
