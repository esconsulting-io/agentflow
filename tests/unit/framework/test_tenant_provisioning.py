"""Unit tests for ``TenantProvisioner.provision_tenant``.

Pins two production-safety invariants (REVIEW.md §3 item 9, W2.4):

* ``bootstrap_tenant`` is called exactly once at the end of the provisioning
  flow — never skipped. Lazy-on-first-request bootstrap is a real ops hazard
  because a crash between "create DB" and "first request" leaves a tenant
  half-provisioned that lazy code later treats as fresh.
* A ``bootstrap_tenant`` failure propagates out of ``provision_tenant``
  instead of being swallowed into a ``result['errors']`` list that callers
  routinely ignore.

External dependencies (``create_database``, ``run_migrations``,
``get_database``) are patched at the module boundary so these tests stay
hermetic — the contract under test is "provisioner calls bootstrap", not
the behaviour of bootstrap itself (covered by other unit tests).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.tenant_bootstrap import BootstrapResult
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.tenant_provisioning import TenantProvisioner


@pytest.fixture(autouse=True)
def _clear_tenant_contextvar():
    """Guarantee a clean tenant contextvar on entry and exit.

    ``seed_default_data`` mutates the contextvar; a leak here would poison
    downstream tests that assume no tenant is pinned.
    """
    set_current_tenant(None)
    yield
    set_current_tenant(None)


@pytest.mark.asyncio
async def test_provision_tenant_invokes_bootstrap_tenant():
    """Happy path: provisioning reaches the explicit bootstrap call."""
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    bootstrap_mock = AsyncMock(return_value=BootstrapResult(agents_upserted=3))

    with (
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("core.tenant_bootstrap.bootstrap_tenant", bootstrap_mock),
    ):
        result = await provisioner.provision_tenant("acme")

    assert bootstrap_mock.await_count == 1, "bootstrap_tenant must be invoked exactly once"
    assert bootstrap_mock.await_args.args == (fake_db,), "bootstrap_tenant must receive the tenant-scoped DB"
    assert result["database_created"] is True
    assert result["migrations_run"] is True
    assert result["data_seeded"] is True
    assert result["errors"] == []
    assert get_current_tenant() is None, "contextvar must be restored to its pre-call value"


@pytest.mark.asyncio
async def test_provision_tenant_propagates_bootstrap_failure():
    """A bootstrap failure must raise out of ``provision_tenant`` — not be swallowed.

    Swallowing would let callers treat a half-provisioned tenant as ready and
    let lazy-on-first-request bootstrap skip the retry because the cached
    "bootstrapped" flag would flip on the next request anyway.
    """
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    boom = RuntimeError("bootstrap blew up")

    with (
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("core.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=boom)),
        pytest.raises(RuntimeError, match="bootstrap blew up"),
    ):
        await provisioner.provision_tenant("acme")


@pytest.mark.asyncio
async def test_provision_tenant_restores_previous_tenant_on_bootstrap_failure():
    """The contextvar must be restored even when bootstrap raises.

    ``seed_default_data`` pins ``current_tenant`` to the being-provisioned
    tenant so ``bootstrap_tenant`` can resolve the tenant-scoped database.
    If the restore path is broken, a failed provision leaks that tenant into
    every subsequent task spawned from this context.
    """
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    set_current_tenant("incumbent")
    assert get_current_tenant() == "incumbent"

    with (
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("core.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=RuntimeError("boom"))),
        pytest.raises(RuntimeError),
    ):
        await provisioner.provision_tenant("acme")

    assert get_current_tenant() == "incumbent", "contextvar must be restored to the incumbent tenant"
