from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "migrate_tenants.py"

_SPEC = importlib.util.spec_from_file_location("migrate_tenants", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
migrate_tenants = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migrate_tenants)


pytestmark = [pytest.mark.unit]


class _FakeCursor:
    def __init__(self, existing: bool) -> None:
        self._existing = existing
        self.executed: list[tuple[str, tuple | None]] = []
        self._last_query = ""

    def execute(self, query: str, params: tuple | None = None) -> None:
        self.executed.append((query, params))
        self._last_query = query

    def fetchone(self) -> tuple | None:
        if "SELECT 1 FROM pg_database" in self._last_query:
            return (1,) if self._existing else None
        return None

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _FakeConnection:
    def __init__(self, existing: bool) -> None:
        self.cursor_obj = _FakeCursor(existing)
        self.url: str | None = None

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _FakeAdminConnector:
    """Callable psycopg-style opener that exposes the underlying fake for assertions."""

    def __init__(self, existing: bool) -> None:
        self.connection = _FakeConnection(existing)
        self.urls: list[str] = []

    @contextmanager
    def __call__(self, url: str):
        self.urls.append(url)
        self.connection.url = url
        yield self.connection

    @property
    def executed(self) -> list[tuple[str, tuple | None]]:
        return self.connection.cursor_obj.executed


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


def _aurora_env() -> dict[str, str]:
    return {
        "AURORA_ENDPOINT": "aurora.example.internal",
        "AURORA_USERNAME": "agentflow",
        "AURORA_PASSWORD": "AgentFlow_Dev_Next_2024!",
        "AURORA_PORT": "5432",
    }


def test_build_admin_database_url_defaults_to_postgres() -> None:
    url = migrate_tenants.build_admin_database_url(env=_aurora_env())
    assert url.endswith("/postgres")
    # Password with '!' must be URL-encoded so configparser/alembic downstream is happy.
    assert "AgentFlow_Dev_Next_2024%21" in url


def test_build_admin_database_url_respects_override() -> None:
    env = {**_aurora_env(), "POSTGRES_ADMIN_DB": "agentflow_admin"}
    url = migrate_tenants.build_admin_database_url(env=env)
    assert url.endswith("/agentflow_admin")


def test_ensure_tenant_database_creates_when_missing() -> None:
    connector = _FakeAdminConnector(existing=False)
    created = migrate_tenants.ensure_tenant_database("Acme", env=_aurora_env(), connector=connector)
    assert created is True
    assert connector.urls[0].endswith("/postgres")
    statements = [stmt for stmt, _ in connector.executed]
    assert any("SELECT 1 FROM pg_database" in stmt for stmt in statements)
    assert any("CREATE DATABASE" in stmt and '"acme"' in stmt for stmt in statements)


def test_ensure_tenant_database_skips_when_present() -> None:
    connector = _FakeAdminConnector(existing=True)
    created = migrate_tenants.ensure_tenant_database("tenant-a", env=_aurora_env(), connector=connector)
    assert created is False
    statements = [stmt for stmt, _ in connector.executed]
    # Must probe pg_database but must NOT issue CREATE DATABASE when the DB exists.
    assert any("SELECT 1 FROM pg_database" in stmt for stmt in statements)
    assert not any("CREATE DATABASE" in stmt for stmt in statements)


def test_ensure_tenant_database_rejects_invalid_name() -> None:
    connector = _FakeAdminConnector(existing=False)
    with pytest.raises(ValueError):
        migrate_tenants.ensure_tenant_database("has spaces", env=_aurora_env(), connector=connector)


def test_run_tenant_migration_calls_ensure_before_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def _ensure(tenant: str, _env: object) -> bool:
        calls.append(f"ensure:{tenant}")
        return True

    class _Result:
        returncode = 0

    def _fake_run(*_args: object, **_kwargs: object) -> _Result:
        calls.append("subprocess")
        return _Result()

    monkeypatch.setattr(migrate_tenants.subprocess, "run", _fake_run)

    ok = migrate_tenants.run_tenant_migration("acme", env=_aurora_env(), database_ensurer=_ensure)
    assert ok is True
    assert calls == ["ensure:acme", "subprocess"]


def test_run_tenant_migration_returns_false_when_ensure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _ensure(_tenant: str, _env: object) -> bool:
        raise RuntimeError("no createdb grant")

    subprocess_called = False

    def _fake_run(*_args: object, **_kwargs: object) -> object:
        nonlocal subprocess_called
        subprocess_called = True
        raise AssertionError("subprocess should not run if ensure_tenant_database failed")

    monkeypatch.setattr(migrate_tenants.subprocess, "run", _fake_run)

    ok = migrate_tenants.run_tenant_migration("acme", env=_aurora_env(), database_ensurer=_ensure)
    assert ok is False
    assert subprocess_called is False


def test_run_tenant_migration_honours_skip_ensure_database(monkeypatch: pytest.MonkeyPatch) -> None:
    def _ensure(_tenant: str, _env: object) -> bool:
        raise AssertionError("ensure should be skipped when SKIP_ENSURE_DATABASE=true")

    class _Result:
        returncode = 0

    monkeypatch.setattr(migrate_tenants.subprocess, "run", lambda *_a, **_k: _Result())

    env = {**_aurora_env(), "SKIP_ENSURE_DATABASE": "true"}
    ok = migrate_tenants.run_tenant_migration("acme", env=env, database_ensurer=_ensure)
    assert ok is True
