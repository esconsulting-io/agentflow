from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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


def test_reconcile_tenant_storage_serializes_shared_s3_session_use(monkeypatch: pytest.MonkeyPatch) -> None:
    first_entered = Event()
    second_waiting_for_lock = Event()
    second_entered = Event()
    release_first = Event()

    class _ObservedLock:
        def __init__(self) -> None:
            self._lock = Lock()
            self._attempt_lock = Lock()
            self._attempts = 0

        def __enter__(self) -> _ObservedLock:
            with self._attempt_lock:
                self._attempts += 1
                if self._attempts == 2:
                    second_waiting_for_lock.set()
            self._lock.acquire()
            return self

        def __exit__(self, *_args: object) -> None:
            self._lock.release()

    class _Provisioner:
        async def provision_s3_bucket(self, tenant: str, **_kwargs: object) -> tuple[str, bool]:
            if tenant == "tenant-a":
                first_entered.set()
                assert release_first.wait(timeout=5)
            else:
                second_entered.set()
            return f"bucket-{tenant}", False

    from framework.database import tenant_provisioning

    monkeypatch.setattr(tenant_provisioning, "TenantProvisioner", _Provisioner)
    monkeypatch.setattr(migrate_tenants, "_TENANT_STORAGE_RECONCILIATION_LOCK", _ObservedLock())
    env = {
        "KB_CREATION_OPERATIONS_ENABLED": "true",
        "KB_CREATION_RETENTION_DAYS": "7",
        "ENVIRONMENT": "test",
        "BUCKET_PREFIX": "test",
        "AWS_REGION": "us-east-1",
    }

    def _reconcile_second() -> bool:
        return migrate_tenants.reconcile_tenant_storage("tenant-b", env)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(migrate_tenants.reconcile_tenant_storage, "tenant-a", env)
        assert first_entered.wait(timeout=5)
        second = executor.submit(_reconcile_second)
        assert second_waiting_for_lock.wait(timeout=5)
        try:
            assert not second_entered.is_set()
        finally:
            release_first.set()
        assert first.result(timeout=5)
        assert second.result(timeout=5)

    assert second_entered.is_set()


def test_main_rejects_invalid_creation_flag_before_any_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_CREATION_OPERATIONS_ENABLED", "ture")
    monkeypatch.setattr(
        migrate_tenants,
        "resolve_tenants",
        lambda: (_ for _ in ()).throw(AssertionError("migration must not begin")),
    )

    assert migrate_tenants.main() == 1


def test_main_rejects_invalid_creation_retention_before_any_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_CREATION_OPERATIONS_ENABLED", "true")
    monkeypatch.setenv("KB_CREATION_RETENTION_DAYS", "0")
    monkeypatch.setattr(
        migrate_tenants,
        "resolve_tenants",
        lambda: (_ for _ in ()).throw(AssertionError("migration must not begin")),
    )

    assert migrate_tenants.main() == 1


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
        assert "KB_CREATION_RETENTION_DAYS=${KB_CREATION_RETENTION_DAYS:-7}" in service["environment"]
    assert "KB_CREATION_OPERATIONS_ENABLED=${KB_CREATION_OPERATIONS_ENABLED:-false}" in migration_service["environment"]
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

    def _reconcile(tenant: str, _env: object) -> bool:
        calls.append(f"storage:{tenant}")
        return True

    ok = migrate_tenants.run_tenant_migration(
        "acme",
        env=_aurora_env(),
        database_ensurer=_ensure,
        storage_reconciler=_reconcile,
    )
    assert ok is True
    assert calls == ["ensure:acme", "subprocess", "storage:acme"]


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


def test_run_tenant_migration_fails_when_storage_reconciliation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subprocess_calls = 0

    def subprocess_run(*_args, **_kwargs):
        nonlocal subprocess_calls
        subprocess_calls += 1
        return migrate_tenants.subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(migrate_tenants.subprocess, "run", subprocess_run)

    assert not migrate_tenants.run_tenant_migration(
        "acme",
        env={**_aurora_env(), "SKIP_ENSURE_DATABASE": "true"},
        storage_reconciler=lambda _tenant, _env: False,
    )
    assert subprocess_calls == 1


def test_reconcile_tenant_storage_uses_release_retention_for_existing_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.database import tenant_provisioning

    calls: list[tuple[str, int | None, bool, bool, bool | None]] = []

    class _Provisioner:
        async def provision_s3_bucket(
            self,
            tenant: str,
            *,
            temp_object_retention_days: int | None = None,
            create_if_missing: bool = True,
            reconcile_bucket_hardening: bool = True,
            configure_temp_lifecycle: bool | None = None,
        ) -> tuple[str, bool]:
            calls.append(
                (
                    tenant,
                    temp_object_retention_days,
                    create_if_missing,
                    reconcile_bucket_hardening,
                    configure_temp_lifecycle,
                )
            )
            return "bucket", False

    monkeypatch.setattr(tenant_provisioning, "TenantProvisioner", _Provisioner)
    env = {
        "KB_CREATION_OPERATIONS_ENABLED": "true",
        "KB_CREATION_RETENTION_DAYS": "30",
        "ENVIRONMENT": "production",
        "BUCKET_PREFIX": "agentflow",
        "AWS_REGION": "us-east-1",
    }

    assert migrate_tenants.reconcile_tenant_storage("acme", env)
    assert calls == [("acme", 30, False, False, True)]


@pytest.mark.parametrize(
    "env",
    [
        {"KB_CREATION_OPERATIONS_ENABLED": "true", "KB_CREATION_RETENTION_DAYS": "0"},
        {"KB_CREATION_OPERATIONS_ENABLED": "ture"},
    ],
)
def test_reconcile_tenant_storage_rejects_invalid_release_config(env: dict[str, str]) -> None:
    assert not migrate_tenants.reconcile_tenant_storage("acme", env)


def test_reconcile_tenant_storage_requires_explicit_bucket_identity_when_enabled() -> None:
    assert not migrate_tenants.reconcile_tenant_storage(
        "acme",
        {
            "KB_CREATION_OPERATIONS_ENABLED": "true",
            "KB_CREATION_RETENTION_DAYS": "7",
            "BUCKET_PREFIX": "agentflow",
            "AWS_REGION": "us-east-1",
        },
    )


def test_reconcile_tenant_storage_requires_explicit_retention_when_enabled() -> None:
    assert not migrate_tenants.reconcile_tenant_storage(
        "acme",
        {
            "KB_CREATION_OPERATIONS_ENABLED": "true",
            "ENVIRONMENT": "production",
            "BUCKET_PREFIX": "agentflow",
            "AWS_REGION": "us-east-1",
        },
    )


def test_reconcile_tenant_storage_skips_when_durable_creation_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.database import tenant_provisioning

    monkeypatch.setattr(
        tenant_provisioning,
        "TenantProvisioner",
        lambda: (_ for _ in ()).throw(AssertionError("storage must not be touched")),
    )

    assert migrate_tenants.reconcile_tenant_storage("acme", {"KB_CREATION_OPERATIONS_ENABLED": "false"})
