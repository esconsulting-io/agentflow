"""Focused ownership tests for batch endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import pytest

from app.endpoints import batches
from framework.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _user(user_id: str = "auth0|owner") -> Auth0User:
    return Auth0User(
        auth0_user_id=user_id,
        email="owner@example.com",
        tenant_name="tenant-a",
        name="Owner",
    )


def _job(owner_id: str | None = "auth0|owner") -> dict:
    return {
        "id": "batch-1",
        "status": "completed",
        "processed_items": 1,
        "total_items": 1,
        "created_by_user_id": owner_id,
        "created_at": datetime(2026, 4, 25, tzinfo=UTC),
        "started_at": None,
        "completed_at": None,
        "error": None,
        "metadata": None,
    }


@pytest.mark.asyncio
async def test_get_batch_status_hides_non_owner_job():
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job("auth0|someone_else"))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.asyncio
async def test_get_batch_status_hides_missing_owner_job():
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(None))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.asyncio
async def test_get_batch_output_hides_non_owner_and_does_not_read_results():
    get_results = AsyncMock(return_value=[{"ok": True}])
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job("auth0|someone_else"))),
        patch.object(batches, "get_results", new=get_results),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_output("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    get_results.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_batch_status_allows_owner():
    with patch.object(batches, "get_status", new=AsyncMock(return_value=_job("auth0|owner"))):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.id == "batch-1"
    assert response.created_by_user_id == "auth0|owner"
