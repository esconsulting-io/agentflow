"""Unit tests for ``TenantProvisioner`` resource lifecycle behavior.

Pins two production-safety invariants:

* ``bootstrap_tenant`` is called exactly once at the end of the provisioning
  flow — never skipped. Lazy-on-first-request bootstrap is a real ops hazard
  because a crash between "create DB" and "first request" leaves a tenant
  half-provisioned that lazy code later treats as fresh.
* A ``bootstrap_tenant`` failure propagates out of ``provision_tenant``
  instead of being swallowed into a ``result['errors']`` list that callers
  routinely ignore.
* Deprovisioning removes versioned tenant S3 storage before the database,
  fails closed on partial deletion, and remains safe to retry.

External dependencies (``create_database``, ``run_migrations``,
``get_database``) are patched at the module boundary so these tests stay
hermetic — the contract under test is "provisioner calls bootstrap", not
the behaviour of bootstrap itself (covered by other unit tests).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

from botocore.exceptions import ClientError
import pytest
from sqlalchemy.engine.url import make_url

from agentflow_core.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from agentflow_core.database import tenant_provisioning as tenant_provisioning_module
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.storage.s3_service import (
    S3Service,
    get_tenant_s3_bucket_name,
)
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.fixture(autouse=True)
def _clear_tenant_contextvar(monkeypatch: pytest.MonkeyPatch):
    """Guarantee a clean tenant contextvar on entry and exit.

    Provisioning temporarily pins tenant context; a leak here would poison
    downstream tests that assume no tenant is pinned.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unit:secret@db.internal:5432/incumbent")
    set_current_tenant(None)
    yield
    set_current_tenant(None)


@pytest.fixture(autouse=True)
def model_defaults(monkeypatch: pytest.MonkeyPatch):
    """Keep real model persistence at its PostgreSQL integration-test boundary."""
    monkeypatch.setattr(
        "agentflow_core.database.tenant_provisioning.register_migrated_tenant", lambda _tenant, **_kwargs: None
    )

    @asynccontextmanager
    async def maintenance(_self, _tenant):
        yield SimpleNamespace(execute=AsyncMock())

    monkeypatch.setattr(TenantProvisioner, "provisioning_session", maintenance)
    monkeypatch.setattr(TenantProvisioner, "catalog_session", maintenance)
    monkeypatch.setattr(tenant_provisioning_module, "catalog_settings", AsyncMock(return_value=None))
    monkeypatch.setattr(tenant_provisioning_module, "write_receipt", AsyncMock())
    initialize = AsyncMock()
    monkeypatch.setattr(TenantProvisioner, "initialize_model_defaults", initialize)
    return initialize


async def test_create_database_uses_composable_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    provisioner = TenantProvisioner()
    execute = AsyncMock()
    close = AsyncMock()
    connection = SimpleNamespace(execute=execute, close=close)
    monkeypatch.setattr(provisioner, "_connect_admin_database", AsyncMock(return_value=connection))
    monkeypatch.setattr(provisioner, "database_exists", AsyncMock(return_value=False))

    assert await provisioner.create_database("acme-prod_1") is True

    statement = execute.await_args.args[0]
    assert statement.as_string() == 'CREATE DATABASE "acme-prod_1"'
    close.assert_awaited_once()


