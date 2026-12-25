"""The tenant provisioning worker pages through the catalog on run_periodic, one page per pass (ASYNC-3, CQ-026)."""

import asyncio

import pytest

from agentflow_core.workers import supervision, tenant_provisioning_worker


async def test_worker_advances_the_cursor_page_by_page_and_survives_a_failed_page(monkeypatch):
    seen: list[str] = []
    pages = iter(["tenant_b", RuntimeError("catalog down"), None, "tenant_z"])

    async def process_provisioning_page(_provisioner, *, after: str = "") -> str | None:
        seen.append(after)
        page = next(pages)
        if isinstance(page, Exception):
            raise page
        return page

    passes = 0

    async def sleep(_seconds: float) -> None:
        nonlocal passes
        passes += 1
        if passes == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(tenant_provisioning_worker, "process_provisioning_page", process_provisioning_page)
    monkeypatch.setattr(tenant_provisioning_worker, "TenantProvisioner", lambda: object())
    monkeypatch.setattr(supervision.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await tenant_provisioning_worker.run_tenant_provisioning_worker()
    # A failed page keeps the cursor; the last page resets it to the start.
    assert seen == ["", "tenant_b", "tenant_b", ""]
