from __future__ import annotations

from contextlib import contextmanager
import importlib.util
from pathlib import Path
from threading import Barrier, Event, Lock
import time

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
            ("contoso",),
            ("tenant_a",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={**_aurora_env(), "DB_HEALTHCHECK_DATABASE": "contoso"},
        connector=connector,
    )

    assert tenants == ["contoso", "tenant_a"]


def test_business_tenant_resolution_excludes_healthcheck_database() -> None:
    tenants = migrate_tenants.resolve_business_tenants(
        env={
            "TENANT_NAMES": "contoso tenant_a tenant_b",
            "DB_HEALTHCHECK_DATABASE": "contoso",
        }
    )

    assert tenants == ["tenant_a", "tenant_b"]


def test_discover_tenants_from_postgres_respects_explicit_exclusions() -> None:
    connector = _FakeAdminConnector(
        existing=True,
        rows=[
            ("postgres",),
            ("contoso",),
            ("healthcheck",),
        ],
    )

    tenants = migrate_tenants.discover_tenants_from_postgres(
        env={**_aurora_env(), "TENANT_DATABASES_EXCLUDE": "healthcheck"},
        connector=connector,
    )

    assert tenants == ["contoso"]


@pytest.mark.parametrize(
    "retired_config",
    [
        {},
        {"AGENTFLOW_RETIRED_DATABASE_NAMES": "agentflow_control"},
        {"AGENTFLOW_CONTROL_DATABASE_URL": "postgresql://unused/agentflow_control"},
        {"AGENTFLOW_CONTROL_DATABASE_NAME": "agentflow_control"},
    ],
)
def test_discover_tenants_from_postgres_excludes_control_database(retired_config) -> None:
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
            **retired_config,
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
        match="Retired control database cannot be configured as a tenant database",
    ):
        migrate_tenants.resolve_tenants(
            env={
                env_var: configured_tenants,
                "AGENTFLOW_RETIRED_DATABASE_NAMES": "agentflow_control",
            }
        )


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


def test_run_all_tenant_migrations_returns_empty_results_for_no_tenants() -> None:
    assert migrate_tenants.run_all_tenant_migrations([]) == ([], [])


def test_run_all_tenant_migrations_bounds_parallel_work_and_preserves_result_order() -> None:
    first_pair_started = Barrier(2)
    release_first = Event()
    active_lock = Lock()
    active_count = 0
    maximum_active = 0

    def _runner(tenant: str) -> bool:
        nonlocal active_count, maximum_active
        with active_lock:
            active_count += 1
            maximum_active = max(maximum_active, active_count)
        try:
            if tenant == "tenant-a":
                first_pair_started.wait(timeout=5)
                assert release_first.wait(timeout=5)
                return True
            if tenant == "tenant-b":
                first_pair_started.wait(timeout=5)
                release_first.set()
                return False
            return True
        finally:
            with active_lock:
                active_count -= 1

    succeeded, failed = migrate_tenants.run_all_tenant_migrations(
        ["tenant-a", "tenant-b", "tenant-c", "tenant-d", "tenant-e"],
        runner=_runner,
    )

    assert maximum_active == migrate_tenants.MAX_PARALLEL_TENANT_MIGRATIONS == 2
    assert succeeded == ["tenant-a", "tenant-c", "tenant-d", "tenant-e"]
    assert failed == ["tenant-b"]


def test_run_all_tenant_migrations_starts_the_next_tenant_without_waiting_for_the_slowest() -> None:
    release_slow = Event()
    fast_finished: list[str] = []

    def _runner(tenant: str) -> bool:
        if tenant == "slow":
            assert release_slow.wait(timeout=5)
            return True
        fast_finished.append(tenant)
        if len(fast_finished) == 3:
            release_slow.set()
        return True

    succeeded, failed = migrate_tenants.run_all_tenant_migrations(
        ["slow", "fast-1", "fast-2", "fast-3"], runner=_runner
    )

    assert fast_finished == ["fast-1", "fast-2", "fast-3"]
    assert succeeded == ["slow", "fast-1", "fast-2", "fast-3"]
    assert failed == []


def test_run_all_tenant_migrations_starts_no_tenant_after_runner_exception() -> None:
    started: list[str] = []
    started_lock = Lock()
    tenant_b_started = Event()

    def _runner(tenant: str) -> bool:
        with started_lock:
            started.append(tenant)
        if tenant == "tenant-a":
            assert tenant_b_started.wait(timeout=5)
            raise RuntimeError("migration process could not start")
        tenant_b_started.set()
        # Stay busy until tenant-a has raised, so only its stop flag keeps tenant-c from starting.
        time.sleep(0.5)
        return True

    with pytest.raises(RuntimeError, match="migration process could not start"):
        migrate_tenants.run_all_tenant_migrations(
            ["tenant-a", "tenant-b", "tenant-c"],
            runner=_runner,
        )

    assert sorted(started) == ["tenant-a", "tenant-b"]


def test_compose_rollout_forwards_storage_identity_to_the_migration_task() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    migration_service = compose["services"]["db-migrate"]
    runtime_services = [compose["services"]["agentflow"], compose["services"]["agentflow-dev"]]

    assert migration_service["command"] == ["python", "scripts/migrate_tenants.py"]
    for service in [migration_service, *runtime_services]:
        assert (
            "AGENTFLOW_RETIRED_DATABASE_NAMES=${AGENTFLOW_RETIRED_DATABASE_NAMES:-agentflow_control}"
            in service["environment"]
        )
        assert "BUCKET_PREFIX=${BUCKET_PREFIX:-agentflow}" in service["environment"]
    for setting in (
        "S3_ENDPOINT_URL=${S3_ENDPOINT_URL:-}",
        "AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID:-}",
        "AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY:-}",
        "AWS_SESSION_TOKEN=${AWS_SESSION_TOKEN:-}",
        "AWS_REGION=${AWS_REGION:-us-east-1}",
    ):
        assert setting in migration_service["environment"]


def _aurora_env() -> dict[str, str]:
    return {
        "AURORA_ENDPOINT": "aurora.example.internal",
        "AURORA_USERNAME": "agentflow",
        "AURORA_PASSWORD": "Example_Password_2024!",
        "AURORA_PORT": "5432",
    }


def test_build_admin_database_url_defaults_to_postgres() -> None:
    url = migrate_tenants.build_admin_database_url(env=_aurora_env())
    assert url.endswith("/postgres")
    # Password with '!' must be URL-encoded so configparser/alembic downstream is happy.
    assert "Example_Password_2024%21" in url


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