async def test_create_database_identifier_escapes_even_if_validation_regresses(monkeypatch: pytest.MonkeyPatch) -> None:
    malicious_name = 'acme"; DROP DATABASE postgres; --'
    provisioner = TenantProvisioner()
    execute = AsyncMock()
    connection = SimpleNamespace(execute=execute, close=AsyncMock())
    monkeypatch.setattr(tenant_provisioning_module, "validate_tenant_name", lambda value: value)
    monkeypatch.setattr(provisioner, "database_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(provisioner, "_connect_admin_database", AsyncMock(return_value=connection))

    assert await provisioner.create_database(malicious_name) is True

    assert execute.await_args.args[0].as_string() == 'CREATE DATABASE "acme""; DROP DATABASE postgres; --"'


@pytest.mark.parametrize("tenant", ['acme"; DROP DATABASE postgres; --', "../acme", "acme.prod"])
async def test_create_database_rejects_invalid_tenant_name_before_connecting(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioner = TenantProvisioner()
    connect = AsyncMock()
    monkeypatch.setattr(provisioner, "_connect_admin_database", connect)

    with pytest.raises(ValueError, match="Invalid tenant name"):
        await provisioner.create_database(tenant)

    connect.assert_not_awaited()


async def test_provision_tenant_invokes_bootstrap_tenant():
    """Happy path: provisioning reaches the explicit bootstrap call."""
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    bootstrap_mock = AsyncMock(return_value=BootstrapResult(agents_upserted=3))

    with (
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("contoso-dev-acme-pipeline", True))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap_mock),
    ):
        result = await provisioner.provision_tenant("acme")

    assert bootstrap_mock.await_count == 1, "bootstrap_tenant must be invoked exactly once"
    assert bootstrap_mock.await_args.args == (fake_db,), "bootstrap_tenant must receive the tenant-scoped DB"
    assert result["database_created"] is True
    assert result["migrations_run"] is True
    assert result["data_seeded"] is True
    assert result["s3_bucket"] == "contoso-dev-acme-pipeline"
    assert result["s3_bucket_created"] is True
    assert result["errors"] == []
    assert get_current_tenant() is None, "contextvar must be restored to its pre-call value"


async def test_provision_tenant_canonicalizes_tenant_before_each_step():
    provisioner = TenantProvisioner()
    create_database = AsyncMock(return_value=True)
    run_migrations = AsyncMock(return_value=None)
    seed_default_data = AsyncMock(return_value=None)
    provision_s3_bucket = AsyncMock(return_value=("contoso-dev-acme-corp-pipeline", True))

    with (
        patch.object(provisioner, "provision_s3_bucket", provision_s3_bucket),
        patch.object(provisioner, "create_database", create_database),
        patch.object(provisioner, "run_migrations", run_migrations),
        patch.object(provisioner, "seed_default_data", seed_default_data),
    ):
        result = await provisioner.provision_tenant("Acme-Corp")

    assert result["tenant"] == "acme-corp"
    provision_s3_bucket.assert_awaited_once_with("acme-corp")
    create_database.assert_awaited_once_with("acme-corp")
    run_migrations.assert_awaited_once_with("acme-corp")
    seed_default_data.assert_awaited_once_with("acme-corp")


@pytest.mark.parametrize(
    "boom",
    [
        RuntimeError("bootstrap blew up"),
        TenantBootstrapError("acme", "budget policies", RuntimeError("retained evidence")),
    ],
)
async def test_provision_tenant_propagates_bootstrap_failure(boom):
    """A bootstrap failure must raise out of ``provision_tenant`` — not be swallowed.

    Swallowing would let callers treat a half-provisioned tenant as ready and
    let lazy-on-first-request bootstrap skip the retry because the cached
    "bootstrapped" flag would flip on the next request anyway.
    """
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()

    with (
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("contoso-dev-acme-pipeline", False))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=boom)),
        pytest.raises(type(boom)) as raised,
    ):
        await provisioner.provision_tenant("acme")
    assert raised.value is boom
    assert get_current_tenant() is None


async def test_seed_default_data_uses_tenant_context_without_mutating_env(monkeypatch):
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    seen_tenants: list[str | None] = []
    monkeypatch.setenv("TENANT", "incumbent")

    async def _bootstrap_tenant(_db):
        seen_tenants.append(get_current_tenant())
        return BootstrapResult(agents_upserted=1)

    with (
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", _bootstrap_tenant),
    ):
        await provisioner.seed_default_data("Acme")

    assert seen_tenants == ["acme"]
    assert get_current_tenant() is None
    assert os.environ["TENANT"] == "incumbent"


