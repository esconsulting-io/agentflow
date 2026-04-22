"""`client.cancellations.*` — cancel running agent calls."""

from __future__ import annotations

from typing import Any

from agentflow.models import CancellationResult
from agentflow.resources._base import AsyncResource


class AsyncCancellationsResource(AsyncResource):
    async def cancel(self, call_id: str) -> dict[str, Any]:
        return await self._transport.post_json(f"/api/v1/cancel/{call_id}")

    async def cancel_all(self) -> CancellationResult:
        data = await self._transport.post_json("/api/v1/cancel/all")
        return CancellationResult.model_validate(data)

    async def list_active(self) -> list[str]:
        data = await self._transport.get_json("/api/v1/cancel/active-calls")
        return data["active_calls"]


__all__ = ["AsyncCancellationsResource"]
