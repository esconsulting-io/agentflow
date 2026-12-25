"""Revision 0395 moves a populated tenant's integration credentials into workspace connections the runtime reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib
import json
from typing import Any
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.connections.workspace_keys import (
    WorkspaceApiKeyUnavailable,
    list_integration_statuses,
    resolve_tenant_workspace_api_key,
)
from agentflow_core.slack.app_provisioning import SlackAppProvisioningService
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
]

_ENCRYPTION_KEY = "5" * 64
# The head revision that drops ``tenant_integrations``; its downgrade restores the empty table 0434 reads.
_DROP_REVISION = "0437_drop_tenant_integrations"
_ADMIN = canonical_test_user_id("workspace-key-migration-admin")
_PLATFORM_ENV_VARS = (
    "ALPACA_API_KEY_ID",
    "ALPACA_SECRET_KEY",
    "EXA_API_KEY",
    "NEWSAPI_API_KEY",
    "OPENCORPORATES_API_KEY",
    "PARALLEL_API_KEY",
    "PERPLEXITY_API_KEY",
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_USER_AGENT",
    "TECHNOLOGYCHECKER_API_KEY",
    "THEIRSTACK_API_KEY",
    "X_BEARER_TOKEN",
    "TWITTER_BEARER_TOKEN",
    "GOOGLE_API_KEY",
)
_CUSTOM_API_ID = str(uuid.uuid4())
_DELETED_CUSTOM_API_ID = str(uuid.uuid4())
_SLACK_STATE = {
    "access_token": "legacy-access-token-cess",
    "refresh_token": "legacy-refresh-token",
    "slack_team_id": "T0LEGACY",
    "slack_user_id": "U0LEGACY",
    "expires_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
}


def _sealed(fields: dict[str, str]) -> str:
    encryption = get_encryption_service()
    return json.dumps({field_id: encryption.encrypt(value) for field_id, value in fields.items()})


async def _seed_previous_release_rows(session: Any) -> None:
    """Rows exactly as the previous release wrote them: per-field legacy ciphertext and probe state."""
    tested_at = datetime(2026, 11, 20, 9, 30, tzinfo=UTC)
    rows = [
        ("youtube", {"api_key": "yt-tenant-key-1234"}, "connected", tested_at, None, None),
        ("exa", {"api_key": "exa-tenant-key-9876"}, "error", tested_at, "Authentication failed", None),
        ("reddit", {"client_id": "reddit-client-only"}, "configured", None, None, None),
        ("newsapi", {"api_key": "deleted-newsapi-key"}, "configured", None, None, tested_at),
        (f"custom_api:{_CUSTOM_API_ID}", {"api_key": "custom-key-5555"}, "configured", None, None, None),
        (f"custom_api:{_DELETED_CUSTOM_API_ID}", {"api_key": "orphan-key"}, "configured", None, None, None),
        ("slack_app_provisioner", {"authorization": json.dumps(_SLACK_STATE)}, "configured", None, None, None),
        ("slack_agent", {"bot_token": "legacy-unknown"}, "configured", None, None, None),
    ]
    for integration_id, fields, status, last_tested_at, last_test_error, deleted_at in rows:
        await session.execute(
            sa.text(
                """
                INSERT INTO tenant_integrations (
                    integration_id, encrypted_credentials, credentials_metadata, status, last_tested_at,
                    last_test_error, is_active, created_by_user_id, updated_by_user_id, deleted_at
                ) VALUES (
                    :integration_id, CAST(:encrypted AS jsonb), '{}'::jsonb, :status, :last_tested_at,
                    :last_test_error, :is_active, :owner, :owner, :deleted_at
                )
                """
            ),
            {
                "integration_id": integration_id,
                "encrypted": _sealed(fields),
                "status": status,
                "last_tested_at": last_tested_at,
                "last_test_error": last_test_error,
                "is_active": deleted_at is None,
                "owner": _ADMIN,
                "deleted_at": deleted_at,
            },
        )
    # 0434 read custom API liveness from ``deleted_at``, which 0480 replaced with ``archived_at``; restore the column
    # 0434 reads (the hash-locked revision cannot change) and record each row's lifecycle in both.
    await session.execute(
        sa.text("ALTER TABLE custom_api_integrations ADD COLUMN IF NOT EXISTS deleted_at timestamptz")
    )
    for custom_id, deleted in ((_CUSTOM_API_ID, False), (_DELETED_CUSTOM_API_ID, True)):
        await session.execute(
            sa.text(
                """
                INSERT INTO custom_api_integrations (
                    id, slug, display_name, description, base_url, auth_type, auth_header_name,
                    created_by_user_id, updated_by_user_id, archived_at, deleted_at
                ) VALUES (
                    CAST(:id AS uuid), :slug, 'Orders API', 'Tenant orders', 'https://api.example.com', 'api_key',
                    'X-Api-Key', :owner, :owner, CASE WHEN CAST(:deleted AS boolean) THEN now() END,
                    CASE WHEN CAST(:deleted AS boolean) THEN now() END
                )
                """
            ),
            {"id": custom_id, "slug": f"orders_{custom_id[:8]}", "owner": _ADMIN, "deleted": deleted},
        )
    await session.commit()


async def _connections(session: Any) -> list[dict[str, Any]]:
    rows = await session.execute(
        sa.text(
            """
            SELECT id, provider_id, auth_method, external_account_id, credential_source, is_default, status,
                   last_error_code, last_error_message, secret_hints, secret_ciphertext, shared_with,
                   last_checked_at IS NOT NULL AS checked
            FROM connections WHERE owner_kind = 'workspace' ORDER BY provider_id, external_account_id
            """
        )
    )
    return [dict(row._mapping) for row in rows]


def _run(
    connection_string: str,
    monkeypatch: pytest.MonkeyPatch,
    *operations: str,
    revision: str = "0434_workspace_key_connections",
) -> None:
    migration = importlib.import_module(f"agentflow_core.migrations.versions.{revision}")
    engine = sa.create_engine(connection_string.replace("+asyncpg", "+psycopg"))
    try:
        for operation in operations:
            with engine.begin() as connection:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                getattr(migration, operation)()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_upgrade_moves_every_live_credential_into_a_readable_workspace_connection_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a live first-party, custom API or Slack app credential is not moved, when a deleted one is, when a
    moved key does not open for the runtime (wrong binding or tenant), when an incomplete key becomes the default,
    when a probe result is lost, when no platform-key reference is created for a configured platform key, when
    re-running the upgrade changes anything, or when dropping the populated legacy table (twice) changes a moved
    connection or stops it opening for the runtime."""
    for env_var in _PLATFORM_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("ENCRYPTION_KEY", _ENCRYPTION_KEY)
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-perplexity-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "platform-google-key")
    get_encryption_service.cache_clear()
    get_key_provider.cache_clear()
    try:
        async with disposable_guardrail_tenant("workspace-keys") as (tenant, db):
            monkeypatch.setenv("TENANT", tenant)
            connection_string = db.config.connection_string
            _run(connection_string, monkeypatch, "downgrade", revision=_DROP_REVISION)
            _run(connection_string, monkeypatch, "downgrade")
            async with db.async_session_factory() as session:
                await _seed_previous_release_rows(session)
                legacy_rows = (await session.execute(sa.text("SELECT count(*) FROM tenant_integrations"))).scalar()

            _run(connection_string, monkeypatch, "upgrade")
            async with db.async_session_factory() as session:
                first = await _connections(session)
            _run(connection_string, monkeypatch, "upgrade")
            async with db.async_session_factory() as session:
                second = await _connections(session)
                remaining_legacy = (await session.execute(sa.text("SELECT count(*) FROM tenant_integrations"))).scalar()

            assert second == first
            assert remaining_legacy == legacy_rows
            summary = [
                (
                    row["provider_id"],
                    row["auth_method"],
                    row["external_account_id"],
                    row["credential_source"],
                    row["is_default"],
                    row["status"],
                    row["last_error_code"],
                    row["last_error_message"],
                    row["secret_hints"],
                    row["checked"],
                    row["shared_with"],
                    row["secret_ciphertext"] is None,
                )
                for row in first
            ]
            assert summary == [
                (
                    f"custom_api:{_CUSTOM_API_ID}",
                    "api_key",
                    "workspace",
                    "stored",
                    True,
                    "active",
                    None,
                    None,
                    {"api_key": "5555"},
                    False,
                    None,
                    False,
                ),
                (
                    "exa",
                    "api_key",
                    "workspace",
                    "stored",
                    True,
                    "active",
                    "probe_failed",
                    "Authentication failed",
                    {"api_key": "9876"},
                    True,
                    None,
                    False,
                ),
                ("perplexity", "api_key", "platform", "platform", True, "active", None, None, None, False, None, True),
                (
                    "reddit",
                    "api_key",
                    "workspace",
                    "stored",
                    False,
                    "needs_reauth",
                    "incomplete_credentials",
                    None,
                    {"client_id": "only"},
                    False,
                    None,
                    False,
                ),
                (
                    "slack_app_provisioner",
                    "personal_access_token",
                    "workspace",
                    "stored",
                    True,
                    "active",
                    None,
                    None,
                    None,
                    False,
                    None,
                    False,
                ),
                ("youtube", "api_key", "platform", "platform", False, "active", None, None, None, False, None, True),
                (
                    "youtube",
                    "api_key",
                    "workspace",
                    "stored",
                    True,
                    "active",
                    None,
                    None,
                    {"api_key": "1234"},
                    True,
                    None,
                    False,
                ),
            ]

            youtube = await resolve_tenant_workspace_api_key(tenant, provider_id="youtube")
            assert (youtube.source, dict(youtube.fields)) == ("tenant", {"api_key": "yt-tenant-key-1234"})
            perplexity = await resolve_tenant_workspace_api_key(tenant, provider_id="perplexity")
            assert (perplexity.source, dict(perplexity.fields)) == ("platform", {"api_key": "platform-perplexity-key"})
            custom = await resolve_tenant_workspace_api_key(tenant, provider_id=f"custom_api:{_CUSTOM_API_ID}")
            assert dict(custom.fields) == {"api_key": "custom-key-5555"}
            with pytest.raises(WorkspaceApiKeyUnavailable) as unavailable:
                await resolve_tenant_workspace_api_key(tenant, provider_id="reddit")
            assert unavailable.value.reason == "not_configured"
            slack = await SlackAppProvisioningService().get_authorization_status(tenant_id=tenant)
            assert (slack.configured, slack.slack_team_id, slack.access_token_last_four) == (True, "T0LEGACY", "cess")

            async with db.async_session_factory() as session:
                statuses = {status.integration_id: status for status in await list_integration_statuses(session)}
            assert (statuses["youtube"].source, statuses["youtube"].status) == ("tenant", "connected")
            assert (statuses["exa"].status, statuses["exa"].last_test_error) == ("error", "Authentication failed")
            assert (statuses["reddit"].configured, statuses["reddit"].status) == (False, "error")
            assert (statuses["newsapi"].configured, statuses["newsapi"].source) == (False, "none")

            _run(connection_string, monkeypatch, "upgrade", "upgrade", revision=_DROP_REVISION)
            async with db.async_session_factory() as session:
                assert await _connections(session) == second
                assert (await session.execute(sa.text("SELECT to_regclass('tenant_integrations')"))).scalar() is None
            youtube_after_drop = await resolve_tenant_workspace_api_key(tenant, provider_id="youtube")
            assert (youtube_after_drop.source, dict(youtube_after_drop.fields)) == (
                "tenant",
                {"api_key": "yt-tenant-key-1234"},
            )

            _run(connection_string, monkeypatch, "downgrade", revision=_DROP_REVISION)
            _run(connection_string, monkeypatch, "downgrade")
            async with db.async_session_factory() as session:
                assert await _connections_after_downgrade(session) == 0
    finally:
        get_encryption_service.cache_clear()
        get_key_provider.cache_clear()


async def _connections_after_downgrade(session: Any) -> int:
    return (await session.execute(sa.text("SELECT count(*) FROM connections WHERE owner_kind = 'workspace'"))).scalar()


@pytest.mark.asyncio
async def test_upgrade_without_an_encryption_key_stops_before_copying_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the upgrade silently skips stored credentials it cannot re-encrypt."""
    monkeypatch.setenv("ENCRYPTION_KEY", _ENCRYPTION_KEY)
    get_encryption_service.cache_clear()
    try:
        async with disposable_guardrail_tenant("workspace-keys-nokey") as (tenant, db):
            monkeypatch.setenv("TENANT", tenant)
            _run(db.config.connection_string, monkeypatch, "downgrade", revision=_DROP_REVISION)
            _run(db.config.connection_string, monkeypatch, "downgrade")
            async with db.async_session_factory() as session:
                await _seed_previous_release_rows(session)
            monkeypatch.delenv("ENCRYPTION_KEY")
            with pytest.raises(RuntimeError, match="ENCRYPTION_KEY is required"):
                _run(db.config.connection_string, monkeypatch, "upgrade")
    finally:
        get_encryption_service.cache_clear()
