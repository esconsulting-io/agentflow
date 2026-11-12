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

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
import pytest
from sqlalchemy.engine.url import make_url

from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from framework.database import tenant_provisioning as tenant_provisioning_module
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services.s3_service import (
    S3Service,
    TenantStorageNotProvisioned,
    TenantStorageUnavailable,
    get_tenant_s3_bucket_name,
)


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
    initialize = AsyncMock()
    monkeypatch.setattr(TenantProvisioner, "initialize_model_defaults", initialize)
    return initialize


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_provision_tenant_invokes_bootstrap_tenant():
    """Happy path: provisioning reaches the explicit bootstrap call."""
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    bootstrap_mock = AsyncMock(return_value=BootstrapResult(agents_upserted=3))

    with (
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("contoso-dev-acme-pipeline", True))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap_mock),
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boom",
    [
        RuntimeError("bootstrap blew up"),
        TenantBootstrapError(BootstrapResult(errors=["Budget policy initialization failed: retained evidence"])),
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
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=boom)),
        pytest.raises(type(boom)) as raised,
    ):
        await provisioner.provision_tenant("acme")
    assert raised.value is boom
    assert get_current_tenant() is None


@pytest.mark.asyncio
async def test_seed_default_data_logs_structured_bootstrap_failure_details():
    """Fatal bootstrap errors raise, but per-error and warning details stay visible in logs."""
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    bootstrap_error = TenantBootstrapError(
        BootstrapResult(errors=["Agent upsert failed: write failed"], warnings=["Prompt default sync failed: soft"])
    )
    log_messages: dict[str, list[str]] = {"error": [], "warning": [], "info": []}

    class FakeLogger:
        def error(self, message: str, **kwargs):  # noqa: ARG002
            log_messages["error"].append(message)

        def warning(self, message: str, **kwargs):  # noqa: ARG002
            log_messages["warning"].append(message)

        def info(self, message: str, **kwargs):  # noqa: ARG002
            log_messages["info"].append(message)

    with (
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=bootstrap_error)),
        patch("framework.database.tenant_provisioning.logger", FakeLogger()),
        pytest.raises(TenantBootstrapError),
    ):
        await provisioner.seed_default_data("acme")

    assert "Bootstrap error for 'acme': Agent upsert failed: write failed" in log_messages["error"]
    assert "Bootstrap warning for 'acme': Prompt default sync failed: soft" in log_messages["warning"]
    assert any(
        message.startswith("Failed to bootstrap system data for tenant 'acme'") for message in log_messages["error"]
    )
    assert get_current_tenant() is None, "contextvar must be restored to its pre-call value"


@pytest.mark.asyncio
async def test_seed_default_data_uses_tenant_context_without_mutating_env(monkeypatch):
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    seen_tenants: list[str | None] = []
    monkeypatch.setenv("TENANT", "incumbent")

    async def _bootstrap_tenant(_db):
        seen_tenants.append(get_current_tenant())
        return BootstrapResult(agents_upserted=1)

    with (
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", _bootstrap_tenant),
    ):
        await provisioner.seed_default_data("Acme")

    assert seen_tenants == ["acme"]
    assert get_current_tenant() is None
    assert os.environ["TENANT"] == "incumbent"


@pytest.mark.asyncio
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
    assert drop_call[0].as_string() == 'DROP DATABASE "acme"'
    assert result.database_dropped is True
    assert result.s3_bucket == "contoso-dev-acme-pipeline"
    assert result.s3_bucket_deleted is True


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "6543")
    monkeypatch.setenv("POSTGRES_USER", "admin")
    monkeypatch.setenv("POSTGRES_PASSWORD", raw_password)
    monkeypatch.setenv("POSTGRES_ADMIN_DB", "postgres")

    provisioner = TenantProvisioner()
    tenant_dsn = provisioner._get_tenant_connection_string("acme-corp")
    admin_dsn = provisioner._get_admin_connection_string()

    parsed_tenant = make_url(tenant_dsn)
    parsed_admin = make_url(admin_dsn)

    # The raw password must round-trip — no character mangled.
    assert parsed_tenant.password == raw_password
    assert parsed_admin.password == raw_password

    # The serialized DSN must contain the percent-encoded form so downstream
    # consumers (alembic, asyncpg via DATABASE_URL) parse it correctly.
    assert quote_plus(raw_password) in tenant_dsn
    assert quote_plus(raw_password) in admin_dsn

    # Driver and database routing remain correct.
    assert parsed_tenant.drivername == "postgresql+asyncpg"
    assert parsed_tenant.database == "acme-corp"
    assert parsed_tenant.host == "db.internal"
    assert parsed_tenant.port == 6543
    assert parsed_admin.database == "postgres"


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


