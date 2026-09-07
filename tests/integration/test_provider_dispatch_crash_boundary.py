"""What survives a hard process exit between dispatch and settlement.

`os._exit` is the only honest way to test this. A raised exception, a cancelled
task, or a `SIGTERM` all give Python a chance to run cleanup, and cleanup is
precisely what a crashed pod does not get. These tests run the arming half in a
real subprocess that kills itself with no unwinding at all, then bring up a
second process against the same database and ask what is still there.

The invariant is one-directional. A request that reached the provider may have
been billed, so its accounting intent has to be durable *before* dispatch and
has to converge to a charge afterwards even though no outcome ever came back.
Losing it under-reports spend; recording it twice over-charges the tenant. Both
are pinned here.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import (
    HANDLER_PROVIDER_DISPATCH_ATTEMPT,
    STALE_DISPATCH_ERROR_TYPE,
)
from framework.database.connection import get_database
from framework.llm import litellm_service
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

TEST_REDIS_URL = os.getenv("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
_PROCESS_HELPER = Path(__file__).parents[1] / "fixtures" / "provider_cost_process.py"
_SNAPSHOT_CEILING = Decimal("0.25")


@pytest_asyncio.fixture(autouse=True)
async def _close_runtime_redis_after_test():
    yield
    await litellm_service.close_llm_counter_redis()


async def _run_provider_cost_process(
    action: str,
    *,
    tenant: str,
    payload_path: Path | None = None,
    expected_returncode: int = 0,
) -> str:
    command = [sys.executable, str(_PROCESS_HELPER), action, "--tenant", tenant]
    if payload_path is not None:
        command.extend(("--payload", str(payload_path)))
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=Path(__file__).parents[2],
        env={**os.environ, "REDIS_URL": TEST_REDIS_URL},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == expected_returncode, stderr.decode()
    return stdout.decode()


def _price_snapshot(*, ceiling_usd: str) -> dict[str, object]:
    return AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        currency="USD",
        pricing_source="openai-pricing",
        source_reference="rate-card-test",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="b" * 64,
        request_dimensions={"service_tier": "default", "routing_mode": "direct"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.25"),
                rate_entry_id="rate-input",
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("2"),
                rate_entry_id="rate-output",
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal(ceiling_usd),
    ).to_payload()


def _dispatch_evidence(
    *,
    snapshot_ceiling_usd: str | None = "0.25",
    reservation_ceiling_usd: str | None = "1.00",
) -> dict[str, object]:
    """Exactly the evidence `arm_provider_dispatch_accounting` commits."""
    return {
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "requested_model_name": "openai/gpt-5.4-mini",
        "resolved_model_name": "openai/gpt-5.4-mini",
        "operation": "chat_completion",
        "installation_id": "installation-crash-boundary-test",
        "billing_scope_id": "billing-scope-crash-boundary-test",
        "credential_version_id": "credential-version-crash-boundary-test",
        "principal_type": "human",
        "rate_card_id": None,
        # Deliberately different: recovery must use the price snapshot.
        "reservation_ceiling_usd": reservation_ceiling_usd,
        "price_snapshot": _price_snapshot(ceiling_usd=snapshot_ceiling_usd)
        if snapshot_ceiling_usd is not None
        else None,
        "provider_request_id": "agentflow-crash-boundary-request",
        "request_digest": "0" * 64,
    }


async def _crash_after_arming(
    *,
    tenant: str,
    tmp_path: Path,
    usage_event_key: str,
    snapshot_ceiling_usd: str | None = "0.25",
    reservation_ceiling_usd: str | None = "1.00",
) -> str:
    payload_path = tmp_path / f"{usage_event_key}.json"
    payload_path.write_text(
        json.dumps(
            {
                "usage_event_key": usage_event_key,
                "budget_reservation_release": None,
                "dispatch_evidence": _dispatch_evidence(
                    snapshot_ceiling_usd=snapshot_ceiling_usd,
                    reservation_ceiling_usd=reservation_ceiling_usd,
                ),
            }
        )
    )
    output = await _run_provider_cost_process(
        "arm-dispatch-crash",
        tenant=tenant,
        payload_path=payload_path,
        expected_returncode=91,
    )
    outbox_id = output.strip().splitlines()[-1].removeprefix("armed=")
    assert outbox_id and outbox_id != output.strip().splitlines()[-1]
    return outbox_id


async def _make_attempt_stale(outbox_id: str) -> str | None:
    """Bring the attempt's stale deadline forward, as real elapsed time would."""
    database = await get_database()
    async with database.async_session_factory() as session:
        phase = await session.scalar(
            sa.text("SELECT payload->>'phase' FROM persistence_outbox WHERE id = :id"),
            {"id": outbox_id},
        )
        await session.execute(
            sa.text("UPDATE persistence_outbox SET next_retry_at = NOW() WHERE id = :id"),
            {"id": outbox_id},
        )
        await session.commit()
    return phase


