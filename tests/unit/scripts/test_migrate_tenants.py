from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "migrate_tenants.py"

_SPEC = importlib.util.spec_from_file_location("migrate_tenants", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
migrate_tenants = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migrate_tenants)


pytestmark = [pytest.mark.unit]


def test_resolve_tenants_prefers_tenant_override() -> None:
    fetch_called = False

    def _fetch(_table_name: str, _region_name: str) -> list[str]:
        nonlocal fetch_called
        fetch_called = True
        return ["ignored"]

    tenants = migrate_tenants.resolve_tenants(
        env={"TENANT": "Acme", "TENANT_NAMES": "alpha beta"},
        tenant_fetcher=_fetch,
    )

    assert tenants == ["acme"]
    assert fetch_called is False


def test_resolve_tenants_uses_explicit_list_before_dynamodb() -> None:
    def _fetch(_table_name: str, _region_name: str) -> list[str]:
        raise AssertionError("DynamoDB fetcher should not be called when explicit list is present")

    tenants = migrate_tenants.resolve_tenants(
        env={"TENANT_NAMES": "alpha, beta alpha\ngamma"},
        tenant_fetcher=_fetch,
    )

    assert tenants == ["alpha", "beta", "gamma"]


def test_resolve_tenants_falls_back_to_dynamodb_scan() -> None:
    captured: dict[str, str] = {}

    def _fetch(table_name: str, region_name: str) -> list[str]:
        captured["table_name"] = table_name
        captured["region_name"] = region_name
        return ["tenant-a", "tenant-b"]

    tenants = migrate_tenants.resolve_tenants(
        env={"TENANT_REGISTRY_TABLE": "tenants-custom", "AWS_REGION": "eu-west-1"},
        tenant_fetcher=_fetch,
    )

    assert tenants == ["tenant-a", "tenant-b"]
    assert captured == {"table_name": "tenants-custom", "region_name": "eu-west-1"}


def test_main_returns_zero_when_all_tenant_migrations_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migrate_tenants, "resolve_tenants", lambda: ["tenant-a", "tenant-b"])
    monkeypatch.setattr(
        migrate_tenants,
        "run_all_tenant_migrations",
        lambda tenants: (list(tenants), []),
    )

    assert migrate_tenants.main() == 0


def test_main_returns_non_zero_when_any_tenant_migration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migrate_tenants, "resolve_tenants", lambda: ["tenant-a", "tenant-b"])
    monkeypatch.setattr(
        migrate_tenants,
        "run_all_tenant_migrations",
        lambda _tenants: (["tenant-a"], ["tenant-b"]),
    )

    assert migrate_tenants.main() == 1
