from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.batch.job_store import JobMetadata, create_job_in_session
from framework.budget.providers import tenant_budget_context

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


class _Result:
    def __init__(self, row: object | None) -> None:
        self._row = row

    def first(self):
        return self._row


async def test_reused_job_id_rejects_a_different_budget_context() -> None:
    original_context = tenant_budget_context("original-funder")
    new_context = tenant_budget_context("selected-funder")
    existing_job = {
        "id": "job-stable",
        "metadata": json.dumps(
            {"operation": "tool_async", "budget_context": original_context.model_dump(mode="json", by_alias=True)}
        ),
    }
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[_Result(None), _Result(SimpleNamespace(_mapping=existing_job))])
    )

    with pytest.raises(ValueError, match="different budget_context"):
        await create_job_in_session(
            session,
            job_id="job-stable",
            user_id="user-1",
            items=[],
            metadata=JobMetadata(
                operation="tool_async",
                budget_context=new_context.model_dump(mode="json", by_alias=True),
            ),
        )

    assert session.execute.await_count == 2