async def _cleanup(usage_event_key: str) -> None:
    database = await get_database()
    async with database.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM llm_usage_events WHERE usage_event_key = :key"),
            {"key": usage_event_key},
        )
        await session.execute(
            sa.text(
                "DELETE FROM persistence_outbox WHERE COALESCE(  payload->>'usage_event_key', usage_event_key) = :key"
            ),
            {"key": usage_event_key},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_dispatch_intent_survives_a_hard_process_exit_and_is_recoverable(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """The intent must be durable before the provider could ever be reached."""
    usage_event_key = f"usage_crash_intent_{uuid4().hex}"
    try:
        outbox_id = await _crash_after_arming(
            tenant=processing_tenant,
            tmp_path=tmp_path,
            usage_event_key=usage_event_key,
        )

        database = await get_database()
        async with database.async_session_factory() as session:
            row = (
                (
                    await session.execute(
                        sa.text("SELECT payload FROM persistence_outbox WHERE id = :id AND handler = :handler"),
                        {"id": outbox_id, "handler": HANDLER_PROVIDER_DISPATCH_ATTEMPT},
                    )
                )
                .mappings()
                .one()
            )

        # A brand-new process, with none of the crashed one's memory, can still
        # see the full billing identity the charge will need.
        assert row["payload"]["phase"] == "dispatchable"
        assert row["payload"]["usage_event_key"] == usage_event_key
        evidence = row["payload"]["dispatch_evidence"]
        assert evidence["installation_id"] == "installation-crash-boundary-test"
        assert evidence["billing_scope_id"] == "billing-scope-crash-boundary-test"
        assert evidence["reservation_ceiling_usd"] == "1.00"
        assert evidence["price_snapshot"]["ceiling_usd"] == "0.25"
    finally:
        await _cleanup(usage_event_key)


@pytest.mark.asyncio
async def test_a_stale_dispatchable_attempt_converts_to_a_flagged_ceiling_charge(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """No outcome came back, so the captured price receipt is the bound.

    There are no tokens to price -- the process died before any response was
    read -- so the charge is the snapshot ceiling captured before dispatch.
    The deliberately different Redis reservation must not rewrite that fact.
    """
    usage_event_key = f"usage_crash_ceiling_{uuid4().hex}"
    try:
        outbox_id = await _crash_after_arming(
            tenant=processing_tenant,
            tmp_path=tmp_path,
            usage_event_key=usage_event_key,
        )
        assert await _make_attempt_stale(outbox_id) == "dispatchable"

        assert "drained=1" in await _run_provider_cost_process("drain", tenant=processing_tenant)

        database = await get_database()
        async with database.async_session_factory() as session:
            recovered = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT payload, usage_total_cost_usd FROM persistence_outbox "
                            "WHERE handler = :handler AND COALESCE("
                            "  payload->>'usage_event_key', usage_event_key) = :key"
                        ),
                        {"handler": HANDLER_RECORD_LLM_USAGE, "key": usage_event_key},
                    )
                )
                .mappings()
                .one()
            )

        assert recovered["usage_total_cost_usd"] == _SNAPSHOT_CEILING
        payload = recovered["payload"]
        assert payload["success"] is False
        assert payload["error_type"] == STALE_DISPATCH_ERROR_TYPE
        assert payload["pricing_basis"]["cost_source"] == "captured_ceiling"
        assert payload["pricing_basis"]["pricing_source"] == "attempt_price_snapshot"
        assert payload["price_snapshot"]["ceiling_usd"] == "0.25"
        assert payload["metadata"]["provider_dispatch_phase"] == "dispatchable"
        assert payload["installation_id"] == "installation-crash-boundary-test"
    finally:
        await _cleanup(usage_event_key)


@pytest.mark.asyncio
async def test_an_unbounded_stale_dispatch_is_parked_rather_than_invented(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """With no reservation there is nothing to bound the spend.

    Recording zero would under-report and recording a guess would over-charge,
    so the evidence stays parked as a terminal failure for an operator.
    """
    usage_event_key = f"usage_crash_unbounded_{uuid4().hex}"
    try:
        outbox_id = await _crash_after_arming(
            tenant=processing_tenant,
            tmp_path=tmp_path,
            usage_event_key=usage_event_key,
            snapshot_ceiling_usd=None,
            reservation_ceiling_usd=None,
        )
        assert await _make_attempt_stale(outbox_id) == "dispatchable"

        await _run_provider_cost_process("drain", tenant=processing_tenant)

        database = await get_database()
        async with database.async_session_factory() as session:
            usage_rows = await session.scalar(
                sa.text("SELECT count(*) FROM llm_usage_events WHERE usage_event_key = :key"),
                {"key": usage_event_key},
            )
            parked = (
                (
                    await session.execute(
                        sa.text("SELECT last_error FROM persistence_outbox WHERE id = :id"),
                        {"id": outbox_id},
                    )
                )
                .mappings()
                .one()
            )

        assert usage_rows == 0
        assert "neither a price snapshot nor reserved capacity available" in (parked["last_error"] or "")
    finally:
        await _cleanup(usage_event_key)


@pytest.mark.asyncio
async def test_a_legacy_reservation_only_dispatch_remains_recoverable(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """An attempt armed before snapshot rollout still settles its held bound."""
    usage_event_key = f"usage_crash_legacy_reservation_{uuid4().hex}"
    try:
        outbox_id = await _crash_after_arming(
            tenant=processing_tenant,
            tmp_path=tmp_path,
            usage_event_key=usage_event_key,
            snapshot_ceiling_usd=None,
            reservation_ceiling_usd="1.00",
        )
        assert await _make_attempt_stale(outbox_id) == "dispatchable"

        assert "drained=1" in await _run_provider_cost_process("drain", tenant=processing_tenant)

        database = await get_database()
        async with database.async_session_factory() as session:
            recovered = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT payload, usage_total_cost_usd FROM persistence_outbox "
                            "WHERE handler = :handler AND COALESCE("
                            "  payload->>'usage_event_key', usage_event_key) = :key"
                        ),
                        {"handler": HANDLER_RECORD_LLM_USAGE, "key": usage_event_key},
                    )
                )
                .mappings()
                .one()
            )

        assert recovered["usage_total_cost_usd"] == Decimal("1.00")
        payload = recovered["payload"]
        assert "price_snapshot" not in payload
        assert payload["pricing_basis"]["pricing_source"] == "budget_reservation_ceiling"
        assert payload["pricing_basis"]["rate_card_id"] is None
    finally:
        await _cleanup(usage_event_key)