@pytest.mark.asyncio
async def test_run_migrations_delegates_to_shared_migration_plan_cli(monkeypatch):
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_USER", "admin")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret/ish")
    monkeypatch.setenv("POSTGRES_ADMIN_DB", "postgres")
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b"migrated", b""

    async def create_subprocess_exec(*args: str, **kwargs):
        calls.append((args, kwargs))
        return Process()

    monkeypatch.setattr(tenant_provisioning_module.asyncio, "create_subprocess_exec", create_subprocess_exec)
    provisioner = TenantProvisioner()

    await provisioner.run_migrations("acme")

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[1:] == ("scripts/db_migrate.py", "--migrations-only")
    assert Path(str(kwargs["cwd"]), "scripts", "db_migrate.py").is_file()
    child_env = kwargs["env"]
    assert isinstance(child_env, dict)
    assert make_url(child_env["DATABASE_URL"]).drivername == "postgresql"
    assert make_url(child_env["DATABASE_URL"]).database == "acme"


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
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("contoso-dev-acme-pipeline", False))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=RuntimeError("boom"))),
        pytest.raises(RuntimeError),
    ):
        await provisioner.provision_tenant("acme")

    assert get_current_tenant() == "incumbent", "contextvar must be restored to the incumbent tenant"


@pytest.mark.asyncio
async def test_provision_tenant_provisions_s3_before_database():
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

    assert calls == ["s3", "database"]
    assert result["s3_bucket"] == "contoso-dev-acme-pipeline"
    assert result["s3_bucket_created"] is True


