"""Reporting must fail visibly, not leave work running after the client gives up."""

import asyncio

from fastapi import HTTPException
import pytest

from app.endpoints import usage


@pytest.mark.asyncio
async def test_reporting_deadline_cancels_work_and_returns_retryable_failure(monkeypatch):
    monkeypatch.setattr(usage, "_REPORTING_DEADLINE_SECONDS", 0.01)
    cancelled = asyncio.Event()

    @usage._bounded_reporting_read
    async def stalled_read():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(HTTPException) as failure:
        await stalled_read()
    assert failure.value.status_code == 504
    assert failure.value.headers == {"Retry-After": "30"}
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_reporting_deadline_preserves_success_and_authorization_failures():
    @usage._bounded_reporting_read
    async def read(value):
        if value is None:
            raise HTTPException(status_code=403, detail="Forbidden")
        return value

    assert await read({"cost": "0.000000001"}) == {"cost": "0.000000001"}
    with pytest.raises(HTTPException) as failure:
        await read(None)
    assert failure.value.status_code == 403