async def test_deprovision_force_parameterizes_connection_termination(monkeypatch):
    provisioner = TenantProvisioner()
    execute_calls: list[tuple[object, ...]] = []

    class FakeConnection:
        async def execute(self, *args):
            execute_calls.append(args)

        async def close(self) -> None:
            return None

    monkeypatch.setattr(provisioner, "_connect_admin_database", AsyncMock(return_value=FakeConnection()))
    with (
        patch.object(provisioner, "database_exists", AsyncMock(return_value=True)),
        patch.object(
            provisioner,
            "deprovision_s3_bucket",
            AsyncMock(return_value=("contoso-dev-acme-pipeline", True)),
        ),
    ):
        result = await provisioner.deprovision_tenant("Acme", force=True)

    terminate_call, drop_call = execute_calls
    assert "%s" in str(terminate_call[0])
    assert "'acme'" not in str(terminate_call[0])
    assert terminate_call[1:] == (("acme",),)
    assert drop_call[0].as_string() == 'DROP DATABASE "acme" WITH (FORCE)'
    assert result.database_dropped is True
    assert result.s3_bucket == "contoso-dev-acme-pipeline"
    assert result.s3_bucket_deleted is True


async def test_deprovision_tenant_deletes_s3_before_database(monkeypatch):
    provisioner = TenantProvisioner()
    calls: list[str] = []

    async def _deprovision_s3_bucket(_tenant: str) -> tuple[str, bool]:
        calls.append("s3")
        return "contoso-dev-acme-pipeline", True

    class FakeConnection:
        async def execute(self, *_args):
            calls.append("database")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(provisioner, "_connect_admin_database", AsyncMock(return_value=FakeConnection()))
    with (
        patch.object(provisioner, "database_exists", AsyncMock(return_value=True)),
        patch.object(provisioner, "deprovision_s3_bucket", _deprovision_s3_bucket),
    ):
        result = await provisioner.deprovision_tenant("acme")

    assert calls == ["s3", "database"]
    assert result.resources_deleted is True


async def test_deprovision_tenant_keeps_database_when_s3_deletion_fails(monkeypatch):
    provisioner = TenantProvisioner()
    connect = AsyncMock()
    monkeypatch.setattr(provisioner, "_connect_admin_database", connect)

    with (
        patch.object(provisioner, "database_exists", AsyncMock(return_value=True)),
        patch.object(
            provisioner,
            "deprovision_s3_bucket",
            AsyncMock(side_effect=RuntimeError("bucket deletion failed")),
        ),
        pytest.raises(RuntimeError, match="bucket deletion failed"),
    ):
        await provisioner.deprovision_tenant("acme")

    connect.assert_not_awaited()


async def test_deprovision_tenant_retries_database_after_bucket_was_deleted(monkeypatch):
    provisioner = TenantProvisioner()
    drop_attempts = 0

    class FakeConnection:
        async def execute(self, *_args):
            nonlocal drop_attempts
            drop_attempts += 1
            if drop_attempts == 1:
                raise RuntimeError("database drop failed")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        provisioner,
        "_connect_admin_database",
        AsyncMock(side_effect=[FakeConnection(), FakeConnection()]),
    )
    deprovision_s3_bucket = AsyncMock(
        side_effect=[
            ("contoso-dev-acme-pipeline", True),
            ("contoso-dev-acme-pipeline", False),
        ]
    )

    with (
        patch.object(provisioner, "database_exists", AsyncMock(return_value=True)),
        patch.object(provisioner, "deprovision_s3_bucket", deprovision_s3_bucket),
    ):
        with pytest.raises(RuntimeError, match="database drop failed"):
            await provisioner.deprovision_tenant("acme")
        result = await provisioner.deprovision_tenant("acme")

    assert deprovision_s3_bucket.await_count == 2
    assert result.database_dropped is True
    assert result.s3_bucket_deleted is False


async def test_deprovision_tenant_removes_orphan_bucket_when_database_is_absent(monkeypatch):
    provisioner = TenantProvisioner()
    connect = AsyncMock()
    monkeypatch.setattr(provisioner, "_connect_admin_database", connect)

    with (
        patch.object(provisioner, "database_exists", AsyncMock(return_value=False)),
        patch.object(
            provisioner,
            "deprovision_s3_bucket",
            AsyncMock(return_value=("contoso-dev-acme-pipeline", True)),
        ),
    ):
        result = await provisioner.deprovision_tenant("acme")

    assert result.database_dropped is False
    assert result.s3_bucket_deleted is True
    assert result.resources_deleted is True
    connect.assert_not_awaited()


