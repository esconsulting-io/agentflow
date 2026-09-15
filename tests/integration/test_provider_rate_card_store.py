"""Disposable PostgreSQL coverage for installation-scoped provider rate cards."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import time
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa
from sqlalchemy import event

from config import settings as config_settings
from framework import control_database
from framework.billing import provider_rate_cards as provider_rate_cards_module
from framework.billing.provider_rate_cards import (
    ProviderBillingScope,
    ProviderCredentialVersion,
    ProviderPricingAuthorization,
    ProviderRateCard,
    ProviderRateCardConflictError,
    ProviderRateCardStoreError,
    ProviderRateEntry,
    get_effective_rate_card,
    insert_provider_rate_card,
    invalidate_provider_rate_card_headers,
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
        assert plan.rate_card == rate_card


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
async def test_embedding_card_upgrade_preserves_historical_card_and_is_repeatable(monkeypatch):
    from framework.llm import model_catalog

    snapshot = model_catalog.CatalogSnapshot(
        snapshot_id="catalog:before-embedding-upgrade",
        fetched_at="2026-09-07T00:00:00+00:00",
        facts={},
        provenance={},
        source_versions={},
        discovered={},
        available_model_ids=frozenset({"openai/gpt-5.6-sol"}),
        warnings=(),
        rejected={},
    )
    current = next(
        card
        for card in model_catalog._provider_rate_cards_for_snapshot(snapshot, overrides={})
        if card.provider == "openai"
    )
    # The published pre-upgrade card has chat entries but no embedding entries.
    historical = replace(
        current,
        source_version="reviewed@2026-08-23-1",
        effective_from=datetime(2026, 8, 23, tzinfo=timezone.utc),
        entries=tuple(entry for entry in current.entries if entry.operation != "embedding"),
    )
    historical = replace(historical, rate_card_id=f"provider-rate-card:openai:{historical.digest[:24]}")
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        scope = _scope()
        await register_provider_billing_scope(scope)
        await insert_provider_rate_card(historical)
        await insert_provider_rate_card(current)
        await insert_provider_rate_card(current)
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=datetime(2026, 9, 7, tzinfo=timezone.utc),
            )
            == historical
        )
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=datetime(2026, 9, 8, tzinfo=timezone.utc),
            )
            == current
        )
        assert {entry.model for entry in current.entries if entry.operation == "embedding"} == {
            "openai/text-embedding-3-small",
            "openai/text-embedding-3-large",
            "openai/text-embedding-ada-002",
        }
        async with control_database.control_database_engine().connect() as connection:
            assert await connection.scalar(sa.text("SELECT COUNT(*) FROM provider_rate_cards")) == 2


@pytest.mark.asyncio
async def test_effective_lookup_prefers_exact_scope_then_provider_global_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        scope = _scope()
        await register_provider_billing_scope(scope)
        await register_provider_credential_version(
            ProviderCredentialVersion(
                credential_version_id="pcv_platform_openai_v1",
                billing_scope_id=scope.billing_scope_id,
            )
        )
        baseline = datetime(2026, 8, 1, tzinfo=timezone.utc)
        exact_start = baseline + timedelta(days=14)
        global_card = _card(
            rate_card_id="prc_openai_global_august",
            effective_from=baseline,
            billing_scope_id=None,
            price="0.000000125",
            source_version="global-2026-08",
        )
        exact_card = _card(
            rate_card_id="prc_openai_platform_august",
            effective_from=exact_start,
            billing_scope_id=scope.billing_scope_id,
            price="0.000000100000000000000000000001",
            source_version="account-2026-08-15",
        )
        await insert_provider_rate_card(global_card)
        await insert_provider_rate_card(exact_card)

        statements: list[str] = []
        engine = control_database.control_database_engine()

        def capture_statement(*args: object) -> None:
            statements.append(str(args[2]))

        event.listen(engine.sync_engine, "before_cursor_execute", capture_statement)
        try:
            before_override = await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=baseline + timedelta(days=1),
            )
            first_lookup_count = len(statements)
            statements.clear()
            after_override = await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=exact_start + timedelta(seconds=1),
            )
            second_lookup_count = len(statements)
            statements.clear()
            cached_after_override = await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=exact_start + timedelta(seconds=1),
            )
            cached_lookup_count = len(statements)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture_statement)

        assert before_override == global_card
        assert after_override == exact_card
        assert next(entry for entry in after_override.entries if entry.meter == "input_tokens").unit_price == Decimal(
            "0.000000100000000000000000000001"
        )
        assert cached_after_override is after_override
        assert first_lookup_count == 2
        assert second_lookup_count == 2
        assert cached_lookup_count == 1

        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=baseline + timedelta(days=1),
                include_standard_list_card=False,
            )
            is None
        )


@pytest.mark.asyncio
async def test_pricing_authorization_selects_global_or_scope_bound_rate_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        platform_scope = _scope(scope_id="pbs_platform_standard_openai")
        byo_scope = ProviderBillingScope(
            billing_scope_id="pbs_byo_custom_openai",
            provider="openai",
            scope_kind="byo",
            pricing_authorization="scope_bound",
        )
        byo_standard_scope = ProviderBillingScope(
            billing_scope_id="pbs_byo_standard_openai",
            provider="openai",
            scope_kind="byo",
            pricing_authorization="standard_list",
        )
        negotiated_platform_scope = _scope(
            scope_id="pbs_platform_negotiated_openai",
            pricing_authorization="scope_bound",
        )
        await register_provider_billing_scope(platform_scope)
        await register_provider_billing_scope(byo_scope)
        await register_provider_billing_scope(byo_standard_scope)
        await register_provider_billing_scope(negotiated_platform_scope)
        effective_at = datetime(2026, 8, 23, tzinfo=timezone.utc)
        global_card = _card(
            rate_card_id="prc_openai_standard_list",
            effective_from=effective_at,
            billing_scope_id=None,
            price="0.000000125",
            source_version="standard-list-2026-08-23",
        )
        byo_card = _card(
            rate_card_id="prc_openai_byo_contract",
            effective_from=effective_at,
            billing_scope_id=byo_scope.billing_scope_id,
            price="0.000000090",
            source_version="byo-contract-2026-08-23",
        )
        await insert_provider_rate_card(global_card)

        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=platform_scope.billing_scope_id,
                effective_at=effective_at,
            )
            == global_card
        )
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=byo_standard_scope.billing_scope_id,
                effective_at=effective_at,
            )
            == global_card
        )
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=byo_scope.billing_scope_id,
                effective_at=effective_at,
            )
            is None
        )
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=negotiated_platform_scope.billing_scope_id,
                effective_at=effective_at,
            )
            is None
        )

        await insert_provider_rate_card(byo_card)
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=byo_scope.billing_scope_id,
                effective_at=effective_at,
            )
            == byo_card
        )

        # An immutable standard-list card stays valid once its catalog evidence
        # ages out: rate-card validity is owned by ``effective_from``, never by
        # the freshness of the active catalog snapshot.
        aged_snapshot_id = f"catalog:test-pricing-aged-{uuid4().hex[:12]}"
        async with control_database.control_database_engine().begin() as connection:
            await connection.execute(
                sa.text(
                    "INSERT INTO model_catalog_snapshots "
                    "(snapshot_id, schema_version, fetched_at, source_versions, content_digest, payload, stored_at) "
                    "SELECT :snapshot_id, schema_version, now(), "
                    "jsonb_set(source_versions, '{openai_pricing}', '\"unavailable\"'::jsonb), "
                    ":digest, payload, now() FROM model_catalog_snapshots "
                    "WHERE snapshot_id = (SELECT snapshot_id FROM model_catalog_head WHERE singleton_id = 1)"
                ),
                {"snapshot_id": aged_snapshot_id, "digest": "1" * 64},
            )
            await connection.execute(
                sa.text(
                    "UPDATE model_catalog_head SET snapshot_id = :snapshot_id, revision = revision + 1, "
                    "updated_at = now() WHERE singleton_id = 1"
                ),
                {"snapshot_id": aged_snapshot_id},
            )

        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=platform_scope.billing_scope_id,
                effective_at=effective_at,
            )
            == global_card
        )
        assert (
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=byo_scope.billing_scope_id,
                effective_at=effective_at,
            )
            == byo_card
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

        with pytest.raises(ProviderRateCardConflictError, match="billing scope id"):
            await register_provider_billing_scope(
                ProviderBillingScope(
                    billing_scope_id=scope.billing_scope_id,
                    provider="openai",
                    scope_kind="platform",
                    pricing_authorization="scope_bound",
                )
            )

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
async def test_store_rejects_unknown_scope_provider_mismatch_and_wrong_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        scope = _scope()
        await register_provider_billing_scope(scope)

        with pytest.raises(ProviderRateCardStoreError, match="not registered"):
            await register_provider_credential_version(
                ProviderCredentialVersion(
                    credential_version_id="pcv_unknown",
                    billing_scope_id="pbs_unknown",
                )
            )
        with pytest.raises(ProviderRateCardStoreError, match="registered for provider 'openai'"):
            await get_effective_rate_card(
                provider="anthropic",
                billing_scope_id=scope.billing_scope_id,
                effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
            )

        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", str(uuid4()))
        await control_database.close_control_database()
        with pytest.raises(control_database.ControlDatabaseError, match="belongs to AgentFlow installation"):
            await get_effective_rate_card(
                provider="openai",
                billing_scope_id=scope.billing_scope_id,
                effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
            )


@pytest.mark.asyncio
async def test_concurrent_rate_card_lookups_do_not_serialize_on_the_control_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pricing lookups sit on the request path, so the pool must admit a burst.

    The control engine used to be built with a hardcoded ``pool_size=2,
    max_overflow=0``, which caps concurrent checkouts at two no matter how many
    requests are in flight: every LLM dispatch above concurrency 2 queued behind
    a pricing lookup. Each scope here is distinct, so the short-lived header
    cache cannot collapse the burst into one query.

    The assertion is on concurrent checkouts rather than wall clock. Against a
    loopback database a wall-clock comparison inverts and would pin the wrong
    thing: opening 15 local connections costs more than serializing 20
    sub-millisecond queries over 2 (measured: narrow 0.068s, wide 0.159s). What
    the narrow pool actually costs is a hard ceiling of two in-flight pricing
    lookups per replica, which only turns into latency once each lookup carries
    real network round trips. That ceiling is what this pins.
    """
    scope_count = 20
    async with _disposable_control_database() as (database_url, installation_id):
        await _configure(monkeypatch, database_url, installation_id)
        for index in range(scope_count):
            await register_provider_billing_scope(
                _scope(scope_id=f"pbs_scope_bound_openai_{index}", pricing_authorization="scope_bound")
            )
            await insert_provider_rate_card(
                _card(
                    rate_card_id=f"prc_openai_scope_{index}",
                    effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
                    billing_scope_id=f"pbs_scope_bound_openai_{index}",
                    price="0.000000125",
                    source_version=f"2026-08-22-{index}",
                )
            )

        async def _lookup(index: int) -> None:
            card = await get_effective_rate_card(
                provider="openai",
                billing_scope_id=f"pbs_scope_bound_openai_{index}",
                effective_at=datetime.now(timezone.utc),
            )
            assert card is not None and card.rate_card_id == f"prc_openai_scope_{index}"

        async def _burst(*, pool_size: int, max_overflow: int) -> tuple[float, int]:
            monkeypatch.setattr(control_database, "CONTROL_DATABASE_POOL_SIZE", pool_size)
            monkeypatch.setattr(control_database, "CONTROL_DATABASE_MAX_OVERFLOW", max_overflow)
            await control_database.close_control_database()
            provider_rate_cards_module._rate_card_cache.clear()
            invalidate_provider_rate_card_headers()
            engine = control_database.control_database_engine()
            checked_out = 0
            peak = 0

            @event.listens_for(engine.sync_engine, "checkout")
            def _on_checkout(*_: object) -> None:
                nonlocal checked_out, peak
                checked_out += 1
                peak = max(peak, checked_out)

            @event.listens_for(engine.sync_engine, "checkin")
            def _on_checkin(*_: object) -> None:
                nonlocal checked_out
                checked_out = max(checked_out - 1, 0)

            await control_database.ensure_control_database_identity()
            started = time.monotonic()
            await asyncio.gather(*(_lookup(index) for index in range(scope_count)))
            return time.monotonic() - started, peak

        narrow_seconds, narrow_peak = await _burst(pool_size=2, max_overflow=0)
        wide_seconds, wide_peak = await _burst(pool_size=5, max_overflow=10)

        assert narrow_peak == 2, f"the narrow pool should cap checkouts at 2, saw {narrow_peak}"
        assert wide_peak >= 15, (
            f"20 concurrent lookups were granted only {wide_peak} connections "
            f"(narrow {narrow_seconds:.4f}s, wide {wide_seconds:.4f}s)"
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
