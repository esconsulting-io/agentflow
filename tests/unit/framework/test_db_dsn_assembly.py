"""Regression tests for database DSN assembly.

These pin the URL-construction contracts in ``framework.database.connection``.
The module must:
- URL-encode passwords with special characters (so an asyncpg connect doesn't
  receive a malformed authority section).
- Substitute the tenant name into the database path without touching the rest
  of the URL (host, port, query string).
- Normalize bare ``postgresql://`` / ``postgres://`` schemes to
  ``postgresql+asyncpg://`` so the SQLAlchemy async dialect resolves.
- Cope with templates that omit the port, include a query string, or use an
  IPv6 host.

The tests poke directly at the private builders. The public callers
(``get_database``, ``set_current_tenant``) layer on top of these — pinning the
builders pins the routing contract.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import SQLAlchemyError

from framework.database import base as database_base, connection as connection_module
from framework.database.connection import (
    _build_healthcheck_database_url,
    _build_tenant_database_url,
    parse_database_url,
)
from framework.tenant_scope import CURRENT_TENANT


def _reset_connection_state() -> None:
    connection_module._reset_tenant_registry_for_testing()
    connection_module.readiness_database.instance = None


@pytest.fixture(autouse=True)
def _clear_aurora_env(monkeypatch):
    """Strip Aurora and DATABASE_URL env vars so each test sets exactly what it needs."""
    for var in (
        "AURORA_ENDPOINT",
        "AURORA_USERNAME",
        "AURORA_PASSWORD",
        "AURORA_PORT",
        "DATABASE_URL",
        "DB_ECHO",
        "DB_HEALTHCHECK_DATABASE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_PRE_PING",
        "DB_POOL_RECYCLE",
        "DB_POOL_SIZE",
        "DB_POOL_TIMEOUT",
        "DB_POOL_USE_LIFO",
        "TENANT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(database_base._pgbouncer_mode, "value", None)
    _reset_connection_state()
    yield
    _reset_connection_state()


# ---------------------------------------------------------------------------
# _build_tenant_database_url — AURORA path
# ---------------------------------------------------------------------------


def test_build_tenant_url_aurora_simple(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setenv("AURORA_PORT", "5432")

    url = _build_tenant_database_url("acme")

    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.username == "admin"
    assert parsed.password == "plain"
    assert parsed.host == "db.example.com"
    assert parsed.port == 5432
    assert parsed.database == "acme"


def test_db_pgbouncer_mode_enabled_caches_parsed_env(monkeypatch):
    monkeypatch.setattr(database_base._pgbouncer_mode, "value", None)
    monkeypatch.setenv("DB_PGBOUNCER_MODE", "true")

    assert database_base.db_pgbouncer_mode_enabled() is True

    monkeypatch.setenv("DB_PGBOUNCER_MODE", "false")
    assert database_base.db_pgbouncer_mode_enabled() is True


def test_asyncpg_pgbouncer_connect_args_preserves_public_constant_contract():
    assert database_base.ASYNCPG_PGBOUNCER_CONNECT_ARGS == {"statement_cache_size": 0}

    enabled_args = database_base.asyncpg_pgbouncer_connect_args(True)

    assert enabled_args == database_base.ASYNCPG_PGBOUNCER_CONNECT_ARGS
    assert enabled_args is not database_base.ASYNCPG_PGBOUNCER_CONNECT_ARGS
    enabled_args["statement_cache_size"] = 100
    assert database_base.ASYNCPG_PGBOUNCER_CONNECT_ARGS == {"statement_cache_size": 0}
    assert database_base.asyncpg_pgbouncer_connect_args(False) == {}


def test_build_tenant_url_aurora_password_special_chars(monkeypatch):
    """Password with @, /, :, # must be percent-encoded in the rendered URL
    but round-trip back to the raw value when re-parsed.
    """
    raw_password = "p@ss/word:#!"
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", raw_password)

    url = _build_tenant_database_url("acme")

    # The literal '@' from the password must be percent-encoded in the userinfo
    # portion (else it would corrupt the authority section).
    userinfo = url.split("://", 1)[1].rsplit("@db.example.com", 1)[0]
    assert "%40" in userinfo
    # Re-parse — SQLAlchemy decodes back to the raw password.
    parsed = make_url(url)
    assert parsed.password == raw_password


def test_build_tenant_url_aurora_default_port(monkeypatch):
    """AURORA_PORT defaults to 5432 when unset."""
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "x")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.port == 5432


def test_build_tenant_url_aurora_empty_password_allowed(monkeypatch):
    """Empty password (peer auth / IAM) is allowed; the function only rejects ``None``."""
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.username == "admin"
    assert parsed.host == "db.example.com"
    assert parsed.database == "acme"


# ---------------------------------------------------------------------------
# _build_tenant_database_url — DATABASE_URL fallback
# ---------------------------------------------------------------------------


def test_build_tenant_url_from_database_url_substitutes_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h:5432/template_db")

    url = _build_tenant_database_url("acme")

    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.username == "u"
    assert parsed.host == "h"
    assert parsed.port == 5432
    assert parsed.database == "acme"


def test_build_tenant_url_normalizes_bare_postgresql_scheme(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/template")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.database == "acme"


def test_build_tenant_url_normalizes_postgres_scheme(monkeypatch):
    """``postgres://`` (Heroku-style) must also be upgraded to asyncpg."""
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h:5432/template")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.database == "acme"


