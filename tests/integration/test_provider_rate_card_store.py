"""Disposable PostgreSQL coverage for installation-scoped provider rate cards."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from config import settings as config_settings
from framework import control_database
from framework.billing.provider_rate_cards import (
    ProviderBillingScope,
    ProviderCredentialVersion,
    ProviderPricingAuthorization,
    ProviderRateCard,
    ProviderRateCardConflictError,
    ProviderRateEntry,
    insert_provider_rate_card,
    register_provider_billing_scope,
    register_provider_credential_version,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services import xai_tts_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from tools.internal import podcast_episode

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.fixture(scope="module", autouse=True)
def _require_database_url() -> None:
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Provider rate-card integration tests require DATABASE_URL")


def _database_url(database_name: str) -> str:
    return (
        sa.engine.make_url(os.environ["DATABASE_URL"])
        .set(drivername="postgresql+psycopg", database=database_name)
        .render_as_string(hide_password=False)
    )


@asynccontextmanager
async def _disposable_control_database() -> AsyncIterator[tuple[str, str]]:
    database_name = f"provider-rate-card-test-{uuid4().hex[:10]}"
    installation_id = str(uuid4())
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(database_name):
        raise RuntimeError(f"Disposable control database already exists: {database_name}")
    try:
        database_url = _database_url(database_name)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                actual = connection.scalar(sa.text("SELECT current_database()"))
        finally:
            engine.dispose()
        if actual != database_name:
            raise RuntimeError(f"Refusing test write: expected {database_name!r}, connected to {actual!r}")
        _run_control_migrations(database_url)
        yield database_url, installation_id
    finally:
        await control_database.close_control_database()
        result = await provisioner.deprovision_tenant(
            database_name,
            force=True,
            deprovision_s3_bucket=False,
        )
        if not result.database_dropped:
            raise RuntimeError(f"Disposable control database was not dropped: {database_name}")


def _run_control_migrations(database_url: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[2] / "catalog_migrations"))
    config.attributes["database_url"] = database_url
    command.upgrade(config, "head")


def _downgrade_control_migrations(database_url: str, target: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[2] / "catalog_migrations"))
    config.attributes["database_url"] = database_url
    command.downgrade(config, target)


def _scope(
    *,
    scope_id: str = "pbs_platform_openai",
    provider: str = "openai",
    pricing_authorization: ProviderPricingAuthorization = "standard_list",
) -> ProviderBillingScope:
    return ProviderBillingScope(
        billing_scope_id=scope_id,
        provider=provider,
        scope_kind="platform",
        pricing_authorization=pricing_authorization,
    )


@pytest.mark.asyncio
async def test_catalog_downgrade_refuses_to_delete_provider_billing_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        await register_provider_billing_scope(_scope())
        await control_database.close_control_database()

        with pytest.raises(RuntimeError, match="Cannot downgrade catalog_0004_provider_rate_cards"):
            await asyncio.to_thread(
                _downgrade_control_migrations,
                database_url,
                "catalog_0003_installation",
            )

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT COUNT(*) FROM provider_billing_scopes")) == 1
                assert (
                    connection.scalar(sa.text("SELECT version_num FROM model_catalog_alembic_version"))
                    == "catalog_0004_provider_rate_cards"
                )
        finally:
            engine.dispose()


@pytest.mark.asyncio
async def test_catalog_accepts_standard_list_pricing_for_byo_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)

        scope = ProviderBillingScope(
            billing_scope_id="pbs_byo_openai",
            provider="openai",
            scope_kind="byo",
            pricing_authorization="standard_list",
        )
        await register_provider_billing_scope(scope)

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                row = connection.execute(
                    sa.text(
                        "SELECT scope_kind, pricing_authorization "
                        "FROM provider_billing_scopes WHERE billing_scope_id = :scope_id"
                    ),
                    {"scope_id": scope.billing_scope_id},
                ).one()
            assert row == ("byo", "standard_list")
        finally:
            engine.dispose()


@pytest.mark.asyncio
async def test_xai_tts_plan_resolves_catalog_rate_for_authorized_platform_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        scope = _scope(scope_id="pbs_platform_xai", provider="xai")
        await register_provider_billing_scope(scope)
        await register_provider_credential_version(
            ProviderCredentialVersion(
                credential_version_id="pcv_platform_xai_v1",
                billing_scope_id=scope.billing_scope_id,
            )
        )
        rate_card = ProviderRateCard(
            rate_card_id="prc_xai_tts_global",
            billing_scope_id=None,
            provider="xai",
            source="xai_published_pricing",
            source_version="2026-08-22",
            currency="USD",
            effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
            entries=(
                ProviderRateEntry(
                    model="xai/tts",
                    operation="tts",
                    meter="input_characters",
                    unit="character",
                    unit_size=Decimal("1000000"),
                    unit_price=Decimal("15"),
                ),
            ),
        )
        await insert_provider_rate_card(rate_card)
        monkeypatch.setattr(
            xai_tts_service,
            "resolve_tenant_litellm_credentials",
            AsyncMock(
                return_value=ResolvedLiteLLMCredentials(
                    params={"api_key": "xai-key"},
                    billing_scope_id=scope.billing_scope_id,
                    credential_version_id="pcv_platform_xai_v1",
                    billing_scope_kind="platform",
                    pricing_authorization="standard_list",
                )
            ),
        )

        plan = await podcast_episode._resolve_xai_tts_execution_plan("tenant-a")

        assert plan.installation_id == installation_id
        assert plan.billing_scope_id == scope.billing_scope_id
        assert plan.rate_card.source == "code_model_catalog"
        assert plan.rate_card != rate_card
        assert plan.price_character_count(1000000).total_cost_usd == Decimal("15")


def _entry(
    *,
    model: str = "openai/gpt-5.4-mini",
    meter: str = "input_tokens",
    price: str = "0.000000125",
) -> ProviderRateEntry:
    return ProviderRateEntry(
        model=model,
        operation="chat_completion",
        meter=meter,
        unit="token",
        unit_size=Decimal("1"),
        unit_price=Decimal(price),
        dimensions={"service_tier": "standard"},
    )


def _card(
    *,
    rate_card_id: str,
    effective_from: datetime,
    billing_scope_id: str | None,
    price: str,
    source_version: str,
) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id=rate_card_id,
        billing_scope_id=billing_scope_id,
        provider="openai",
        source="openai_pricing",
        source_version=source_version,
        currency="USD",
        effective_from=effective_from,
        entries=(
            _entry(price=price),
            _entry(meter="output_tokens", price=str(Decimal(price) * 4)),
        ),
    )


async def _configure(monkeypatch: pytest.MonkeyPatch, database_url: str, installation_id: str) -> None:
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
    monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", installation_id)
    await control_database.close_control_database()
    snapshot_id = f"catalog:test-pricing-{uuid4().hex[:12]}"
    source_versions = {
        "openai_pricing": "sha256:test-openai",
        "anthropic_pricing": "sha256:test-anthropic",
        "google_pricing": "sha256:test-google",
        "xai": "test-xai-models",
        "xai_tts_pricing": "sha256:test-xai-tts",
        "aws_bedrock_price_list": (
            "AmazonBedrockFoundationModels@2026-08-22T00:00:00Z;"
            "pricing-page-extended-access@2025-12-01;sha256:0123456789abcdef01234567"
        ),
    }
    async with control_database.control_database_engine().begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO model_catalog_snapshots "
                "(snapshot_id, schema_version, fetched_at, source_versions, content_digest, payload, stored_at) "
                "VALUES (:snapshot_id, 6, now(), CAST(:source_versions AS jsonb), :digest, '{}'::jsonb, now())"
            ),
            {
                "snapshot_id": snapshot_id,
                "source_versions": json.dumps(source_versions),
                "digest": "0" * 64,
            },
        )
        await connection.execute(
            sa.text(
                "INSERT INTO model_catalog_head (singleton_id, snapshot_id, revision, updated_at) "
                "VALUES (1, :snapshot_id, 1, now()) "
                "ON CONFLICT (singleton_id) DO UPDATE SET snapshot_id = EXCLUDED.snapshot_id, "
                "revision = model_catalog_head.revision + 1, updated_at = now()"
            ),
            {"snapshot_id": snapshot_id},
        )


@pytest.mark.asyncio
async def test_identity_and_immutable_insert_contracts_are_idempotent_and_conflicts_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        scope = _scope()
        version = ProviderCredentialVersion(
            credential_version_id="pcv_platform_openai_v1",
            billing_scope_id=scope.billing_scope_id,
        )
        card = _card(
            rate_card_id="prc_openai_platform_v1",
            effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
            billing_scope_id=scope.billing_scope_id,
            price="0.000000125",
            source_version="2026-08-22",
        )

        await register_provider_billing_scope(scope)
        await register_provider_billing_scope(scope)
        await register_provider_credential_version(version)
        await register_provider_credential_version(version)
        await insert_provider_rate_card(card)
        await insert_provider_rate_card(card)

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT sealed FROM provider_rate_cards WHERE rate_card_id = :rate_card_id"),
                        {"rate_card_id": card.rate_card_id},
                    )
                    is True
                )
            mutations = (
                (
                    """
                    INSERT INTO provider_rate_entries
                        (rate_card_id, entry_digest, model, operation, meter, unit, unit_size, unit_price, dimensions)
                    VALUES
                        (:rate_card_id, :entry_digest, 'openai/gpt-5.4-mini', 'chat_completion',
                         'output_tokens', 'token', 1, 0.000001, '{}'::jsonb)
                    """,
                    {"rate_card_id": card.rate_card_id, "entry_digest": "a" * 64},
                ),
                (
                    "UPDATE provider_rate_cards SET sealed = false WHERE rate_card_id = :rate_card_id",
                    {"rate_card_id": card.rate_card_id},
                ),
                (
                    "DELETE FROM provider_rate_cards WHERE rate_card_id = :rate_card_id",
                    {"rate_card_id": card.rate_card_id},
                ),
            )
            for statement, parameters in mutations:
                with (
                    pytest.raises(sa.exc.DBAPIError, match="provider rate cards and entries are immutable"),
                    engine.begin() as connection,
                ):
                    connection.execute(sa.text(statement), parameters)
        finally:
            engine.dispose()

        conflicting_scope = ProviderBillingScope(
            billing_scope_id=scope.billing_scope_id,
            provider="anthropic",
            scope_kind="platform",
            pricing_authorization="standard_list",
        )
        with pytest.raises(ProviderRateCardConflictError, match="billing scope id"):
            await register_provider_billing_scope(conflicting_scope)

        await register_provider_billing_scope(
            ProviderBillingScope(
                billing_scope_id=scope.billing_scope_id,
                provider="openai",
                scope_kind="platform",
                pricing_authorization="scope_bound",
            )
        )
        async with control_database.control_database_engine().connect() as connection:
            retained_authorization = await connection.scalar(
                sa.text("SELECT pricing_authorization FROM provider_billing_scopes WHERE billing_scope_id = :scope"),
                {"scope": scope.billing_scope_id},
            )
        assert retained_authorization == scope.pricing_authorization

        byo_scope = ProviderBillingScope(
            billing_scope_id="pbs_byo_openai",
            provider="openai",
            scope_kind="byo",
            pricing_authorization="scope_bound",
        )
        await register_provider_billing_scope(byo_scope)
        with pytest.raises(ProviderRateCardConflictError, match="credential version id"):
            await register_provider_credential_version(
                ProviderCredentialVersion(
                    credential_version_id=version.credential_version_id,
                    billing_scope_id=byo_scope.billing_scope_id,
                )
            )

        with pytest.raises(ProviderRateCardConflictError, match="rate card id"):
            await insert_provider_rate_card(
                _card(
                    rate_card_id=card.rate_card_id,
                    effective_from=card.effective_from,
                    billing_scope_id=card.billing_scope_id,
                    price="0.000000126",
                    source_version=card.source_version,
                )
            )


@pytest.mark.asyncio
async def test_control_engine_trades_pre_ping_for_recycling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-ping bought staleness safety with a round trip on every checkout.

    Recycling below any sane server-side idle timeout retires stale connections
    without paying that round trip on a request-path checkout, and a pool
    timeout turns exhaustion into a fast failure instead of an unbounded queue.
    """
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        pool = control_database.control_database_engine().pool

        assert pool.size() == 5
        assert pool._max_overflow == 10
        assert pool._pre_ping is False
        assert pool._recycle == 3600
        assert pool._timeout == 30