@pytest.mark.asyncio
async def test_settlement_is_idempotent_across_a_process_restart(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """A crash between draining and acknowledging must not double-charge.

    The recovered ceiling is enqueued once, then the same intent is replayed as
    a second independent process would replay it. The charge is keyed by
    `usage_event_key`, so the second write must land on the existing row rather
    than beside it.
    """
    usage_event_key = f"usage_crash_idempotent_{uuid4().hex}"
    try:
        outbox_id = await _crash_after_arming(
            tenant=processing_tenant,
            tmp_path=tmp_path,
            usage_event_key=usage_event_key,
        )
        assert await _make_attempt_stale(outbox_id) == "dispatchable"
        assert "drained=1" in await _run_provider_cost_process("drain", tenant=processing_tenant)

        database = await get_database()
        async with database.async_session_factory() as session:
            recovered = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT id, payload FROM persistence_outbox WHERE handler = :handler "
                            "AND COALESCE(payload->>'usage_event_key', usage_event_key) = :key"
                        ),
                        {"handler": HANDLER_RECORD_LLM_USAGE, "key": usage_event_key},
                    )
                )
                .mappings()
                .one()
            )
        replay_path = tmp_path / f"replay-{usage_event_key}.json"
        replay_path.write_text(json.dumps(recovered["payload"]))

        # Settle it in one process, then have a second process re-enqueue and
        # settle the identical intent, exactly as a crashed-then-retried worker
        # would.
        assert "drained=1" in await _run_provider_cost_process("drain", tenant=processing_tenant)
        assert "enqueued" in await _run_provider_cost_process(
            "enqueue", tenant=processing_tenant, payload_path=replay_path
        )
        assert "drained=1" in await _run_provider_cost_process("drain", tenant=processing_tenant)

        async with database.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT total_cost_usd FROM llm_usage_events WHERE usage_event_key = :key",
                        ),
                        {"key": usage_event_key},
                    )
                )
                .mappings()
                .all()
            )

        assert len(rows) == 1, f"the restart double-charged: {rows}"
        assert rows[0]["total_cost_usd"] == _SNAPSHOT_CEILING
    finally:
        await _cleanup(usage_event_key)


@pytest.mark.asyncio
async def test_the_provider_is_reached_only_after_the_intent_is_durable(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """Ordering, proven from inside the provider call itself.

    The subprocess patches the provider transport to look up its own dispatch
    intent and then hard-exit. Reaching that code at all means the request was
    about to leave the process; finding exactly one `dispatchable` row there
    means the intent was already durable. The 92 exit code is the assertion --
    any other ordering raises inside the patched transport and exits non-92.
    """
    usage_event_key = f"usage_responses_dispatch_crash_{uuid4().hex}"
    payload_path = tmp_path / "responses-dispatch-crash.json"
    payload_path.write_text(json.dumps({"usage_event_key": usage_event_key}))
    try:
        output = await _run_provider_cost_process(
            "responses-dispatch-crash",
            tenant=processing_tenant,
            payload_path=payload_path,
            expected_returncode=92,
        )
        outbox_id = output.strip().splitlines()[-1].removeprefix("armed=")

        database = await get_database()
        async with database.async_session_factory() as session:
            row = (
                (
                    await session.execute(
                        sa.text("SELECT payload FROM persistence_outbox WHERE id = :id AND handler = :handler"),
                        {"id": outbox_id, "handler": HANDLER_PROVIDER_DISPATCH_ATTEMPT},
                    )
                )
                .mappings()
                .one()
            )
        assert row["payload"]["phase"] == "dispatchable"
        assert row["payload"]["usage_event_key"] == usage_event_key
    finally:
        await _cleanup(usage_event_key)
