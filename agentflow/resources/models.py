"""`client.models.*` — supported LLM model catalog."""

from __future__ import annotations

from agentflow.models import ModelInfo
from agentflow.resources._base import AsyncResource


class AsyncModelsResource(AsyncResource):
    async def list(self) -> list[ModelInfo]:
        data = await self._transport.get_json("/api/v1/models")
        return [ModelInfo.model_validate(item) for item in data]


__all__ = ["AsyncModelsResource"]