def test_connection_strings_percent_encode_special_characters_in_password(monkeypatch):
    """Passwords containing reserved DSN characters must be percent-encoded.

    A hand-built f-string DSN would corrupt the URL when the password contains
    ``@`` (separator before host), ``/`` (separator before database), or ``:``
    (separator before password). ``URL.create`` handles encoding.
    """
    raw_password = "p@ss/w:rd#01"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "6543")
    monkeypatch.setenv("POSTGRES_USER", "admin")
    monkeypatch.setenv("POSTGRES_PASSWORD", raw_password)
    monkeypatch.setenv("POSTGRES_ADMIN_DB", "postgres")

    provisioner = TenantProvisioner()
    tenant_dsn = provisioner._get_tenant_connection_string("acme-corp")

    parsed_tenant = make_url(tenant_dsn)

    # The raw password must round-trip — no character mangled.
    assert parsed_tenant.password == raw_password

    # The serialized DSN must contain the percent-encoded form so downstream
    # consumers (alembic, asyncpg via DATABASE_URL) parse it correctly.
    assert quote_plus(raw_password) in tenant_dsn

    # Driver and database routing remain correct.
    assert parsed_tenant.drivername == "postgresql+asyncpg"
    assert parsed_tenant.database == "acme-corp"
    assert parsed_tenant.host == "db.internal"
    assert parsed_tenant.port == 6543


