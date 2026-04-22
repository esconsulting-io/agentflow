"""`client.batches.*` — async batch jobs and synchronous completion operations."""

from __future__ import annotations

from typing import Any, Literal

from agentflow.models import BatchJob, BatchOutput, CompletionRunResult
from agentflow.resources._base import AsyncResource


class AsyncBatchesResource(AsyncResource):
    async def submit(
        self,
        *,
        operation: str,
        items: list[dict[str, Any]],
        model: str | None = None,
        **extra: Any,
    ) -> BatchJob:
        payload: dict[str, Any] = {
            "operation": operation,
            "items": items,
        }
        if model is not None:
            payload["model"] = model
        payload.update(extra)
        data = await self._transport.post_json("/api/v1/batches", json_body=payload)
        return BatchJob.model_validate(data)

    async def retrieve(self, batch_id: str) -> BatchJob:
        data = await self._transport.get_json(f"/api/v1/batches/{batch_id}")
        return BatchJob.model_validate(data)

    async def output(
        self,
        batch_id: str,
        *,
        format: Literal["json", "jsonl", "csv"] = "json",
        offset: int = 0,
        limit: int = 100,
    ) -> BatchOutput:
        params = {"format": format, "offset": offset, "limit": limit}
        data = await self._transport.get_json(
            f"/api/v1/batches/{batch_id}/output",
            params=params,
        )
        return BatchOutput.model_validate(data)

    async def cancel(self, batch_id: str) -> dict[str, Any]:
        return await self._transport.post_json(f"/api/v1/batches/{batch_id}/cancel")

    async def run(
        self,
        *,
        operation: str,
        items: list[dict[str, Any]],
        **extra: Any,
    ) -> CompletionRunResult:
        payload: dict[str, Any] = {"operation": operation, "items": items}
        payload.update(extra)
        data = await self._transport.post_json("/api/v1/completions/run", json_body=payload)
        return CompletionRunResult.model_validate(data)

    async def label(self, *, items: list[dict[str, Any]], **extra: Any) -> CompletionRunResult:
        payload: dict[str, Any] = {"items": items, **extra}
        data = await self._transport.post_json("/api/v1/completions/label", json_body=payload)
        return CompletionRunResult.model_validate(data)

    async def extract(self, *, items: list[dict[str, Any]], **extra: Any) -> CompletionRunResult:
        payload: dict[str, Any] = {"items": items, **extra}
        data = await self._transport.post_json("/api/v1/completions/extract", json_body=payload)
        return CompletionRunResult.model_validate(data)

    async def summarize(self, *, items: list[dict[str, Any]], **extra: Any) -> CompletionRunResult:
        payload: dict[str, Any] = {"items": items, **extra}
        data = await self._transport.post_json("/api/v1/completions/summarize", json_body=payload)
        return CompletionRunResult.model_validate(data)

    async def enrich(self, *, items: list[dict[str, Any]], **extra: Any) -> CompletionRunResult:
        payload: dict[str, Any] = {"items": items, **extra}
        data = await self._transport.post_json("/api/v1/completions/enrich", json_body=payload)
        return CompletionRunResult.model_validate(data)


__all__ = ["AsyncBatchesResource"]