def test_build_tenant_url_keeps_existing_asyncpg(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h:5432/template")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.drivername == "postgresql+asyncpg"


def test_build_tenant_url_without_port(monkeypatch):
    """Templates that omit the port (default 5432 implied) must round-trip without injecting one."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h/template")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.port is None
    assert parsed.host == "h"
    assert parsed.database == "acme"


def test_build_tenant_url_preserves_query_string(monkeypatch):
    """A query string on the template (e.g. ``sslmode=require``) must survive the rewrite."""
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://u:p@h:5432/template?sslmode=require&application_name=foo",
    )

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.database == "acme"
    assert dict(parsed.query) == {"sslmode": "require", "application_name": "foo"}


def test_build_tenant_url_preserves_url_encoded_password(monkeypatch):
    """A password with reserved chars in the template (already percent-encoded) round-trips."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p%40word@h:5432/template")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.password == "p@word"
    assert parsed.database == "acme"


def test_build_tenant_url_aurora_takes_priority_over_database_url(monkeypatch):
    """If AURORA_* are set, DATABASE_URL is ignored — preserve documented priority."""
    monkeypatch.setenv("AURORA_ENDPOINT", "aurora-host")
    monkeypatch.setenv("AURORA_USERNAME", "aurora_user")
    monkeypatch.setenv("AURORA_PASSWORD", "aurora_pw")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://other:other@other-host/other_db")

    parsed = make_url(_build_tenant_database_url("acme"))
    assert parsed.host == "aurora-host"
    assert parsed.username == "aurora_user"


def test_build_tenant_url_no_config_raises():
    """No AURORA_* and no DATABASE_URL → loud failure (per CLAUDE.md no-silent-defaults rule)."""
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        _build_tenant_database_url("acme")


def test_build_tenant_url_invalid_tenant_name_rejected(monkeypatch):
    """Invalid tenant chars must be rejected before any URL is constructed (SQL-injection guard)."""
    monkeypatch.setenv("AURORA_ENDPOINT", "db")
    monkeypatch.setenv("AURORA_USERNAME", "u")
    monkeypatch.setenv("AURORA_PASSWORD", "p")

    with pytest.raises(ValueError, match="Invalid tenant name"):
        _build_tenant_database_url("BAD TENANT!")


def test_build_tenant_url_routing_isolates_tenants(monkeypatch):
    """Two tenants under the same Aurora config produce URLs that differ ONLY in database name."""
    monkeypatch.setenv("AURORA_ENDPOINT", "db")
    monkeypatch.setenv("AURORA_USERNAME", "u")
    monkeypatch.setenv("AURORA_PASSWORD", "p")

    url_a = make_url(_build_tenant_database_url("acme"))
    url_b = make_url(_build_tenant_database_url("globex"))

    assert url_a.database == "acme"
    assert url_b.database == "globex"
    # Everything else must match — that's the routing contract.
    assert url_a.host == url_b.host
    assert url_a.port == url_b.port
    assert url_a.username == url_b.username
    assert url_a.password == url_b.password
    assert url_a.drivername == url_b.drivername


