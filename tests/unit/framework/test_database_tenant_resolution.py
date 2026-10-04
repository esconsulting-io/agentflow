"""Tenant routing precedence and deployment-independent URL fallback."""

import pytest

from config.settings import settings
from framework.database import connection


@pytest.fixture(autouse=True)
def isolated_tenant(monkeypatch):
    previous = connection.get_current_tenant()
    connection.set_current_tenant(None)
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(settings, "LOCAL_DEVELOPMENT", False)
    yield
    connection.set_current_tenant(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["dev", "prod"])
@pytest.mark.parametrize(
    ("context", "explicit", "expected"),
    [
        (None, None, "agentflow"),
        (None, "explicit_tenant", "explicit_tenant"),
        ("request_tenant", "explicit_tenant", "request_tenant"),
    ],
)
async def test_database_routing_precedence(monkeypatch, environment, context, explicit, expected):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@localhost/agentflow")
    if explicit is not None:
        monkeypatch.setenv("TENANT", explicit)
    connection.set_current_tenant(context)
    selected = []
    database = object()

    async def open_database(tenant):
        selected.append(tenant)
        return database

    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", open_database)
    assert await connection.get_database() is database
    assert selected == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("database_url", [None, "not-a-url", "postgresql://localhost"])
async def test_missing_database_name_still_rejects_unscoped_access(monkeypatch, database_url):
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    if database_url is not None:
        monkeypatch.setenv("DATABASE_URL", database_url)
    with pytest.raises(RuntimeError, match="^Tenant is required"):
        await connection.get_database()


@pytest.mark.asyncio
async def test_url_fallback_still_validates_tenant_name(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/invalid.tenant")
    with pytest.raises(ValueError, match="Invalid tenant"):
        await connection.get_database()
