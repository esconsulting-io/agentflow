"""`client.system.*` — health, version, identity (where supported)."""

from __future__ import annotations

from agentflow.models import HealthStatus
from agentflow.resources._base import AsyncResource


class AsyncSystemResource(AsyncResource):
    async def health(self) -> HealthStatus:
        data = await self._transport.get_json("/health")
        return HealthStatus.model_validate(data)

    async def version(self) -> str:
        data = await self._transport.get_json("/")
        return data["version"]


__all__ = ["AsyncSystemResource"]
