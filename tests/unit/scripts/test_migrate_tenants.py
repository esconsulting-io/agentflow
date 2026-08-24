from __future__ import annotations

from contextlib import contextmanager
import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "migrate_tenants.py"

_SPEC = importlib.util.spec_from_file_location("migrate_tenants", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
migrate_tenants = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migrate_tenants)


pytestmark = [pytest.mark.unit]


class _FakeCursor:
    def __init__(self, existing: bool, rows: list[tuple[str]] | None = None) -> None:
        self._existing = existing
        self._rows = rows or []
        self.executed: list[tuple[str, tuple | None]] = []
        self._last_query = ""

    def execute(self, query: str, params: tuple | None = None) -> None:
        self.executed.append((query, params))
        self._last_query = query

    def fetchone(self) -> tuple | None:
        if "SELECT 1 FROM pg_database" in self._last_query:
            return (1,) if self._existing else None
        return None

    def fetchall(self) -> list[tuple[str]]:
        return self._rows

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _FakeConnection:
    def __init__(self, existing: bool, rows: list[tuple[str]] | None = None) -> None:
        self.cursor_obj = _FakeCursor(existing, rows)
        self.url: str | None = None

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _FakeAdminConnector:
    """Callable psycopg-style opener that exposes the underlying fake for assertions."""

    def __init__(self, existing: bool, rows: list[tuple[str]] | None = None) -> None:
        self.connection = _FakeConnection(existing, rows)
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
    discovery_called = False

    def _discover(_env: dict[str, str]) -> list[str]:
        nonlocal discovery_called
        discovery_called = True
        return ["ignored"]

    tenants = migrate_tenants.resolve_tenants(
        env={"TENANT": "Acme", "TENANT_NAMES": "alpha beta"},
        tenant_discoverer=_discover,
    )

    assert tenants == ["acme"]
    assert discovery_called is False


def test_resolve_tenants_uses_explicit_list_before_postgres_discovery() -> None:
    def _discover(_env: dict[str, str]) -> list[str]:
        raise AssertionError("PostgreSQL discovery should not be called when explicit list is present")

    tenants = migrate_tenants.resolve_tenants(
        env={"TENANT_NAMES": "alpha, beta alpha\ngamma"},
        tenant_discoverer=_discover,
    )

    assert tenants == ["alpha", "beta", "gamma"]


def test_resolve_tenants_falls_back_to_postgres_discovery() -> None:
    captured: dict[str, str] = {}

    def _discover(env: dict[str, str]) -> list[str]:
        captured.update(env)
        return ["tenant-a", "tenant-b"]

    tenants = migrate_tenants.resolve_tenants(
        env={"AURORA_ENDPOINT": "aurora.example.internal"},
        tenant_discoverer=_discover,
    )

    assert tenants == ["tenant-a", "tenant-b"]
    assert captured == {"AURORA_ENDPOINT": "aurora.example.internal"}


