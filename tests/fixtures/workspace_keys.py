"""Store and remove a tenant's workspace API keys the way the Integrations API does."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.connections.workspace_keys import (
    converge_platform_api_keys,
    delete_workspace_api_key,
    save_workspace_api_key,
)
from agentflow_core.database.connection import get_database, tenant_context
from tests.fixtures.principals import canonical_test_user_id

WORKSPACE_KEY_ADMIN = canonical_test_user_id("workspace-key-admin")


async def store_workspace_key(tenant: str, provider_id: str, fields: dict[str, str]) -> None:
    async with tenant_context(tenant), (await get_database()).async_session_factory() as session:
        await save_workspace_api_key(
            session, provider_id=provider_id, fields=fields, saved_by=WORKSPACE_KEY_ADMIN, audit_principal=None
        )
        await session.commit()


async def delete_workspace_key(tenant: str, provider_id: str) -> None:
    async with tenant_context(tenant), (await get_database()).async_session_factory() as session:
        await delete_workspace_api_key(session, provider_id=provider_id, audit_principal=None)
        await session.commit()


async def converge_platform_keys(tenant: str) -> None:
    """Offer the tenant exactly the platform keys the environment now configures, as tenant bootstrap does."""
    async with tenant_context(tenant), (await get_database()).async_session_factory() as session:
        await converge_platform_api_keys(session)
        await session.commit()


@contextmanager
def connection_encryption_key(key_hex: str) -> Iterator[None]:
    """Seal and open workspace keys under ``key_hex`` for the duration of the block."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENCRYPTION_KEY", key_hex)
        get_key_provider.cache_clear()
        yield
    get_key_provider.cache_clear()


__all__ = [
    "WORKSPACE_KEY_ADMIN",
    "connection_encryption_key",
    "converge_platform_keys",
    "delete_workspace_key",
    "store_workspace_key",
]
