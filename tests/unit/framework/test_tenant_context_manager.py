"""Unit tests for ``framework.database.connection.tenant_context``.

The manager is used in every background-worker poll loop to pin the tenant
contextvar for the duration of a block and guarantee reset on exit. A bug
here silently poisons downstream DB calls, so pin the behavior tightly.
"""

from __future__ import annotations

import pytest

from framework.database.connection import (
    get_current_tenant,
    set_current_tenant,
    tenant_context,
)


@pytest.fixture(autouse=True)
def _clear_contextvar():
    """Ensure each test starts and ends with a cleared contextvar."""
    set_current_tenant(None)
    yield
    set_current_tenant(None)


@pytest.mark.asyncio
async def test_tenant_context_sets_and_resets():
    assert get_current_tenant() is None
    async with tenant_context("acme"):
        assert get_current_tenant() == "acme"
    assert get_current_tenant() is None


@pytest.mark.asyncio
async def test_tenant_context_resets_on_exception():
    assert get_current_tenant() is None
    with pytest.raises(RuntimeError):
        async with tenant_context("acme"):
            assert get_current_tenant() == "acme"
            raise RuntimeError("boom")
    assert get_current_tenant() is None, "reset must fire even when the block raises"


@pytest.mark.asyncio
async def test_tenant_context_restores_outer_scope():
    set_current_tenant("outer")
    async with tenant_context("inner"):
        assert get_current_tenant() == "inner"
    assert get_current_tenant() == "outer"


@pytest.mark.asyncio
async def test_tenant_context_validates_name():
    with pytest.raises(ValueError):
        async with tenant_context("INVALID CAPS AND SPACES"):
            pass
    assert get_current_tenant() is None
