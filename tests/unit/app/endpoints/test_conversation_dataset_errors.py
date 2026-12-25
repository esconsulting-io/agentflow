"""Dataset failures preserve their actual cause and never relabel unrelated service failures."""

from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import conversations
from agentflow_core.dataset_store import DatasetNotDeclaredError, DatasetSourceMismatchError
from tests.fixtures.principals import authenticated_principal_fixture

CACHE_ID = "cr_123456789abc"


@pytest.mark.parametrize("mismatch", [False, True])
async def test_dataset_rejection_preserves_cause_and_redacts_diagnostics(monkeypatch, mismatch):
    error = (
        DatasetSourceMismatchError(CACHE_ID, "sales", 'invalid column api_key="private-sentinel"')
        if mismatch
        else DatasetNotDeclaredError(CACHE_ID, "sales")
    )
    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(conversations, "resolve_dataset", AsyncMock(side_effect=error))

    with pytest.raises(ApiError) as caught:
        await conversations.get_conversation_dataset(
            "conv_dataset", CACHE_ID, authenticated_principal_fixture(user_id="dataset-reader", tenant_name="test")
        )

    assert caught.value.status_code == 422
    assert caught.value.code == "conversation_dataset_unavailable"
    detail = caught.value.detail
    if mismatch:
        assert detail == (
            "cr_123456789abc from sales does not match its current dataset schema "
            "(invalid column api_key=[REDACTED]). Re-run sales and bind the cache_id it returns."
        )
    else:
        assert detail == "cr_123456789abc came from sales, which declares no column schema, so no view can bind it"


async def test_unrelated_dataset_failure_is_not_reported_as_invalid_data(monkeypatch):
    error = ValueError("dataset storage failed")
    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(conversations, "resolve_dataset", AsyncMock(side_effect=error))

    with pytest.raises(ValueError) as caught:
        await conversations.get_conversation_dataset(
            "conv_dataset", CACHE_ID, authenticated_principal_fixture(user_id="dataset-reader", tenant_name="test")
        )

    assert caught.value is error
