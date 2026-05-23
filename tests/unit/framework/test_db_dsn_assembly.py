"""Regression tests for database DSN assembly.

These pin the URL-construction contracts in ``framework.database.connection``
and ``framework.database.tenant_database``. The two modules must:
- URL-encode passwords with special characters (so an asyncpg connect doesn't
  receive a malformed authority section).
- Substitute the tenant name into the database path without touching the rest
  of the URL (host, port, query string).
- Normalize bare ``postgresql://`` / ``postgres://`` schemes to
  ``postgresql+asyncpg://`` so the SQLAlchemy async dialect resolves.
- Cope with templates that omit the port, include a query string, or use an
  IPv6 host.

The tests poke directly at the private builders. The public callers
(``get_database``, ``set_current_tenant``, ``TenantDatabase.session``) layer
on top of these — pinning the builders pins the routing contract.
"""

from __future__ import annotations

import pytest
from sqlalchemy.engine.url import make_url

from framework.database import connection as connection_module
from framework.database.connection import (
    _build_healthcheck_database_url,
    _build_tenant_database_url,
    parse_database_url,
)
from framework.database.tenant_database import TenantDatabase


@pytest.fixture(autouse=True)
def _clear_aurora_env(monkeypatch):
    """Strip Aurora and DATABASE_URL env vars so each test sets exactly what it needs."""
    for var in (
        "AURORA_ENDPOINT",
        "AURORA_USERNAME",
        "AURORA_PASSWORD",
        "AURORA_PORT",
        "DATABASE_URL",
        "DB_HEALTHCHECK_DATABASE",
        "TENANT",
    ):
        monkeypatch.delenv(var, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_tenant_database_caches():
    """``TenantDatabase`` caches engines on the class — clear before/after each test
    so a leftover engine from one test doesn't make the next test's
    ``_ensure_engine_exists`` short-circuit.
    """
    TenantDatabase._engine_cache.clear()
    TenantDatabase._session_factories.clear()
    TenantDatabase._initialized_tenants.clear()
    yield
    TenantDatabase._engine_cache.clear()
    TenantDatabase._session_factories.clear()
    TenantDatabase._initialized_tenants.clear()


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


@pytest.mark.asyncio
async def test_get_database_canonicalizes_tenant_before_cache_key(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setenv("TENANT", "Acme")
    connection_module._tenant_database_instances.clear()
    created_configs = []

    class FakeDatabase:
        def __init__(self, config):
            self.config = config
            self.initialized = False

        async def initialize(self) -> None:
            self.initialized = True

    def fake_create_database_instance(config):
        created_configs.append(config)
        return FakeDatabase(config)

    monkeypatch.setattr(connection_module, "create_database_instance", fake_create_database_instance)

    try:
        first = await connection_module.get_database()
        monkeypatch.setenv("TENANT", "ACME")
        second = await connection_module.get_database()
        cache_keys = list(connection_module._tenant_database_instances.keys())
    finally:
        connection_module._tenant_database_instances.clear()

    assert first is second
    assert first.initialized is True
    assert cache_keys == ["acme"]
    assert len(created_configs) == 1
    assert make_url(created_configs[0].connection_string).database == "acme"


# ---------------------------------------------------------------------------
# _build_healthcheck_database_url
# ---------------------------------------------------------------------------


def test_build_healthcheck_url_uses_database_url_when_present(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/template")

    parsed = make_url(_build_healthcheck_database_url())

    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.database == "template"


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
    monkeypatch.setenv("DB_HEALTHCHECK_DATABASE", "syncly")

    parsed = make_url(_build_healthcheck_database_url())

    assert parsed.database == "syncly"


@pytest.mark.asyncio
async def test_health_check_database_uses_unscoped_connection_when_no_tenant_bound(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "db.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "plain")
    monkeypatch.setattr(connection_module, "_healthcheck_database_instance", None)
    connection_module._tenant_database_instances.clear()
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
        connection_module._current_tenant.reset(token)
        monkeypatch.setattr(connection_module, "_healthcheck_database_instance", None)

    assert len(instances) == 1
    assert instances[0].initialized is True
    assert instances[0].health_checks == 1
    assert make_url(instances[0].config.connection_string).database == "postgres"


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


# ---------------------------------------------------------------------------
# TenantDatabase._build_connection_string
# ---------------------------------------------------------------------------


def test_tenant_database_aurora_path(monkeypatch):
    monkeypatch.setenv("AURORA_ENDPOINT", "aurora.example.com")
    monkeypatch.setenv("AURORA_USERNAME", "admin")
    monkeypatch.setenv("AURORA_PASSWORD", "secret/with:specials@#")
    monkeypatch.setenv("AURORA_PORT", "6543")

    db = TenantDatabase("acme")
    conn_str = db._build_connection_string()

    parsed = make_url(conn_str)
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.username == "admin"
    assert parsed.password == "secret/with:specials@#"  # round-trips
    assert parsed.host == "aurora.example.com"
    assert parsed.port == 6543
    assert parsed.database == "acme"


def test_tenant_database_database_url_fallback(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://falluser:fallpw@fallhost:5433/orig")

    db = TenantDatabase("globex")
    parsed = make_url(db._build_connection_string())

    assert parsed.username == "falluser"
    assert parsed.password == "fallpw"
    assert parsed.host == "fallhost"
    assert parsed.port == 5433
    assert parsed.database == "globex"  # tenant name overrides original db name


def test_tenant_database_database_url_fallback_with_special_password(monkeypatch):
    """The fallback path round-trips an encoded password from DATABASE_URL through to the
    new tenant URL.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p%40ss@h:5432/orig")

    db = TenantDatabase("globex")
    parsed = make_url(db._build_connection_string())

    assert parsed.password == "p@ss"
    assert parsed.database == "globex"


def test_tenant_database_no_config_raises(monkeypatch):
    """Missing both AURORA_* and DATABASE_URL must raise — silent defaults forbidden."""
    db = TenantDatabase.__new__(TenantDatabase)  # bypass __init__ env probe
    db.tenant = "acme"
    with pytest.raises(RuntimeError, match="Database configuration required"):
        db._build_connection_string()


def test_tenant_database_routing_isolates_tenants(monkeypatch):
    """Two TenantDatabase instances produce connection strings that differ only in database name."""
    monkeypatch.setenv("AURORA_ENDPOINT", "h")
    monkeypatch.setenv("AURORA_USERNAME", "u")
    monkeypatch.setenv("AURORA_PASSWORD", "p")

    db_a = TenantDatabase("tenant-a")
    db_b = TenantDatabase("tenant-b")

    parsed_a = make_url(db_a._build_connection_string())
    parsed_b = make_url(db_b._build_connection_string())

    assert parsed_a.database == "tenant-a"
    assert parsed_b.database == "tenant-b"
    assert parsed_a.host == parsed_b.host
    assert parsed_a.username == parsed_b.username
    assert parsed_a.password == parsed_b.password
