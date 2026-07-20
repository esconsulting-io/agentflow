import pytest

from framework.exceptions import ToolError
from tools.research.account_research import churn_likelihood

_ACCOUNT_ID = "cba5b2a3-22e9-40f2-94a2-79628ea0c8c4"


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
                "accountId": _ACCOUNT_ID,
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

    result = await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)

    assert captured["operation_name"] == "AccountChurnLikelihood"
    assert captured["variables"] == {"accountId": _ACCOUNT_ID}
    assert captured["kwargs"]["tool_name"] == "get_churn_likelihood"
    assert "synclyAccount" in captured["query"]
    assert result == {
        "account_id": _ACCOUNT_ID,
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
async def test_get_churn_likelihood_accepts_empty_factors(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": _ACCOUNT_ID,
                "accountName": "Acme",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": {
                    "churnLikelihood": {
                        "churn_score": 42,
                        "risk_band": "medium",
                        "factors": [],
                        "trajectory": [31, 42],
                        "thresholds": {"low_max": 0.333, "medium_max": 0.666},
                        "model_uuid": "model-1",
                        "cached_at": "2026-04-27T11:59:00Z",
                    },
                },
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    result = await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)

    assert result["factors"] == []
    assert result["trajectory"] == [31, 42]
    assert result["thresholds"] == {"low_max": 0.333, "medium_max": 0.666}
    assert result["summary"] == "Risk is Medium and climbing - +11 points over the last 2 weeks."


@pytest.mark.asyncio
async def test_get_churn_likelihood_errors_when_score_not_synced(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": _ACCOUNT_ID,
                "accountName": "Acme",
                "metrics": {},
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="No churn likelihood score is saved") as exc_info:
        await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)

    assert "Train the churn model" not in exc_info.value.message


@pytest.mark.asyncio
async def test_get_churn_likelihood_rejects_noncanonical_payload_shape(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": _ACCOUNT_ID,
                "accountName": "Acme",
                "updatedAt": "2026-04-27T12:00:00Z",
                "metrics": {
                    "churnLikelihood": {
                        "churnScore": 72.2,
                        "riskBand": "high",
                        "factors": [],
                        "trajectory": [55, 62, 72.2],
                        "modelUuid": "model-2",
                        "cachedAt": "2026-04-27T11:59:00Z",
                    },
                },
            },
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="numeric churn_score"):
        await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)


@pytest.mark.asyncio
async def test_get_churn_likelihood_rejects_unclean_account_id_before_graphql(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for invalid account ids")

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="canonical Syncly account UUID"):
        await churn_likelihood.get_churn_likelihood(f" {_ACCOUNT_ID} ")


@pytest.mark.asyncio
async def test_get_churn_likelihood_rejects_a_different_returned_account_id(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": "ab6ca1c6-2661-4c64-859d-42f1a6ff825d",
                "metrics": {"churnLikelihood": {}},
            }
        }

    monkeypatch.setattr(churn_likelihood, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match=f"does not match requested account_id {_ACCOUNT_ID}"):
        await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)


@pytest.mark.asyncio
async def test_get_churn_likelihood_rejects_legacy_metric_key(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "synclyAccount": {
                "accountId": _ACCOUNT_ID,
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

    with pytest.raises(ToolError, match="No churn likelihood score is saved"):
        await churn_likelihood.get_churn_likelihood(_ACCOUNT_ID)