@pytest.mark.asyncio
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
        lifecycle_rules: list[dict] | None = None,
        unsupported_hardening: bool = False,
        lifecycle_error_code: str | None = None,
        transition_default: str | None = None,
        public_access_missing: bool = False,
        encryption_missing: bool = False,
    ):
        self.head_error_code = head_error_code
        self.lifecycle_rules = lifecycle_rules
        self.unsupported_hardening = unsupported_hardening
        self.lifecycle_error_code = lifecycle_error_code
        self.transition_default = transition_default
        self.public_access_missing = public_access_missing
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

    def get_public_access_block(self, **kwargs):
        self.calls.append(("get_public_access_block", kwargs))
        if self.unsupported_hardening:
            raise ClientError({"Error": {"Code": "MalformedXML", "Message": "fake"}}, "GetPublicAccessBlock")
        if self.public_access_missing:
            raise ClientError(
                {"Error": {"Code": "NoSuchPublicAccessBlockConfiguration", "Message": "fake"}},
                "GetPublicAccessBlock",
            )
        return {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            }
        }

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

    def get_bucket_lifecycle_configuration(self, **kwargs):
        self.calls.append(("get_bucket_lifecycle_configuration", kwargs))
        if self.lifecycle_error_code is not None:
            raise ClientError(
                {"Error": {"Code": self.lifecycle_error_code, "Message": "fake"}},
                "GetBucketLifecycleConfiguration",
            )
        if self.lifecycle_rules is None:
            raise ClientError(
                {"Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "fake"}},
                "GetBucketLifecycleConfiguration",
            )
        response = {"Rules": self.lifecycle_rules}
        if self.transition_default is not None:
            response["TransitionDefaultMinimumObjectSize"] = self.transition_default
        return response

    def put_bucket_lifecycle_configuration(self, **kwargs):
        self.calls.append(("put_bucket_lifecycle_configuration", kwargs))
        return {}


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


@pytest.mark.asyncio
async def test_s3_bucket_provisioning_creates_and_hardens_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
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


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_refuses_to_create_missing_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(TenantStorageNotProvisioned):
        await service.ensure_bucket_provisioned(create_if_missing=False)

    assert [name for name, _kwargs in client.calls] == ["head_bucket"]


@pytest.mark.asyncio
async def test_storage_preflight_hardens_a_bucket_that_it_creates(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned(
        create_if_missing=True,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "create_bucket",
        "put_public_access_block",
        "put_bucket_encryption",
        "get_bucket_lifecycle_configuration",
        "put_bucket_lifecycle_configuration",
    ]


@pytest.mark.asyncio
async def test_storage_preflight_fills_missing_hardening_on_existing_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(public_access_missing=True, encryption_missing=True)
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned(
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_public_access_block",
        "get_bucket_encryption",
        "put_public_access_block",
        "put_bucket_encryption",
        "get_bucket_lifecycle_configuration",
        "put_bucket_lifecycle_configuration",
    ]


@pytest.mark.asyncio
async def test_local_s3_endpoint_still_applies_lifecycle_when_hardening_apis_are_unsupported(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    monkeypatch.setenv("S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT", "true")
    monkeypatch.setenv("S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS", "minio")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="http://minio:9000")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned(configure_temp_lifecycle=True) is False

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_bucket_encryption",
        "put_public_access_block",
        "get_bucket_lifecycle_configuration",
        "put_bucket_lifecycle_configuration",
    ]


@pytest.mark.asyncio
async def test_production_s3_endpoint_fails_closed_when_hardening_is_unsupported(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="https://s3.internal")
    service.s3_client = client

    with pytest.raises(ClientError):
        await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == ["head_bucket", "get_bucket_encryption"]


@pytest.mark.asyncio
async def test_custom_s3_endpoint_fails_closed_when_environment_is_unset(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT", "true")
    client = _FakeS3Client(unsupported_hardening=True)
    service = S3Service("acme", endpoint_url="http://minio:9000")
    service.s3_client = client

    with pytest.raises(ClientError):
        await service.ensure_bucket_provisioned()

    assert [name for name, _kwargs in client.calls] == ["head_bucket", "get_bucket_encryption"]


@pytest.mark.asyncio
async def test_local_s3_endpoint_fails_closed_when_lifecycle_is_unsupported(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(lifecycle_error_code="NotImplemented")
    service = S3Service("acme", endpoint_url="http://minio:9000")
    service.s3_client = client

    with pytest.raises(ClientError):
        await service.ensure_bucket_provisioned(
            reconcile_bucket_hardening=False,
            configure_temp_lifecycle=True,
        )

    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_public_access_block",
        "get_bucket_encryption",
        "get_bucket_lifecycle_configuration",
    ]


@pytest.mark.asyncio
async def test_s3_bucket_provisioning_reuses_existing_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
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


@pytest.mark.asyncio
async def test_s3_bucket_provisioning_preserves_unrelated_lifecycle_rules(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    custom_rule = {
        "ID": "customer-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "exports/"},
        "Expiration": {"Days": 30},
    }
    stale_rule = {
        "ID": "agentflow-temporary-object-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "old-temp/"},
        "Expiration": {"Days": 99},
    }
    client = _FakeS3Client(lifecycle_rules=[custom_rule, stale_rule])
    service = S3Service("acme")
    service.s3_client = client

    assert (
        await service.ensure_bucket_provisioned(
            temp_object_retention_days=30,
            configure_temp_lifecycle=True,
        )
        is False
    )

    lifecycle_call = next(kwargs for name, kwargs in client.calls if name == "put_bucket_lifecycle_configuration")
    assert lifecycle_call["LifecycleConfiguration"]["Rules"] == [
        custom_rule,
        {
            "ID": "agentflow-temporary-object-retention",
            "Status": "Enabled",
            "Filter": {"Prefix": "temp/"},
            "Expiration": {"Days": 32},
            "NoncurrentVersionExpiration": {"NoncurrentDays": 32},
        },
    ]


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_never_shortens_existing_managed_retention(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    existing_rule = {
        "ID": "agentflow-temporary-object-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "temp/"},
        "Expiration": {"Days": 32},
    }
    client = _FakeS3Client(lifecycle_rules=[existing_rule])
    service = S3Service("acme")
    service.s3_client = client

    assert (
        await service.ensure_bucket_provisioned(
            temp_object_retention_days=7,
            reconcile_bucket_hardening=False,
            configure_temp_lifecycle=True,
        )
        is False
    )

    lifecycle_call = next(kwargs for name, kwargs in client.calls if name == "put_bucket_lifecycle_configuration")
    assert lifecycle_call["LifecycleConfiguration"]["Rules"][0]["Expiration"] == {"Days": 32}
    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "get_public_access_block",
        "get_bucket_encryption",
        "get_bucket_lifecycle_configuration",
        "put_bucket_lifecycle_configuration",
    ]


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_rejects_shorter_overlapping_rule(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "bucket-wide-short-retention",
                "Status": "Enabled",
                "Filter": {},
                "Expiration": {"Days": 1},
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(RuntimeError, match="before the required"):
        await service.ensure_bucket_provisioned(
            temp_object_retention_days=7,
            reconcile_bucket_hardening=False,
            configure_temp_lifecycle=True,
        )

    assert "put_bucket_lifecycle_configuration" not in [name for name, _kwargs in client.calls]


@pytest.mark.asyncio
async def test_s3_retention_ratchet_does_not_treat_a_safe_rule_as_too_short(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    managed_rule = {
        "ID": "agentflow-temporary-object-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "temp/"},
        "Expiration": {"Days": 90},
    }
    safe_bucket_rule = {
        "ID": "ops-cleanup",
        "Status": "Enabled",
        "Filter": {},
        "Expiration": {"Days": 30},
    }
    client = _FakeS3Client(lifecycle_rules=[managed_rule, safe_bucket_rule])
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned(
        temp_object_retention_days=7,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )


@pytest.mark.asyncio
async def test_s3_tag_only_lifecycle_rule_does_not_cover_untagged_temp_objects(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    tag_rule = {
        "ID": "tagged-scratch",
        "Status": "Enabled",
        "Filter": {"Tag": {"Key": "autodelete", "Value": "1d"}},
        "Expiration": {"Days": 1},
    }
    client = _FakeS3Client(lifecycle_rules=[tag_rule])
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned(
        temp_object_retention_days=7,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )


@pytest.mark.asyncio
async def test_s3_reconciliation_skips_unchanged_lifecycle_write(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    managed_rule = {
        "ID": "agentflow-temporary-object-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "temp/"},
        "Expiration": {"Days": 9},
        "NoncurrentVersionExpiration": {"NoncurrentDays": 9},
    }
    client = _FakeS3Client(lifecycle_rules=[managed_rule])
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned(
        temp_object_retention_days=7,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )
    assert "put_bucket_lifecycle_configuration" not in [name for name, _kwargs in client.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_class", ["GLACIER", "DEEP_ARCHIVE"])
async def test_s3_bucket_reconciliation_rejects_early_archive_transition(monkeypatch, storage_class):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "bucket-wide-archive",
                "Status": "Enabled",
                "Filter": {},
                "Transitions": [{"Days": 1, "StorageClass": storage_class}],
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(RuntimeError, match="archives temp/ objects"):
        await service.ensure_bucket_provisioned(
            temp_object_retention_days=7,
            reconcile_bucket_hardening=False,
            configure_temp_lifecycle=True,
        )


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_allows_directly_readable_transition(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "bucket-wide-infrequent-access",
                "Status": "Enabled",
                "Filter": {},
                "Transitions": [{"Days": 1, "StorageClass": "GLACIER_IR"}],
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    assert not await service.ensure_bucket_provisioned(
        temp_object_retention_days=7,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_rejects_early_dated_archive_transition(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "dated-archive",
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Transitions": [
                    {
                        "Date": datetime.now(timezone.utc) + timedelta(days=1),
                        "StorageClass": "DEEP_ARCHIVE",
                    }
                ],
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(RuntimeError, match="archives temp/ objects"):
        await service.ensure_bucket_provisioned(
            temp_object_retention_days=7,
            reconcile_bucket_hardening=False,
            configure_temp_lifecycle=True,
        )


@pytest.mark.asyncio
async def test_s3_bucket_reconciliation_preserves_transition_default(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client(
        lifecycle_rules=[],
        transition_default="varies_by_storage_class",
    )
    service = S3Service("acme")
    service.s3_client = client

    await service.ensure_bucket_provisioned(
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )

    lifecycle_call = next(kwargs for name, kwargs in client.calls if name == "put_bucket_lifecycle_configuration")
    assert lifecycle_call["TransitionDefaultMinimumObjectSize"] == "varies_by_storage_class"


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_rejects_mismatched_rule(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "agentflow-temporary-object-retention",
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Expiration": {"Days": 9},
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(TenantStorageUnavailable, match="shorter"):
        await service.validate_temporary_object_retention(retention_days=30)


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_is_cached_per_tenant_service(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    client = _FakeS3Client(
        lifecycle_rules=[
            {
                "ID": "agentflow-temporary-object-retention",
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Expiration": {"Days": 9},
            }
        ]
    )
    service = S3Service("acme")
    service.s3_client = client

    await service.validate_temporary_object_retention(retention_days=7)
    await service.validate_temporary_object_retention(retention_days=7)

    assert [name for name, _kwargs in client.calls].count("get_bucket_lifecycle_configuration") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "expected_retryable"),
    [
        ("AccessDenied", False),
        ("InvalidAccessKeyId", False),
        ("InvalidRequest", False),
        ("SlowDown", True),
        ("InternalError", True),
    ],
)
async def test_temporary_object_retention_validation_classifies_s3_failures(
    monkeypatch,
    error_code,
    expected_retryable,
):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    client = _FakeS3Client(lifecycle_error_code=error_code)
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(TenantStorageUnavailable) as caught:
        await service.validate_temporary_object_retention(retention_days=7)

    assert caught.value.retryable is expected_retryable


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_maps_transport_failure_to_retryable(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    client = _FakeS3Client()

    def fail_transport(**_kwargs):
        raise EndpointConnectionError(endpoint_url="http://s3.invalid")

    client.get_bucket_lifecycle_configuration = fail_transport
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(TenantStorageUnavailable) as caught:
        await service.validate_temporary_object_retention(retention_days=7)

    assert caught.value.retryable is True


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_maps_missing_credentials_to_nonretryable(monkeypatch):
    from framework.services import s3_service

    monkeypatch.setenv("ENVIRONMENT", "prod")
    service = S3Service("acme")
    monkeypatch.setattr(s3_service, "run_with_timeout", AsyncMock(side_effect=NoCredentialsError))

    with pytest.raises(TenantStorageUnavailable) as caught:
        await service.validate_temporary_object_retention(retention_days=7)

    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_rejects_missing_lifecycle(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    service = S3Service("acme")
    service.s3_client = _FakeS3Client(lifecycle_error_code="NoSuchLifecycleConfiguration")

    with pytest.raises(TenantStorageUnavailable) as caught:
        await service.validate_temporary_object_retention(retention_days=7)

    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_reports_missing_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    service = S3Service("acme")
    service.s3_client = _FakeS3Client(lifecycle_error_code="NoSuchBucket")

    with pytest.raises(TenantStorageNotProvisioned):
        await service.validate_temporary_object_retention(retention_days=7)


@pytest.mark.asyncio
async def test_temporary_object_retention_validation_maps_executor_timeout_to_retryable(monkeypatch):
    from framework.services import s3_service

    monkeypatch.setenv("ENVIRONMENT", "prod")
    service = S3Service("acme")
    monkeypatch.setattr(s3_service, "run_with_timeout", AsyncMock(side_effect=TimeoutError))

    with pytest.raises(TenantStorageUnavailable) as caught:
        await service.validate_temporary_object_retention(retention_days=7)

    assert caught.value.retryable is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_rule",
    [
        {
            "ID": "agentflow-temporary-object-retention",
            "Status": "Enabled",
            "Filter": {"Prefix": "temp/"},
            "Expiration": {"Days": 9},
            "Transitions": [{"Days": 1, "StorageClass": "DEEP_ARCHIVE"}],
        },
        {
            "ID": "customer-archive",
            "Status": "Enabled",
            "Filter": {},
            "Transitions": [{"Days": 1, "StorageClass": "GLACIER"}],
        },
    ],
    ids=["managed-rule", "overlapping-rule"],
)
async def test_temporary_object_retention_validation_rejects_early_archive_transition(
    monkeypatch,
    unsafe_rule,
):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    managed_rule = {
        "ID": "agentflow-temporary-object-retention",
        "Status": "Enabled",
        "Filter": {"Prefix": "temp/"},
        "Expiration": {"Days": 9},
    }
    lifecycle_rules = [unsafe_rule]
    if unsafe_rule["ID"] != "agentflow-temporary-object-retention":
        lifecycle_rules.insert(0, managed_rule)
    client = _FakeS3Client(lifecycle_rules=lifecycle_rules)
    service = S3Service("acme")
    service.s3_client = client

    with pytest.raises(RuntimeError, match="archives temp/ objects"):
        await service.validate_temporary_object_retention(retention_days=7)


@pytest.mark.asyncio
async def test_tenant_provisioner_forwards_storage_reconciliation_controls(monkeypatch):
    ensure = AsyncMock(return_value=False)
    service = SimpleNamespace(bucket_name="agentflow-prod-acme-pipeline", ensure_bucket_provisioned=ensure)
    monkeypatch.setattr("framework.services.s3_service.get_s3_service", lambda _tenant: service)

    assert await TenantProvisioner().provision_s3_bucket(
        "acme",
        temp_object_retention_days=30,
        create_if_missing=False,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    ) == ("agentflow-prod-acme-pipeline", False)
    ensure.assert_awaited_once_with(
        temp_object_retention_days=30,
        create_if_missing=False,
        reconcile_bucket_hardening=False,
        configure_temp_lifecycle=True,
    )


@pytest.mark.asyncio
async def test_s3_bucket_provisioning_omits_location_constraint_for_us_east_1(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    client = _FakeS3Client(head_error_code="404")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is True

    create_bucket_call = next(kwargs for name, kwargs in client.calls if name == "create_bucket")
    assert create_bucket_call == {"Bucket": "agentflow-dev-acme-pipeline"}


@pytest.mark.asyncio
async def test_s3_bucket_deletion_removes_versions_delete_markers_and_current_objects(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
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


@pytest.mark.asyncio
async def test_s3_bucket_deletion_is_idempotent_when_bucket_is_absent(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeTenantBucketS3Client(head_error_code="NoSuchBucket")
    service = S3Service("acme")
    service.s3_client = client

    assert await service.delete_bucket_and_all_objects() is False
    assert client.delete_objects_calls == []
    assert client.delete_bucket_calls == []


@pytest.mark.asyncio
async def test_s3_bucket_deletion_fails_closed_on_partial_batch_error(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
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
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    digest = hashlib.sha256(b"acme_corp").hexdigest()[:8]

    assert get_tenant_s3_bucket_name("acme_corp") == f"agentflow-dev-acme-corp-{digest}-pipeline"
    assert get_tenant_s3_bucket_name("acme-corp") == "agentflow-dev-acme-corp-pipeline"