async def test_get_database_canonicalizes_tenant_before_cache_key(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setenv("TENANT", "Acme")
    created_configs = []

    class FakeDatabase:
        engine = None
        async_session_factory = staticmethod(lambda: None)

        def install_session_factory(self, factory):
            self.async_session_factory = factory

        def __init__(self, config):
            self.config = config
            self.initialized = False

        async def initialize(self) -> None:
            self.initialized = True

    def fake_create_database_instance(config):
        created_configs.append(config)
        return FakeDatabase(config)

    monkeypatch.setattr(connection_module, "create_database_instance", fake_create_database_instance)

    first = await connection_module.get_database()
    monkeypatch.setenv("TENANT", "ACME")
    second = await connection_module.get_database()
    cache_keys = list(connection_module._tenant_database_registry.instances.keys())

    assert first is second
    assert first.initialized is True
    assert cache_keys == ["acme"]
    assert len(created_configs) == 1
    assert make_url(created_configs[0].connection_string).database == "acme"


async def test_get_database_enforces_capacity_across_concurrent_new_tenants(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setattr(connection_module._tenant_database_registry, "max_instances", 1)
    created_configs = []

    class FakeDatabase:
        engine = None
        async_session_factory = staticmethod(lambda: None)

        def install_session_factory(self, factory):
            self.async_session_factory = factory

        def __init__(self, config):
            self.config = config
            self.initialized = False

        async def initialize(self) -> None:
            await asyncio.sleep(0)
            self.initialized = True

    def fake_create_database_instance(config):
        created_configs.append(config)
        return FakeDatabase(config)

    async def load_tenant(tenant_name: str):
        async with connection_module.tenant_context(tenant_name):
            return await connection_module.get_database()

    monkeypatch.setattr(connection_module, "create_database_instance", fake_create_database_instance)

    results = await asyncio.gather(load_tenant("tenant-a"), load_tenant("tenant-b"), return_exceptions=True)

    successes = [result for result in results if not isinstance(result, BaseException)]
    failures = [result for result in results if isinstance(result, RuntimeError)]
    assert len(successes) == 1
    assert len(failures) == 1
    from framework.database.errors import DatabaseBusyError

    assert isinstance(failures[0], DatabaseBusyError)
    assert failures[0].scope == "instance"
    assert failures[0].retry_after_seconds == 1
    assert len(created_configs) == 1
    assert successes[0].initialized is True


# ---------------------------------------------------------------------------
# _build_healthcheck_database_url
# ---------------------------------------------------------------------------


def test_build_healthcheck_url_uses_database_url_when_present(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/template")

    parsed = make_url(_build_healthcheck_database_url())

    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.database == "template"


def test_build_healthcheck_url_empty_database_url_without_aurora_is_missing_config(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")

    with pytest.raises(RuntimeError, match="DATABASE_URL environment variable is required"):
        _build_healthcheck_database_url()


def test_build_healthcheck_url_uses_postgres_database_for_aurora_without_tenant(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")

    parsed = make_url(_build_healthcheck_database_url())

    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.host == "db.example.com"
    assert parsed.username == "admin"
    assert parsed.password == "plain"
    assert parsed.database == "postgres"


def test_build_healthcheck_url_allows_database_override(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setenv("DB_HEALTHCHECK_DATABASE", "contoso")

    parsed = make_url(_build_healthcheck_database_url())

    assert parsed.database == "contoso"


def test_parse_healthcheck_database_config_uses_single_connection_pool(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/template")
    monkeypatch.setenv("DB_POOL_SIZE", "20")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "20")

    cfg = connection_module._parse_healthcheck_database_config()

    assert make_url(cfg.connection_string).database == "template"
    assert cfg.pool_size == 1
    assert cfg.max_overflow == 0
    assert cfg.pool_timeout == 30


async def test_health_check_database_uses_unscoped_connection_when_no_tenant_bound(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    token = connection_module.set_current_tenant(None)
    instances = []

    class FakeDatabase:
        def __init__(self, config):
            self.config = config
            self.initialized = False
            self.health_checks = 0

        async def initialize(self) -> None:
            self.initialized = True

        async def health_check(self) -> bool:
            self.health_checks += 1
            return True

    def fake_create_database_instance(config):
        instance = FakeDatabase(config)
        instances.append(instance)
        return instance

    monkeypatch.setattr(connection_module, "create_database_instance", fake_create_database_instance)

    try:
        assert await connection_module.health_check_database() is True
    finally:
        CURRENT_TENANT.reset(token)

    assert len(instances) == 1
    assert instances[0].initialized is True
    assert instances[0].health_checks == 1
    assert make_url(instances[0].config.connection_string).database == "postgres"
    assert instances[0].config.pool_size == 1
    assert instances[0].config.max_overflow == 0


async def test_health_check_database_reports_sqlalchemy_failures_unhealthy(monkeypatch):
    async def broken_get_database():
        raise SQLAlchemyError("connection pool unavailable")

    monkeypatch.setattr(connection_module, "get_database", broken_get_database)

    assert await connection_module.health_check_database() is False


async def test_health_check_database_propagates_capacity_runtimeerror(monkeypatch):
    """A capacity fault must surface — not be masked as transient unhealthiness."""

    async def at_capacity_get_database():
        raise RuntimeError("Tenant database instance cache is at capacity")

    monkeypatch.setattr(connection_module, "get_database", at_capacity_get_database)

    with pytest.raises(RuntimeError, match="at capacity"):
        await connection_module.health_check_database()


async def test_health_check_database_propagates_misconfiguration_runtimeerror(monkeypatch):
    """A missing-DATABASE_URL misconfiguration must surface, not return False."""

    async def misconfigured_get_database():
        raise RuntimeError("DATABASE_URL environment variable is required but not set.")

    monkeypatch.setattr(connection_module, "get_database", misconfigured_get_database)

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        await connection_module.health_check_database()


async def test_check_migrations_current_propagates_misconfiguration_runtimeerror(monkeypatch):
    """Migration readiness must not report a hard config fault as merely out-of-date."""

    async def misconfigured_database():
        raise RuntimeError("DATABASE_URL environment variable is required but not set.")

    monkeypatch.setattr(connection_module, "get_database", misconfigured_database)

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        await connection_module.check_migrations_current()


# ---------------------------------------------------------------------------
# parse_database_url
# ---------------------------------------------------------------------------


def test_parse_database_url_normalizes_bare_postgresql():
    cfg = parse_database_url("postgresql://u:p@h:5432/db")
    assert cfg.connection_string.startswith("postgresql+asyncpg://")
    assert cfg.database_type == "postgresql"


def test_parse_database_url_normalizes_postgres():
    cfg = parse_database_url("postgres://u:p@h:5432/db")
    assert cfg.connection_string.startswith("postgresql+asyncpg://")


def test_parse_database_url_keeps_asyncpg():
    cfg = parse_database_url("postgresql+asyncpg://u:p@h:5432/db")
    assert cfg.connection_string.startswith("postgresql+asyncpg://")


def test_parse_database_url_rejects_unsupported_scheme():
    with pytest.raises(ValueError, match="Unsupported database scheme"):
        parse_database_url("mysql://u:p@h:3306/db")


def test_parse_database_url_preserves_query_string():
    cfg = parse_database_url("postgresql+asyncpg://u:p@h:5432/db?sslmode=require")
    parsed = make_url(cfg.connection_string)
    assert dict(parsed.query) == {"sslmode": "require"}


def test_parse_database_url_preserves_special_password():
    cfg = parse_database_url("postgresql://u:p%40w%2Frd@h:5432/db")
    parsed = make_url(cfg.connection_string)
    assert parsed.password == "p@w/rd"


def test_parse_database_url_holds_a_small_pool_floor_with_burst_overflow():
    """Base pool slots are held while idle, so the floor stays small; burst
    capacity lives in overflow, which closes on return. The admission limit
    (5) must fit inside pool + overflow — pinned in the registry tests."""
    cfg = parse_database_url("postgresql://u:p@h:5432/db")

    assert cfg.pool_size == database_base.DB_POOL_SIZE_DEFAULT
    assert cfg.max_overflow == database_base.DB_MAX_OVERFLOW_DEFAULT
    assert cfg.pool_timeout == 30
    assert cfg.pool_recycle == 3600
    assert cfg.pool_pre_ping is True
    assert cfg.pool_use_lifo is True
    assert cfg.echo is False


def test_database_config_pool_defaults_track_the_module_constants():
    """The field defaults and the constants the engine builder reads are one
    source of truth. Editing one without the other silently sizes a pool the
    admission-limit invariant was never checked against."""
    cfg = database_base.DatabaseConfig(database_type="postgresql", connection_string="postgresql://u:p@h/db")

    assert cfg.pool_size == database_base.DB_POOL_SIZE_DEFAULT
    assert cfg.max_overflow == database_base.DB_MAX_OVERFLOW_DEFAULT


def test_parse_database_url_reads_explicit_pool_config(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "2")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "7")
    monkeypatch.setenv("DB_POOL_RECYCLE", "300")
    monkeypatch.setenv("DB_POOL_PRE_PING", "false")
    monkeypatch.setenv("DB_POOL_USE_LIFO", "0")
    monkeypatch.setenv("DB_ECHO", "yes")

    cfg = parse_database_url("postgresql://u:p@h:5432/db")

    assert cfg.pool_size == 2
    assert cfg.max_overflow == 1
    assert cfg.pool_timeout == 7
    assert cfg.pool_recycle == 300
    assert cfg.pool_pre_ping is False
    assert cfg.pool_use_lifo is False
    assert cfg.echo is True


@pytest.mark.parametrize(
    ("env_name", "env_value", "expected_error"),
    [
        ("DB_POOL_SIZE", "0", "DB_POOL_SIZE must be greater than or equal to 1"),
        ("DB_MAX_OVERFLOW", "-1", "DB_MAX_OVERFLOW must be greater than or equal to 0"),
        ("DB_POOL_TIMEOUT", "0", "DB_POOL_TIMEOUT must be greater than or equal to 1"),
        ("DB_POOL_RECYCLE", "0", "DB_POOL_RECYCLE must be greater than or equal to 1"),
        ("DB_POOL_PRE_PING", "maybe", "DB_POOL_PRE_PING must be a boolean value"),
        ("DB_POOL_USE_LIFO", "maybe", "DB_POOL_USE_LIFO must be a boolean value"),
        ("DB_ECHO", "maybe", "DB_ECHO must be a boolean value"),
    ],
)
def test_parse_database_url_rejects_malformed_pool_config(monkeypatch, env_name, env_value, expected_error):
    monkeypatch.setenv(env_name, env_value)

    with pytest.raises(ValueError, match=expected_error):
        parse_database_url("postgresql://u:p@h:5432/db")


@pytest.mark.parametrize("mode", ["aurora", "url", "postgres"])
def test_runtime_migrations_and_provisioning_share_one_endpoint(monkeypatch, mode):
    from framework.database.tenant_provisioning import TenantProvisioner
    from framework.tenant_discovery import build_tenant_database_url

    for key in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    if mode == "url":
        monkeypatch.setenv("DATABASE_URL", "postgresql://user:p%2Bss%20word@db.internal:6543/template?sslmode=require")
    else:
        prefix = "AURORA" if mode == "aurora" else "POSTGRES"
        monkeypatch.setenv(prefix + ("_ENDPOINT" if mode == "aurora" else "_HOST"), "db.internal")
        monkeypatch.setenv(prefix + ("_USERNAME" if mode == "aurora" else "_USER"), "user")
        monkeypatch.setenv(prefix + "_PASSWORD", "p+ss word@:/#")
        monkeypatch.setenv(prefix + "_PORT", "6543")
    runtime = make_url(_build_tenant_database_url("customer-one"))
    migrations = make_url(build_tenant_database_url("customer-one"))
    provisioner = TenantProvisioner()
    provisioned = make_url(provisioner._get_tenant_connection_string("customer-one"))
    assert runtime == provisioned == migrations.set(drivername="postgresql+asyncpg")
    assert runtime.database == "customer-one"
    assert runtime.host == "db.internal"
    assert runtime.username == "user"
    assert runtime.port == 6543
    assert runtime.password == ("p+ss word" if mode == "url" else "p+ss word@:/#")


@pytest.mark.parametrize("builder", ["runtime", "migration", "provisioning"])
def test_conflicting_legacy_provisioning_override_fails_before_any_connection(monkeypatch, builder):
    from framework.database.tenant_provisioning import TenantProvisioner
    from framework.tenant_discovery import build_tenant_database_url

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@runtime.internal/customer")
    monkeypatch.setenv("POSTGRES_HOST", "different.internal")
    operations = {
        "runtime": lambda: _build_tenant_database_url("customer"),
        "migration": lambda: build_tenant_database_url("customer"),
        "provisioning": TenantProvisioner,
    }
    with pytest.raises(ValueError, match="POSTGRES_HOST conflicts with the runtime database endpoint"):
        operations[builder]()