def test_discover_tenants_from_postgres_filters_system_and_invalid_database_names() -> None:
    connector = _FakeAdminConnector(
        existing=True,
        rows=[
            ("postgres",),
            ("rdsadmin",),
            ("agentflow_admin",),
            ("tenant-a",),
            ("Tenant_B",),
            ("tenant.with.dot",),
            ("tenant-a",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={**_aurora_env(), "POSTGRES_ADMIN_DB": "agentflow_admin"},
        connector=connector,
    )

    assert tenants == ["tenant-a", "tenant_b"]
    assert connector.urls[0].endswith("/agentflow_admin")


def test_discover_tenants_from_postgres_does_not_exclude_healthcheck_database() -> None:
    connector = _FakeAdminConnector(
        existing=True,
        rows=[
            ("postgres",),
            ("syncly",),
            ("tenant_a",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={**_aurora_env(), "DB_HEALTHCHECK_DATABASE": "syncly"},
        connector=connector,
    )

    assert tenants == ["syncly", "tenant_a"]


def test_business_tenant_resolution_excludes_healthcheck_database() -> None:
    tenants = migrate_tenants.resolve_business_tenants(
        env={
            "TENANT_NAMES": "syncly tenant_a tenant_b",
            "DB_HEALTHCHECK_DATABASE": "syncly",
        }
    )

    assert tenants == ["tenant_a", "tenant_b"]


def test_discover_tenants_from_postgres_respects_explicit_exclusions() -> None:
    connector = _FakeAdminConnector(
        existing=True,
        rows=[
            ("postgres",),
            ("syncly",),
            ("healthcheck",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={**_aurora_env(), "TENANT_DATABASES_EXCLUDE": "healthcheck"},
        connector=connector,
    )

    assert tenants == ["syncly"]


def test_discover_tenants_from_postgres_excludes_control_database() -> None:
    connector = _FakeAdminConnector(
        existing=True,
        rows=[
            ("agentflow_control",),
            ("tenant_a",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={
            **_aurora_env(),
            "AGENTFLOW_CONTROL_DATABASE_URL": "postgresql://agentflow:secret@postgres/agentflow_control",
        },
        connector=connector,
    )

    assert tenants == ["tenant_a"]


@pytest.mark.parametrize(
    ("env_var", "configured_tenants"),
    [
        ("TENANT", "agentflow_control"),
        ("TENANT_NAMES", "tenant_a agentflow_control"),
        ("TENANT_DATABASES", "agentflow_control,tenant_a"),
    ],
)
def test_resolve_tenants_rejects_control_database_in_explicit_configuration(
    env_var: str,
    configured_tenants: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="Control database 'agentflow_control' cannot be configured as a tenant database",
    ):
        migrate_tenants.resolve_tenants(
            env={
                env_var: configured_tenants,
                "AGENTFLOW_CONTROL_DATABASE_URL": "postgresql://agentflow:secret@postgres/agentflow_control",
            }
        )


def test_main_returns_zero_when_all_tenant_migrations_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migrate_tenants, "run_model_catalog_migration", lambda: True)
    monkeypatch.setattr(migrate_tenants, "resolve_tenants", lambda: ["tenant-a", "tenant-b"])
    monkeypatch.setattr(
        migrate_tenants,
        "run_all_tenant_migrations",
        lambda tenants: (list(tenants), []),
    )

    assert migrate_tenants.main() == 0


def test_main_returns_non_zero_when_any_tenant_migration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migrate_tenants, "run_model_catalog_migration", lambda: True)
    monkeypatch.setattr(migrate_tenants, "resolve_tenants", lambda: ["tenant-a", "tenant-b"])
    monkeypatch.setattr(
        migrate_tenants,
        "run_all_tenant_migrations",
        lambda _tenants: (["tenant-a"], ["tenant-b"]),
    )

    assert migrate_tenants.main() == 1


def test_rollout_runs_configured_catalog_migration_before_tenant_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def migrate_catalog() -> bool:
        calls.append("catalog")
        return True

    def migrate_tenant_set(tenants: list[str]) -> tuple[list[str], list[str]]:
        calls.append(f"tenants:{','.join(tenants)}")
        return list(tenants), []

    monkeypatch.setattr(migrate_tenants, "run_model_catalog_migration", migrate_catalog)
    monkeypatch.setattr(migrate_tenants, "resolve_tenants", lambda: ["tenant-a"])
    monkeypatch.setattr(migrate_tenants, "run_all_tenant_migrations", migrate_tenant_set)

    assert migrate_tenants.main() == 0
    assert calls == ["catalog", "tenants:tenant-a"]


def test_catalog_migration_failure_aborts_rollout_before_tenant_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migrate_tenants, "run_model_catalog_migration", lambda: False)
    monkeypatch.setattr(
        migrate_tenants,
        "resolve_tenants",
        lambda: (_ for _ in ()).throw(AssertionError("tenant discovery must not run")),
    )

    assert migrate_tenants.main() == 1


def test_catalog_migration_runner_uses_the_dedicated_script_when_configured() -> None:
    captured: dict[str, object] = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return migrate_tenants.subprocess.CompletedProcess(command, 0)

    database_url = "postgresql://catalog-user:secret@catalog.internal/model_catalog"
    installation_id = str(uuid4())

    assert (
        migrate_tenants.run_model_catalog_migration(
            env={
                "AGENTFLOW_CONTROL_DATABASE_URL": database_url,
                "AGENTFLOW_INSTALLATION_ID": installation_id,
            },
            runner=run,
        )
        is True
    )
    assert captured["command"] == [migrate_tenants.sys.executable, "scripts/migrate_model_catalog.py"]
    assert captured["cwd"] == str(PROJECT_ROOT)
    assert captured["env"] == {
        "AGENTFLOW_CONTROL_DATABASE_URL": database_url,
        "AGENTFLOW_INSTALLATION_ID": installation_id,
    }
    assert captured["check"] is False
    assert captured["text"] is True


def test_catalog_migration_runner_skips_when_global_store_is_not_configured() -> None:
    def run(*_args, **_kwargs):
        raise AssertionError("catalog migration subprocess must not run without a configured store")

    assert migrate_tenants.run_model_catalog_migration(env={}, runner=run) is True


def test_catalog_migration_runner_rejects_missing_installation_id() -> None:
    def run(*_args, **_kwargs):
        raise AssertionError("migration subprocess must not run without an installation identity")

    assert (
        migrate_tenants.run_model_catalog_migration(
            env={"AGENTFLOW_CONTROL_DATABASE_URL": "postgresql://agentflow:secret@postgres/agentflow_control"},
            runner=run,
        )
        is False
    )


def test_compose_rollout_forwards_control_database_identity_to_the_migration_task() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    migration_service = compose["services"]["db-migrate"]
    runtime_services = [compose["services"]["agentflow"], compose["services"]["agentflow-dev"]]

    assert migration_service["command"] == ["python", "scripts/migrate_tenants.py"]
    for service in [migration_service, *runtime_services]:
        assert "AGENTFLOW_CONTROL_DATABASE_URL=${AGENTFLOW_CONTROL_DATABASE_URL:-}" in service["environment"]
        assert "AGENTFLOW_INSTALLATION_ID=${AGENTFLOW_INSTALLATION_ID:-}" in service["environment"]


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
