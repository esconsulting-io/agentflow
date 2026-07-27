"""Obs / refresh regressions for ``account_summary``.

Deletion test: undo the product fix — if the test still passes, delete it.
"""

from __future__ import annotations

import pytest

from framework.exceptions import ToolError
from framework.tools.streaming import AwaitableToolStream
from framework.workers.scheduled_job_handlers import handle_account_summary_refresh
from tools.research.account_research import account_summary as account_summary_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

FAIL_ACCOUNT_ID = "5804a0f2-e500-4f6e-8019-bae6e302c4dc"
OK_ACCOUNT_ID = "cba5b2a3-22e9-40f2-94a2-79628ea0c8c4"


async def test_account_summary_refresh_continues_after_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prod: ToolError on one account must not abort the rest of the batch."""
    seen: list[str] = []

    def fake_account_summary(*, account_id: str, force_refresh: bool = False):
        async def _stream():
            seen.append(account_id)
            if account_id == FAIL_ACCOUNT_ID:
                raise ToolError(
                    "User ID is required to persist generated account fields.",
                    tool_name="account_summary",
                    error_type="WRITE_FAILED",
                )
            yield {"account_id": account_id, "summary": "ok", "force_refresh": force_refresh}

        return AwaitableToolStream(_stream)

    monkeypatch.setattr(account_summary_module, "account_summary", fake_account_summary)

    result = await handle_account_summary_refresh(
        "syncly",
        {"account_ids": [FAIL_ACCOUNT_ID, OK_ACCOUNT_ID]},
    )

    assert seen == [FAIL_ACCOUNT_ID, OK_ACCOUNT_ID]
    assert result is not None
    assert result["processed"] == 2
    assert result["failed"] == 1
    assert result["results"][0]["status"] == "error"
    assert "User ID is required" in result["results"][0]["error"]
    assert result["results"][1] == {"account_id": OK_ACCOUNT_ID, "status": "ok"}


async def test_account_summary_refresh_raises_when_every_account_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All-account ToolError must fail the scheduled job, not soft-complete.

    Deletion test: return results without raising when failed == len(results) → this fails.
    """

    def fake_account_summary(*, account_id: str, force_refresh: bool = False):
        async def _stream():
            raise ToolError(
                "User ID is required to persist generated account fields.",
                tool_name="account_summary",
                error_type="WRITE_FAILED",
            )
            yield  # pragma: no cover

        return AwaitableToolStream(_stream)

    monkeypatch.setattr(account_summary_module, "account_summary", fake_account_summary)

    with pytest.raises(RuntimeError, match="failed for all 2 accounts"):
        await handle_account_summary_refresh(
            "syncly",
            {"account_ids": [FAIL_ACCOUNT_ID, OK_ACCOUNT_ID]},
        )
