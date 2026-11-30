"""Disposable PostgreSQL proof for exact execution-charge invariants."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import AsyncIterator
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict, insert_llm_usage_event_in_session
from framework.billing.usage_adjustments import (
    LlmUsageAdjustment,
    LlmUsageAdjustmentConflict,
    LlmUsageAdjustmentRejected,
    insert_llm_usage_adjustment_in_session,
)
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.providers import tenant_budget_context
from framework.database.connection import parse_database_url, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services import conversation_trace_service
from tests.integration.api.canonical_usage_columns import seed_settled_reporting_attempt

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


def _sync_root_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_database() -> AsyncIterator[str]:
    database_name = f"execution-charge-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = (
        sa.engine.make_url(_sync_root_url()).set(database=database_name).render_as_string(hide_password=False)
    )
    try:
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _start_alembic(database_url: str, command: str, revision: str) -> asyncio.subprocess.Process:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PYTHON_DOTENV_DISABLED"] = "1"
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(root / "alembic.ini"),
        command,
        revision,
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _run_alembic(database_url: str, command: str, revision: str) -> tuple[int, str]:
    process = await _start_alembic(database_url, command, revision)
    stdout, stderr = await process.communicate()
    return process.returncode or 0, (stdout + stderr).decode(errors="replace")


def _insert_usage(connection: sa.Connection, *, key: str, **charge_fields: object) -> None:
    columns = {
        "usage_event_key": key,
        "tenant_name": "tenant-a",
        "principal_type": "system",
        "provider": "openrouter",
        "model_name": "openrouter/test-model",
        "pricing_version": "test-v1",
        "success": True,
        **charge_fields,
    }
    names = ", ".join(columns)
    values = ", ".join(f"CAST(:{name} AS jsonb)" if name == "billable_line_items" else f":{name}" for name in columns)
    connection.execute(sa.text(f"INSERT INTO llm_usage_events ({names}) VALUES ({values})"), columns)


def _receipt_charge_fields() -> dict[str, object]:
    return {
        "accounting_contract_version": 1,
        "usage_event_digest": "b" * 64,
        "billable_line_items": '[{"meter":"provider_request_total","amount":"0.003"}]',
        "charge_source": "provider_receipt",
        "charge_currency": "USD",
        "charge_digest": "a" * 64,
        "charge_source_reference": "receipt-1",
        "installation_id": "installation-primary",
        "billing_scope_id": "scope-openrouter-platform",
        "credential_version_id": "credential-v1",
        "rate_card_id": None,
        "input_cost_usd": Decimal("0"),
        "output_cost_usd": Decimal("0"),
        "cached_cost_usd": Decimal("0"),
        "cache_write_cost_usd": Decimal("0"),
        "total_cost_usd": Decimal("0.003"),
    }


def _usage_event() -> LlmUsageOutboxPayload:
    charge = ExecutionCharge(
        source="provider_receipt",
        lines=(
            BillableLineItem(
                meter="provider_request_total",
                quantity=Decimal("1"),
                unit="request",
                unit_size=Decimal("1"),
                unit_price=Decimal("0.003"),
                amount=Decimal("0.003"),
            ),
        ),
        total=Decimal("0.003"),
        source_reference="receipt-writer",
    )

    return LlmUsageOutboxPayload(
        usage_event_key="writer-idempotency",
        created_at=datetime.now(timezone.utc),
        tenant_name="tenant-a",
        user_id=None,
        principal_type="system",
        agent_id=None,
        agent_name=None,
        conversation_id=None,
        call_id=None,
        provider="openrouter",
        model_name="openrouter/test-model",
        input_tokens=1,
        output_tokens=1,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        input_cost_usd=Decimal("0"),
        output_cost_usd=Decimal("0"),
        cached_cost_usd=Decimal("0"),
        cache_write_cost_usd=Decimal("0"),
        total_cost_usd=Decimal("0.003"),
        pricing_version="test-v1",
        pricing_basis={},
        duration_ms=1,
        success=True,
        error_type=None,
        metadata={},
        execution_charge=charge,
        installation_id="installation-primary",
        billing_scope_id="scope-openrouter-platform",
        credential_version_id="credential-v1",
        rate_card_id=None,
    )


async def test_postgres_enforces_charge_envelope_idempotency_immutability_and_guarded_downgrade() -> None:
    async with _disposable_database() as database_url:
        returncode, output = await _run_alembic(database_url, "upgrade", "0212_execution_charges")
        assert returncode == 0, output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            invalid_rows = (
                {**_receipt_charge_fields(), "installation_id": None},
                {"installation_id": "identity-without-charge"},
                {**_receipt_charge_fields(), "rate_card_id": "not-allowed"},
                {**_receipt_charge_fields(), "charge_source_reference": None},
                {**_receipt_charge_fields(), "charge_source": None},
                {
                    **_receipt_charge_fields(),
                    "charge_source": "rate_card",
                    "charge_source_reference": "rate-card-v1",
                    "rate_card_id": "different-rate-card",
                    "input_cost_usd": Decimal("0.001"),
                    "output_cost_usd": Decimal("0.002"),
                },
                {
                    **_receipt_charge_fields(),
                    "accounting_contract_version": 0,
                },
                {
                    "accounting_contract_version": 0,
                    "usage_event_digest": "c" * 64,
                },
                {},
                {
                    "accounting_contract_version": 2,
                    "usage_event_digest": "c" * 64,
                },
                {
                    "accounting_contract_version": 1,
                    "usage_event_digest": "c" * 64,
                    "success": False,
                    "total_cost_usd": Decimal("0.001"),
                },
                {**_receipt_charge_fields(), "input_cost_usd": Decimal("0.001")},
                {
                    **_receipt_charge_fields(),
                    "charge_source": "rate_card",
                    "charge_source_reference": "rate-card-v1",
                    "rate_card_id": "rate-card-v1",
                },
                # A ceiling still cannot invent an allocation it never priced.
                {
                    **_receipt_charge_fields(),
                    "charge_source": "estimated_ceiling",
                    "input_cost_usd": Decimal("0.001"),
                },
                # A card-priced ceiling must name the card it was priced from.
                {
                    **_receipt_charge_fields(),
                    "charge_source": "estimated_ceiling",
                    "charge_source_reference": "rate-card-v1",
                    "rate_card_id": "different-rate-card",
                    "input_cost_usd": Decimal("0.003"),
                },
            )
            for index, fields in enumerate(invalid_rows):
                with pytest.raises(IntegrityError), engine.begin() as connection:
                    _insert_usage(connection, key=f"invalid-{index}", **fields)

            with engine.begin() as connection:
                _insert_usage(
                    connection,
                    key="current-failure-no-charge",
                    accounting_contract_version=1,
                    usage_event_digest="d" * 64,
                    success=False,
                )
                _insert_usage(connection, key="valid-provider-receipt", **_receipt_charge_fields())
                _insert_usage(
                    connection,
                    key="valid-failed-provider-receipt",
                    **{**_receipt_charge_fields(), "success": False},
                )
                # A stream that died mid-flight still owes the flagged ceiling
                # for the tokens the provider already produced.
                _insert_usage(
                    connection,
                    key="valid-partial-stream-ceiling",
                    **{
                        **_receipt_charge_fields(),
                        "success": False,
                        "charge_source": "estimated_ceiling",
                        "charge_source_reference": "rate-card-v1",
                        "rate_card_id": "rate-card-v1",
                        "input_cost_usd": Decimal("0.001"),
                        "output_cost_usd": Decimal("0.002"),
                    },
                )
                _insert_usage(
                    connection,
                    key="valid-request-total-ceiling",
                    **{
                        **_receipt_charge_fields(),
                        "success": False,
                        "charge_source": "estimated_ceiling",
                        "charge_source_reference": "budget_reservation:stale-attempt",
                    },
                )
                _insert_usage(
                    connection,
                    key="valid-rate-card",
                    **{
                        **_receipt_charge_fields(),
                        "charge_source": "rate_card",
                        "charge_source_reference": "rate-card-v1",
                        "rate_card_id": "rate-card-v1",
                        "input_cost_usd": Decimal("0.001"),
                        "output_cost_usd": Decimal("0.002"),
                    },
                )

            with engine.begin() as connection:
                exact_before = connection.execute(
                    sa.text(
                        """
                        SELECT usage_event_digest, charge_digest, installation_id,
                               billing_scope_id, credential_version_id, charge_source_reference,
                               total_cost_usd
                        FROM llm_usage_events
                        WHERE usage_event_key = 'valid-provider-receipt'
                        """
                    )
                ).one()

            with (
                pytest.raises(DBAPIError, match="exact execution-charge events are immutable"),
                engine.begin() as connection,
            ):
                connection.execute(
                    sa.text(
                        """
                        UPDATE llm_usage_events
                        SET credential_version_id = 'credential-v2',
                            charge_digest = :charge_digest
                        WHERE usage_event_key = 'valid-provider-receipt'
                        """
                    ),
                    {"charge_digest": "e" * 64},
                )

            with engine.begin() as connection:
                exact_after = connection.execute(
                    sa.text(
                        """
                        SELECT usage_event_digest, charge_digest, installation_id,
                               billing_scope_id, credential_version_id, charge_source_reference,
                               total_cost_usd
                        FROM llm_usage_events
                        WHERE usage_event_key = 'valid-provider-receipt'
                        """
                    )
                ).one()
                assert exact_after == exact_before

            # DELETE is deliberately unguarded (matching 0208's counter-input
            # trigger): fixtures legitimately clear the ledger. Immutability is
            # an UPDATE property -- a recorded charge can never be rewritten.
            with engine.begin() as connection:
                connection.execute(
                    sa.text("DELETE FROM llm_usage_events WHERE usage_event_key = 'valid-provider-receipt'")
                )
                remaining = connection.execute(
                    sa.text("SELECT count(*) FROM llm_usage_events WHERE usage_event_key = 'valid-provider-receipt'")
                ).scalar()
                assert remaining == 0
        finally:
            engine.dispose()

        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        usage_event = _usage_event()
        try:
            async with sessions() as session:
                assert await insert_llm_usage_event_in_session(session, usage_event) is True
                await session.commit()
            async with sessions() as session:
                assert await insert_llm_usage_event_in_session(session, usage_event) is False
            async with sessions() as session:
                with pytest.raises(LlmUsageEventConflict, match="already bound"):
                    await insert_llm_usage_event_in_session(
                        session,
                        replace(usage_event, credential_version_id="credential-v2"),
                    )
            for conflicting_event in (
                replace(usage_event, model_name="openrouter/different-model"),
                replace(usage_event, input_tokens=99),
                replace(usage_event, operation_name="responses"),
            ):
                async with sessions() as session:
                    with pytest.raises(LlmUsageEventConflict, match="already bound"):
                        await insert_llm_usage_event_in_session(session, conflicting_event)
        finally:
            await async_engine.dispose()

        returncode, output = await _run_alembic(database_url, "downgrade", "0211_exact_provider_cost_precision")
        assert returncode != 0
        assert "exact execution-charge evidence exists" in output


async def test_attempt_snapshot_and_append_only_adjustment_survive_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_database() as database_url, tenant_context("tenant-a"):
        returncode, output = await _run_alembic(database_url, "upgrade", "head")
        assert returncode == 0, output

        snapshot = AttemptPriceSnapshot(
            provider="openrouter",
            model_name="openrouter/test-model",
            operation="chat_completion",
            currency="USD",
            pricing_source="repository-catalog",
            source_reference="rate-card-test",
            source_version="before-price-change",
            source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            source_digest="a" * 64,
            request_dimensions={"service_tier": "default", "routing_mode": "router"},
            rates=(
                AttemptPriceRate(
                    meter="input_tokens",
                    unit="token",
                    unit_size=Decimal("1000000"),
                    unit_price=Decimal("1"),
                    rate_entry_id="rate-input",
                ),
            ),
            conservative=True,
            ceiling_usd=Decimal("0.01"),
        )
        event = replace(
            _usage_event(),
            usage_event_key="snapshot-adjustment-replay",
            created_at=datetime.now(timezone.utc),
            conversation_id="snapshot-adjustment-conversation",
            operation_name="responses_api",
            price_snapshot=snapshot,
        )
        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                await seed_settled_reporting_attempt(
                    session,
                    key=event.usage_event_key,
                    digest=event.usage_event_digest,
                    tenant=event.tenant_name,
                    subject=canonical_budget_subject_key(tenant_budget_context(event.tenant_name)),
                    period=datetime.now(timezone.utc).date().replace(day=1),
                    provider=event.provider,
                    model=event.model_name,
                    total=event.total_cost_usd,
                )
                assert await insert_llm_usage_event_in_session(session, event) is True
                await session.commit()
            async with sessions() as session:
                event_id = str(
                    await session.scalar(
                        sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = :key"),
                        {"key": event.usage_event_key},
                    )
                )
                adjustment = LlmUsageAdjustment(
                    adjustment_key="provider-refund:case-42",
                    usage_event_id=event_id,
                    amount_usd=Decimal("-0.001"),
                    actor_id="auth0|operator-1",
                    reason="Provider confirmed duplicate billing",
                    created_at=datetime.now(timezone.utc),
                )
                assert await insert_llm_usage_adjustment_in_session(session, adjustment) is True
                await session.commit()

            async def get_database():
                return SimpleNamespace(async_session_factory=sessions)

            monkeypatch.setattr(conversation_trace_service, "get_database", get_database)
            trace_events = await conversation_trace_service._load_usage_events(event.conversation_id)
            emitted_adjustment = trace_events[0]["adjustments"][0]
            assert LlmUsageAdjustment.from_payload(emitted_adjustment) == adjustment
            async with sessions() as session:
                assert await insert_llm_usage_adjustment_in_session(session, adjustment) is False
                with pytest.raises(LlmUsageAdjustmentConflict):
                    await insert_llm_usage_adjustment_in_session(
                        session,
                        replace(adjustment, amount_usd=Decimal("-0.002")),
                    )
            engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
            try:
                with engine.begin() as connection:
                    persisted = connection.execute(
                        sa.text(
                            "SELECT operation_name, price_snapshot, price_snapshot_digest FROM llm_usage_events "
                            "WHERE usage_event_key = :key"
                        ),
                        {"key": event.usage_event_key},
                    ).one()
                    assert persisted.operation_name == "responses_api"
                    assert persisted.price_snapshot["operation"] == "chat_completion"
                    assert persisted.price_snapshot["source_version"] == "before-price-change"
                    assert persisted.price_snapshot_digest == snapshot.digest
                    spend = connection.execute(
                        sa.text(
                            "SELECT total_cost_usd FROM tenant_month_spend "
                            "WHERE tenant_name = 'tenant-a' AND user_id = '' AND principal_type = 'system'"
                        )
                    ).scalar_one()
                    assert spend == Decimal("0.002")
                with pytest.raises(DBAPIError, match="append-only"), engine.begin() as connection:
                    connection.execute(
                        sa.text("UPDATE llm_usage_adjustments SET reason = 'rewritten' WHERE adjustment_key = :key"),
                        {"key": adjustment.adjustment_key},
                    )
                with pytest.raises(DBAPIError, match="append-only"), engine.begin() as connection:
                    connection.execute(
                        sa.text("DELETE FROM llm_usage_adjustments WHERE adjustment_key = :key"),
                        {"key": adjustment.adjustment_key},
                    )
            finally:
                engine.dispose()
        finally:
            await async_engine.dispose()


async def test_historical_adjustment_commits_without_materializing_missing_counter() -> None:
    async with _disposable_database() as database_url:
        returncode, output = await _run_alembic(database_url, "upgrade", "0213_byo_pricing_authorization")
        assert returncode == 0, output

        historical_at = datetime(2025, 1, 15, tzinfo=timezone.utc)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                _insert_usage(
                    connection,
                    key="historical-adjustment",
                    created_at=historical_at,
                    **_receipt_charge_fields(),
                )
                connection.execute(
                    sa.text(
                        "DELETE FROM tenant_month_spend WHERE tenant_name = 'tenant-a' AND month = DATE '2025-01-01'"
                    )
                )
        finally:
            engine.dispose()

        returncode, output = await _run_alembic(database_url, "upgrade", "head")
        assert returncode == 0, output

        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                event_id = str(
                    await session.scalar(
                        sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = 'historical-adjustment'")
                    )
                )
                await insert_llm_usage_adjustment_in_session(
                    session,
                    LlmUsageAdjustment(
                        adjustment_key="historical-credit",
                        usage_event_id=event_id,
                        amount_usd=Decimal("-0.001"),
                        actor_id="auth0|operator-1",
                        reason="Historical provider refund",
                        created_at=datetime.now(timezone.utc),
                    ),
                )
                await session.commit()
            async with sessions() as session:
                spend = await session.scalar(
                    sa.text(
                        "SELECT total_cost_usd FROM tenant_month_spend "
                        "WHERE tenant_name = 'tenant-a' AND month = DATE '2025-01-01' "
                        "AND user_id = '' AND principal_type = 'system'"
                    )
                )
                adjustment_count = await session.scalar(
                    sa.text("SELECT count(*) FROM llm_usage_adjustments WHERE adjustment_key = 'historical-credit'")
                )
            assert spend is None
            assert adjustment_count == 1
        finally:
            await async_engine.dispose()


async def test_adjustment_rejects_legacy_usage_event() -> None:
    async with _disposable_database() as database_url:
        returncode, output = await _run_alembic(database_url, "upgrade", "0211_exact_provider_cost_precision")
        assert returncode == 0, output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                _insert_usage(connection, key="legacy-adjustment-target")
        finally:
            engine.dispose()

        returncode, output = await _run_alembic(database_url, "upgrade", "head")
        assert returncode == 0, output

        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                event_id = str(
                    await session.scalar(
                        sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = 'legacy-adjustment-target'")
                    )
                )
                with pytest.raises(
                    LlmUsageAdjustmentRejected,
                    match="llm_usage_adjustments_current_contract_check",
                ):
                    await insert_llm_usage_adjustment_in_session(
                        session,
                        LlmUsageAdjustment(
                            adjustment_key="legacy-credit",
                            usage_event_id=event_id,
                            amount_usd=Decimal("-0.001"),
                            actor_id="auth0|operator-1",
                            reason="Attempted legacy correction",
                            created_at=datetime.now(timezone.utc),
                        ),
                    )
                await session.rollback()

            async with sessions() as session:
                adjustment_count = await session.scalar(
                    sa.text("SELECT count(*) FROM llm_usage_adjustments WHERE adjustment_key = 'legacy-credit'")
                )
            assert adjustment_count == 0
        finally:
            await async_engine.dispose()


async def test_historical_adjustment_rejects_negative_effective_cost_without_counter() -> None:
    async with _disposable_database() as database_url:
        returncode, output = await _run_alembic(database_url, "upgrade", "0213_byo_pricing_authorization")
        assert returncode == 0, output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                _insert_usage(
                    connection,
                    key="historical-excessive-credit",
                    created_at=datetime(2025, 1, 15, tzinfo=timezone.utc),
                    **_receipt_charge_fields(),
                )
                connection.execute(
                    sa.text(
                        "DELETE FROM tenant_month_spend WHERE tenant_name = 'tenant-a' AND month = DATE '2025-01-01'"
                    )
                )
        finally:
            engine.dispose()

        returncode, output = await _run_alembic(database_url, "upgrade", "head")
        assert returncode == 0, output

        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                event_id = str(
                    await session.scalar(
                        sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = 'historical-excessive-credit'")
                    )
                )
                assert await insert_llm_usage_adjustment_in_session(
                    session,
                    LlmUsageAdjustment(
                        adjustment_key="historical-accepted-credit",
                        usage_event_id=event_id,
                        amount_usd=Decimal("-0.002"),
                        actor_id="auth0|operator-1",
                        reason="Partial historical refund",
                        created_at=datetime.now(timezone.utc),
                    ),
                )
                await session.commit()

            async with sessions() as session:
                with pytest.raises(
                    LlmUsageAdjustmentRejected,
                    match="llm_usage_adjustments_nonnegative_effective_cost",
                ):
                    await insert_llm_usage_adjustment_in_session(
                        session,
                        LlmUsageAdjustment(
                            adjustment_key="historical-excessive-credit",
                            usage_event_id=event_id,
                            amount_usd=Decimal("-0.002"),
                            actor_id="auth0|operator-1",
                            reason="Cumulative credits exceed the original charge",
                            created_at=datetime.now(timezone.utc),
                        ),
                    )
                await session.rollback()

            async with sessions() as session:
                adjustment_count = await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM llm_usage_adjustments WHERE usage_event_id = CAST(:event_id AS uuid)"
                    ),
                    {"event_id": event_id},
                )
                spend = await session.scalar(
                    sa.text(
                        "SELECT total_cost_usd FROM tenant_month_spend "
                        "WHERE tenant_name = 'tenant-a' AND month = DATE '2025-01-01'"
                    )
                )
            assert adjustment_count == 1
            assert spend is None
        finally:
            await async_engine.dispose()


async def test_current_month_adjustment_fails_if_promised_counter_is_missing() -> None:
    async with _disposable_database() as database_url:
        returncode, output = await _run_alembic(database_url, "upgrade", "head")
        assert returncode == 0, output

        event = replace(
            _usage_event(),
            usage_event_key="current-adjustment-missing-counter",
            created_at=datetime.now(timezone.utc),
        )
        async_url = (
            sa.engine.make_url(database_url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        async_engine = create_async_engine(async_url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                await seed_settled_reporting_attempt(
                    session,
                    key=event.usage_event_key,
                    digest=event.usage_event_digest,
                    tenant=event.tenant_name,
                    subject=canonical_budget_subject_key(tenant_budget_context(event.tenant_name)),
                    period=datetime.now(timezone.utc).date().replace(day=1),
                    provider=event.provider,
                    model=event.model_name,
                    total=event.total_cost_usd,
                )
                assert await insert_llm_usage_event_in_session(session, event) is True
                event_id = str(
                    await session.scalar(
                        sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = :key"),
                        {"key": event.usage_event_key},
                    )
                )
                await session.execute(
                    sa.text(
                        "DELETE FROM tenant_month_spend "
                        "WHERE tenant_name = 'tenant-a' AND user_id = '' AND principal_type = 'system'"
                    )
                )
                await session.commit()

            async with sessions() as session:
                with pytest.raises(DBAPIError, match="has no month-spend counter row"):
                    await insert_llm_usage_adjustment_in_session(
                        session,
                        LlmUsageAdjustment(
                            adjustment_key="current-credit-missing-counter",
                            usage_event_id=event_id,
                            amount_usd=Decimal("-0.001"),
                            actor_id="auth0|operator-1",
                            reason="Current provider refund",
                            created_at=datetime.now(timezone.utc),
                        ),
                    )
                await session.rollback()

            async with sessions() as session:
                adjustment_count = await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM llm_usage_adjustments "
                        "WHERE adjustment_key = 'current-credit-missing-counter'"
                    )
                )
            assert adjustment_count == 0
        finally:
            await async_engine.dispose()
