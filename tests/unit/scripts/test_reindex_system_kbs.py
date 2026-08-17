from __future__ import annotations

import asyncio

import pytest

from scripts import reindex_system_kbs


def _stats(*, failed: int = 0) -> dict[str, int]:
    return {
        "source_kbs_total": 1,
        "source_kbs_indexed": 0 if failed else 1,
        "source_kbs_skipped": 0,
        "source_kbs_missing": 0,
        "source_kbs_failed": failed,
    }


@pytest.mark.asyncio
async def test_continue_on_error_continues_but_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reindex_system_kbs, "load_dotenv", lambda: None)
    monkeypatch.setattr(reindex_system_kbs, "register_runtime_catalog_modules", lambda: None)

    calls: list[str] = []

    async def reindex_tenant(tenant_name: str, *, force_rebuild: bool) -> dict[str, int]:
        assert force_rebuild is False
        calls.append(tenant_name)
        return _stats(failed=1 if tenant_name == "tenant_one" else 0)

    monkeypatch.setattr(reindex_system_kbs, "_reindex_tenant", reindex_tenant)

    exit_code = await reindex_system_kbs._run(
        ["--tenant", "tenant_one", "--tenant", "tenant_two", "--continue-on-error"]
    )

    assert calls == ["tenant_one", "tenant_two"]
    assert exit_code == 1


@pytest.mark.asyncio
async def test_continue_on_error_continues_after_expected_tenant_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reindex_system_kbs, "load_dotenv", lambda: None)
    monkeypatch.setattr(reindex_system_kbs, "register_runtime_catalog_modules", lambda: None)

    calls: list[str] = []

    async def reindex_tenant(tenant_name: str, *, force_rebuild: bool) -> dict[str, int]:
        assert force_rebuild is False
        calls.append(tenant_name)
        if tenant_name == "tenant_one":
            raise RuntimeError("provider unavailable")
        return _stats()

    monkeypatch.setattr(reindex_system_kbs, "_reindex_tenant", reindex_tenant)

    exit_code = await reindex_system_kbs._run(
        ["--tenant", "tenant_one", "--tenant", "tenant_two", "--continue-on-error"]
    )

    assert calls == ["tenant_one", "tenant_two"]
    assert exit_code == 1


@pytest.mark.asyncio
async def test_reindex_tenant_cancellation_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reindex_system_kbs, "load_dotenv", lambda: None)
    monkeypatch.setattr(reindex_system_kbs, "register_runtime_catalog_modules", lambda: None)

    async def reindex_tenant(tenant_name: str, *, force_rebuild: bool) -> dict[str, int]:
        raise asyncio.CancelledError

    monkeypatch.setattr(reindex_system_kbs, "_reindex_tenant", reindex_tenant)

    with pytest.raises(asyncio.CancelledError):
        await reindex_system_kbs._run(["--tenant", "tenant_one", "--continue-on-error"])
