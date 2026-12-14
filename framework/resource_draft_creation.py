"""Transaction operations supplied by a draft when creating a catalog resource."""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class DraftCreation(Protocol):
    async def lock(self, session: AsyncSession) -> object: ...

    async def finish(self, session: AsyncSession, resource_id: str, *, job_id: str | None = None) -> None: ...
