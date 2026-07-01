"""Unit tests for ``TenantProvisioner.provision_tenant``.

Pins two production-safety invariants:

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

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

from botocore.exceptions import ClientError
import pytest
from sqlalchemy.engine.url import make_url

from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services.s3_service import S3Service, get_tenant_s3_bucket_name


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


@pytest.mark.asyncio
async def test_provision_tenant_invokes_bootstrap_tenant():
    """Happy path: provisioning reaches the explicit bootstrap call."""
    provisioner = TenantProvisioner()
    fake_db = SimpleNamespace()
    bootstrap_mock = AsyncMock(return_value=BootstrapResult(agents_upserted=3))

    with (
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("syncly-dev-acme-pipeline", True))),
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
    assert result["s3_bucket"] == "syncly-dev-acme-pipeline"
    assert result["s3_bucket_created"] is True
    assert result["errors"] == []
    assert get_current_tenant() is None, "contextvar must be restored to its pre-call value"


@pytest.mark.asyncio
async def test_provision_tenant_canonicalizes_tenant_before_each_step():
    provisioner = TenantProvisioner()
    create_database = AsyncMock(return_value=True)
    run_migrations = AsyncMock(return_value=None)
    seed_default_data = AsyncMock(return_value=None)
    provision_s3_bucket = AsyncMock(return_value=("syncly-dev-acme-corp-pipeline", True))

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
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("syncly-dev-acme-pipeline", False))),
        patch.object(provisioner, "create_database", AsyncMock(return_value=True)),
        patch.object(provisioner, "run_migrations", AsyncMock(return_value=None)),
        patch("framework.database.connection.get_database", AsyncMock(return_value=fake_db)),
        patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", AsyncMock(side_effect=boom)),
        pytest.raises(RuntimeError, match="bootstrap blew up"),
    ):
        await provisioner.provision_tenant("acme")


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

    monkeypatch.setattr(
        "framework.database.tenant_provisioning.asyncpg.connect",
        AsyncMock(return_value=FakeConnection()),
    )
    with patch.object(provisioner, "database_exists", AsyncMock(return_value=True)):
        assert await provisioner.deprovision_tenant("Acme", force=True) is True

    terminate_call, drop_call = execute_calls
    assert "$1" in str(terminate_call[0])
    assert "'acme'" not in str(terminate_call[0])
    assert terminate_call[1:] == ("acme",)
    assert drop_call == ('DROP DATABASE "acme"',)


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
        patch.object(provisioner, "provision_s3_bucket", AsyncMock(return_value=("syncly-dev-acme-pipeline", False))),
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
        return "syncly-dev-acme-pipeline", True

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
    assert result["s3_bucket"] == "syncly-dev-acme-pipeline"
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
    def __init__(self, *, head_error_code: str | None = None):
        self.head_error_code = head_error_code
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
        return {}

    def put_bucket_encryption(self, **kwargs):
        self.calls.append(("put_bucket_encryption", kwargs))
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
async def test_s3_bucket_provisioning_reuses_existing_bucket(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    client = _FakeS3Client()
    service = S3Service("acme")
    service.s3_client = client

    assert await service.ensure_bucket_provisioned() is False
    assert [name for name, _kwargs in client.calls] == [
        "head_bucket",
        "put_public_access_block",
        "put_bucket_encryption",
    ]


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


def test_tenant_s3_bucket_name_normalizes_database_valid_underscore_tenants(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("BUCKET_PREFIX", "agentflow")
    digest = hashlib.sha256(b"acme_corp").hexdigest()[:8]

    assert get_tenant_s3_bucket_name("acme_corp") == f"agentflow-dev-acme-corp-{digest}-pipeline"
    assert get_tenant_s3_bucket_name("acme-corp") == "agentflow-dev-acme-corp-pipeline"