def test_connection_parameters_fall_back_to_database_url(monkeypatch):
    """API runtime only needs ``DATABASE_URL``; provisioner must not default to localhost."""
    for key in (
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "AURORA_ENDPOINT",
        "AURORA_PORT",
        "AURORA_USERNAME",
        "AURORA_PASSWORD",
        "POSTGRES_ADMIN_DB",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://runtime:p%40ss@db.internal:6543/incumbent")

    provisioner = TenantProvisioner()

    assert provisioner.host == "db.internal"
    assert provisioner.port == 6543
    assert provisioner.username == "runtime"
    assert provisioner.password == "p@ss"
    assert provisioner.admin_database == "postgres"


def test_connection_parameters_prefer_aurora_env_over_database_url(monkeypatch):
    """AgentFlow infra may provide Core API-style AURORA_* values."""
    for key in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_ADMIN_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://runtime:secret@wrong.internal:5432/incumbent")
    monkeypatch.setenv("AURORA_ENDPOINT", "aurora.internal")
    monkeypatch.setenv("AURORA_PORT", "7654")
    monkeypatch.setenv("AURORA_USERNAME", "aurora_user")
    monkeypatch.setenv("AURORA_PASSWORD", "aurora_secret")

    provisioner = TenantProvisioner()

    assert provisioner.host == "aurora.internal"
    assert provisioner.port == 7654
    assert provisioner.username == "aurora_user"
    assert provisioner.password == "aurora_secret"


def test_run_migrations_uses_sync_driver_in_database_url(monkeypatch):
    """Alembic needs a sync driver — verify the DATABASE_URL handed to the
    subprocess uses ``postgresql://`` (no ``+asyncpg``) without a fragile
    string ``replace`` on the asyncpg DSN.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_USER", "admin")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret/ish")
    monkeypatch.setenv("POSTGRES_ADMIN_DB", "postgres")

    provisioner = TenantProvisioner()
    sync_url = provisioner._build_connection_url("acme", drivername="postgresql").render_as_string(hide_password=False)
    parsed = make_url(sync_url)

    assert parsed.drivername == "postgresql"
    assert "+asyncpg" not in sync_url
    assert parsed.database == "acme"
    # Round-trip the password through the parsed URL — a hand-built f-string
    # DSN would mangle the slash, since ``/`` is the database separator.
    assert parsed.password == "secret/ish"


async def test_run_migrations_delegates_to_shared_migration_plan_cli(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_USER", "admin")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret/ish")
    monkeypatch.setenv("POSTGRES_ADMIN_DB", "postgres")
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []
    spawn = asyncio.create_subprocess_exec

    async def create_subprocess_exec(*args: str, **kwargs):
        calls.append((args, kwargs))
        return await spawn(
            sys.executable,
            "-c",
            "print('migrated')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    monkeypatch.setattr(tenant_provisioning_module.asyncio, "create_subprocess_exec", create_subprocess_exec)
    provisioner = TenantProvisioner()

    await provisioner.run_migrations("acme")

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[1:] == ("-m", "agentflow_core.scripts.db_migrate", "--migrations-only")
    assert "cwd" not in kwargs
    child_env = kwargs["env"]
    assert isinstance(child_env, dict)
    assert make_url(child_env["DATABASE_URL"]).drivername == "postgresql"
    assert make_url(child_env["DATABASE_URL"]).database == "acme"


async def test_migration_output_over_its_cap_kills_the_child_and_fails_the_migration(monkeypatch):
    monkeypatch.setattr(tenant_provisioning_module, "MIGRATION_OUTPUT_MAX_BYTES", 4096)
    spawn = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def endless_migration(*_args: str, **_kwargs):
        child = await spawn(
            sys.executable,
            "-c",
            "import sys\nwhile True:\n    sys.stderr.write('x' * 4096)\n",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        children.append(child)
        return child

    monkeypatch.setattr(tenant_provisioning_module.asyncio, "create_subprocess_exec", endless_migration)

    with pytest.raises(RuntimeError, match="^Migration failed: migration stderr exceeded 4096 bytes"):
        await asyncio.wait_for(TenantProvisioner().run_migrations("acme"), timeout=60)
    assert [child.returncode for child in children] == [-signal.SIGKILL]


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
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("contoso-dev-acme-pipeline", False))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=RuntimeError("boom"))
        ),
        pytest.raises(RuntimeError),
    ):
        await provisioner.provision_tenant("acme")

    assert get_current_tenant() == "incumbent", "contextvar must be restored to the incumbent tenant"


async def test_provision_tenant_records_database_before_storage_side_effects():
    provisioner = TenantProvisioner()
    calls: list[str] = []

    async def _provision_s3_bucket(_tenant: str) -> tuple[str, bool]:
        calls.append("s3")
        return "contoso-dev-acme-pipeline", True

    async def _create_database(_tenant: str) -> bool:
        calls.append("database")
        return True

    with (
        patch.object(provisioner, "provision_s3_bucket", _provision_s3_bucket),
        patch.object(provisioner, "create_database", _create_database),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch.object(provisioner, "seed_default_data", AsyncMock(return_value=None)),
    ):
        result = await provisioner.provision_tenant("acme")

    assert calls == ["database", "s3"]
    assert result["s3_bucket"] == "contoso-dev-acme-pipeline"
    assert result["s3_bucket_created"] is True


async def test_provision_tenant_can_skip_s3_bucket_provisioning():
    provisioner = TenantProvisioner()
    provision_s3_bucket = AsyncMock()

    with (
        patch.object(provisioner, "provision_s3_bucket", provision_s3_bucket),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch.object(provisioner, "seed_default_data", AsyncMock(return_value=None)),
    ):
        result = await provisioner.provision_tenant("acme", provision_s3_bucket=False)

    provision_s3_bucket.assert_not_awaited()
    assert result["s3_bucket"] is None
    assert result["s3_bucket_created"] is False


class _FakeS3Client:
    def __init__(
        self,
        *,
        head_error_code: str | None = None,
        unsupported_hardening: bool = False,
        encryption_missing: bool = False,
    ):
        self.head_error_code = head_error_code
        self.unsupported_hardening = unsupported_hardening
        self.encryption_missing = encryption_missing
        self.calls: list[tuple[str, dict]] = []

    def head_bucket(self, **kwargs):
        self.calls.append(("head_bucket", kwargs))
        if self.head_error_code is None:
            return {}
        raise ClientError({"Error": {"Code": self.head_error_code, "Message": "fake"}}, "HeadBucket")

    def create_bucket(self, **kwargs):
        self.calls.append(("create_bucket", kwargs))
        return {}

    def put_public_access_block(self, **kwargs):
        self.calls.append(("put_public_access_block", kwargs))
        if self.unsupported_hardening:
            raise ClientError({"Error": {"Code": "MalformedXML", "Message": "fake"}}, "PutPublicAccessBlock")
        return {}

    def put_bucket_encryption(self, **kwargs):
        self.calls.append(("put_bucket_encryption", kwargs))
        if self.unsupported_hardening:
            raise ClientError({"Error": {"Code": "NotImplemented", "Message": "fake"}}, "PutBucketEncryption")
        return {}

    def get_bucket_encryption(self, **kwargs):
        self.calls.append(("get_bucket_encryption", kwargs))
        if self.unsupported_hardening:
            raise ClientError({"Error": {"Code": "NotImplemented", "Message": "fake"}}, "GetBucketEncryption")
        if self.encryption_missing:
            raise ClientError(
                {"Error": {"Code": "ServerSideEncryptionConfigurationNotFoundError", "Message": "fake"}},
                "GetBucketEncryption",
            )
        return {
            "ServerSideEncryptionConfiguration": {
                "Rules": [
                    {
                        "ApplyServerSideEncryptionByDefault": {
                            "SSEAlgorithm": "aws:kms",
                            "KMSMasterKeyID": "alias/customer-key",
                        },
                        "BucketKeyEnabled": True,
                    }
                ]
            }
        }


class _FakeTenantBucketPaginator:
    def __init__(self, pages: list[dict]):
        self.pages = pages
        self.calls: list[dict] = []

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        yield from self.pages


class _FakeTenantBucketS3Client:
    def __init__(
        self,
        *,
        version_pages: list[dict] | None = None,
        object_pages: list[dict] | None = None,
        head_error_code: str | None = None,
        delete_responses: list[dict] | None = None,
    ):
        self.version_paginator = _FakeTenantBucketPaginator(version_pages or [])
        self.object_paginator = _FakeTenantBucketPaginator(object_pages or [])
        self.head_error_code = head_error_code
        self.delete_responses = list(delete_responses or [])
        self.delete_objects_calls: list[dict] = []
        self.delete_bucket_calls: list[dict] = []

    def head_bucket(self, **_kwargs):
        if self.head_error_code is not None:
            raise ClientError({"Error": {"Code": self.head_error_code, "Message": "fake"}}, "HeadBucket")
        return {}

    def get_paginator(self, name: str):
        if name == "list_object_versions":
            return self.version_paginator
        if name == "list_objects_v2":
            return self.object_paginator
        raise AssertionError(f"Unexpected paginator: {name}")

    def delete_objects(self, **kwargs):
        self.delete_objects_calls.append(kwargs)
        return self.delete_responses.pop(0) if self.delete_responses else {}

    def delete_bucket(self, **kwargs):
        self.delete_bucket_calls.append(kwargs)
        return {}


async def test_s3_bucket_provisioning_creates_and_hardens_bucket(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is True

    assert service.bucket_name == "agentflow-dev-acme-pipeline"
    assert client.calls == [
        ("head_bucket", {"Bucket": "agentflow-dev-acme-pipeline"}),
        (
            "create_bucket",
            {
                "Bucket": "agentflow-dev-acme-pipeline",
                "CreateBucketConfiguration": {"LocationConstraint": "us-west-2"},
            },
        ),
        (
            "put_public_access_block",
            {
                "Bucket": "agentflow-dev-acme-pipeline",
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            },
        ),
        (
            "put_bucket_encryption",
            {
                "Bucket": "agentflow-dev-acme-pipeline",
                "ServerSideEncryptionConfiguration": {
                    "Rules": [
                        {
                            "ApplyServerSideEncryptionByDefault": {
                                "SSEAlgorithm": "AES256",
                            },
                        }
                    ],
                },
            },
        ),
    ]


async def test_storage_preflight_hardens_a_bucket_that_it_creates(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "create_bucket",
        "put_public_access_block",
        "put_bucket_encryption",
    ]


async def test_storage_preflight_fills_missing_hardening_on_existing_bucket(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeS3Client(encryption_missing=True)
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_bucket_encryption",
        "put_public_access_block",
        "put_bucket_encryption",
    ]


async def test_local_s3_endpoint_tolerates_unsupported_hardening_apis(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    configure_process_settings(monkeypatch, S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT="true")
    configure_process_settings(monkeypatch, S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS="minio")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="http://minio:9000")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is False

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_bucket_encryption",
        "put_public_access_block",
    ]


async def test_production_s3_endpoint_fails_closed_when_hardening_is_unsupported(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="https://s3.internal")
    service.s3_client = client

    with pytest.raises(ClientError):
        await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == ["head_bucket", "get_bucket_encryption"]


async def test_custom_s3_endpoint_fails_closed_when_environment_is_unset(monkeypatch):
    reset_process_settings(monkeypatch, "ENVIRONMENT")
    configure_process_settings(monkeypatch, S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT="true")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="http://minio:9000")
    service.s3_client = client

    with pytest.raises(ClientError):
        await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == ["head_bucket", "get_bucket_encryption"]


async def test_s3_bucket_provisioning_reuses_existing_bucket(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeS3Client()
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is False
    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_bucket_encryption",
        "put_public_access_block",
    ]


def test_s3_client_kwargs_include_session_token(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "temporary-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "temporary-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "temporary-session-token")

    assert S3Service("acme")._client_kwargs()["aws_session_token"] == "temporary-session-token"


async def test_s3_bucket_provisioning_omits_location_constraint_for_us_east_1(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is True

    create_bucket_call = next(kwargs for name, kwargs in client.calls if name == "create_bucket")
    assert create_bucket_call == {"Bucket": "agentflow-dev-acme-pipeline"}


async def test_s3_bucket_deletion_removes_versions_delete_markers_and_current_objects(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    versions = [{"Key": f"versioned/{index}", "VersionId": f"v{index}"} for index in range(1001)]
    client = _FakeTenantBucketS3Client(
        version_pages=[
            {"Versions": versions[:1000]},
            {
                "Versions": versions[1000:],
                "DeleteMarkers": [{"Key": "deleted/key", "VersionId": "marker-1"}],
            },
        ],
        object_pages=[{"Contents": [{"Key": "unversioned/key"}]}],
    )
    service = S3Service("acme")
    service.s3_client = client

    assert await service.delete_bucket_and_all_objects() is True

    assert [len(call["Delete"]["Objects"]) for call in client.delete_objects_calls] == [1000, 2, 1]
    assert client.delete_objects_calls[1]["Delete"]["Objects"] == [
        {"Key": "versioned/1000", "VersionId": "v1000"},
        {"Key": "deleted/key", "VersionId": "marker-1"},
    ]
    assert client.delete_objects_calls[2]["Delete"]["Objects"] == [{"Key": "unversioned/key"}]
    assert client.delete_bucket_calls == [{"Bucket": "agentflow-dev-acme-pipeline"}]


async def test_s3_bucket_deletion_is_idempotent_when_bucket_is_absent(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeTenantBucketS3Client(head_error_code="NoSuchBucket")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.delete_bucket_and_all_objects() is False
    assert client.delete_objects_calls == []
    assert client.delete_bucket_calls == []


async def test_s3_bucket_deletion_fails_closed_on_partial_batch_error(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    client = _FakeTenantBucketS3Client(
        version_pages=[{"Versions": [{"Key": "versioned/key", "VersionId": "v1"}]}],
        delete_responses=[{"Errors": [{"Key": "versioned/key", "Code": "AccessDenied"}]}],
    )
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(RuntimeError, match="Failed to delete 1 object revisions"):
        await service.delete_bucket_and_all_objects()

    assert client.delete_bucket_calls == []


def test_tenant_s3_bucket_name_normalizes_database_valid_underscore_tenants(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    digest = hashlib.sha256(b"acme_corp").hexdigest()[:8]

    assert get_tenant_s3_bucket_name("acme_corp") == f"agentflow-dev-acme-corp-{digest}-pipeline"
    assert get_tenant_s3_bucket_name("acme-corp") == "agentflow-dev-acme-corp-pipeline"


async def test_cancelled_migration_stops_and_drains_its_actual_child_before_releasing_owner(monkeypatch):
    import asyncio
    import sys

    provisioner = TenantProvisioner()
    started = asyncio.Event()
    original_spawn = asyncio.create_subprocess_exec
    child = None

    async def spawn_fixture(*_args, **_kwargs):
        nonlocal child
        child = await original_spawn(
            sys.executable,
            "-c",
            "import time; print('ready',flush=True); time.sleep(60)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert await child.stdout.readline() == b"ready\n"
        started.set()
        return child

    monkeypatch.setattr(tenant_provisioning_module.asyncio, "create_subprocess_exec", spawn_fixture)
    task = asyncio.create_task(provisioner.run_migrations("acme"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert child.returncode is not None
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.communicate()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
