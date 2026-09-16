"""Old synthetic admission failures are retired only with durable no-dispatch proof."""

from dataclasses import replace
from datetime import datetime, timezone
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.billing.attempt_evidence import transition_attempt_in_session
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.rejected_admission_usage import archive_rejected_admission_usage
from framework.services import outbox_handlers, outbox_service
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, record, scope
from tests.integration.test_funder_admission import prepared

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def install_archive(database):
    async with database.begin() as conn:

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("migrations.versions.0236_rejected_admission_usage").upgrade()

        await conn.run_sync(upgrade)
        await conn.run_sync(upgrade)


def synthetic_payload(attempt, **overrides):
    return LlmUsageOutboxPayload.decode(
        {
            "usage_event_key": attempt.usage_event_key,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "tenant_name": attempt.tenant_id,
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "success": False,
            "error_type": "BudgetEnforcementUnavailable",
            "accounting_contract_version": 1,
            "pricing_version": "qa",
            **overrides,
        }
    ).to_payload()


async def test_failed_replay_keeps_diagnostic_and_retry_without_extra_archive_queries(monkeypatch, caplog):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("diagnostic-retry"))
        payload = synthetic_payload(attempt, error_type="DBAPIError")
        async with sessions() as session:
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.commit()
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)
        archive_queries = []

        def capture_query(conn, cursor, statement, parameters, context, executemany):
            if "rejected_admission_usage_archive" in statement:
                archive_queries.append(statement)

        sa.event.listen(database.sync_engine, "before_cursor_execute", capture_query)
        try:
            with caplog.at_level("INFO"):
                assert await outbox_service.drain_outbox(limit=1) == 0
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", capture_query)
        assert len(archive_queries) == 1
        diagnostic = next(
            entry.data
            for entry in caplog.records
            if getattr(entry, "event", None) == "outbox.llm_usage.rejected_admission_not_eligible"
        )
        failure = next(
            entry.data for entry in caplog.records if getattr(entry, "event", None) == "outbox.llm_usage.handler_failed"
        )
        assert diagnostic["phase"] == "pre_dispatch"
        assert diagnostic["usage_event_key"] == failure["usage_event_key"] == payload["usage_event_key"]
        assert diagnostic["usage_event_digest"] == failure["usage_event_digest"] == payload["usage_event_digest"]
        assert "retained terminal outcome" in failure["error"]
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT attempts FROM persistence_outbox")) == 1
            assert await session.scalar(sa.text("SELECT next_retry_at > now() FROM persistence_outbox")) is True
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0


@pytest.mark.parametrize(
    "case",
    [
        "prepared",
        "dispatchable",
        "unknown",
        "provider_rejected",
        "different_reason",
        "tokens",
        "wrong_model",
        "wrong_provider",
        "wrong_tenant",
        "missing",
    ],
)
@pytest.mark.parametrize("error_type", ["BudgetEnforcementUnavailable", "DBAPIError"])
async def test_no_archive_without_matching_durable_non_dispatch_proof(monkeypatch, caplog, case, error_type):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(
            scope("negative"), dispatchable=case in {"dispatchable", "unknown", "provider_rejected"}
        )
        async with sessions() as session:
            if case not in {"prepared", "dispatchable"}:
                await transition_attempt_in_session(
                    session,
                    attempt_id=attempt.attempt_id,
                    tenant_id=attempt.tenant_id,
                    usage_event_key=attempt.usage_event_key,
                    phase="unknown" if case == "unknown" else "rejected",
                    payload={
                        "reason": "different" if case == "different_reason" else "admission_did_not_authorize_dispatch"
                    },
                )
                await session.commit()
            overrides = {
                "tokens": {"input_tokens": 1},
                "wrong_model": {"model_name": "other"},
                "wrong_provider": {"provider": "other"},
                "wrong_tenant": {"tenant_name": "other"},
                "missing": {"usage_event_key": "absent"},
            }.get(case, {})
            payload = synthetic_payload(attempt, error_type=error_type, **overrides)
            event = LlmUsageOutboxPayload.decode(payload)
            if case == "wrong_tenant":
                with pytest.raises(ValueError, match="active tenant"):
                    await archive_rejected_admission_usage(session, event, payload)
            else:
                with caplog.at_level("INFO"):
                    assert await archive_rejected_admission_usage(session, event, payload) is False
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
        diagnostics = [
            entry.data
            for entry in caplog.records
            if getattr(entry, "event", None) == "outbox.llm_usage.rejected_admission_not_eligible"
        ]
        if case in {"tokens", "wrong_tenant"}:
            assert diagnostics == []
        else:
            assert len(diagnostics) == 1
            diagnostic = diagnostics[0]
            assert diagnostic["usage_event_key"] == event.usage_event_key
            assert diagnostic["usage_event_digest"] == event.usage_event_digest
            assert diagnostic["attempt_found"] is (case != "missing")
            assert diagnostic["provider_matches"] is (case not in {"missing", "wrong_provider"})
            assert diagnostic["phase"] == {
                "missing": None,
                "prepared": "pre_dispatch",
                "dispatchable": "dispatchable",
                "unknown": "unknown",
            }.get(case, "rejected")
            assert diagnostic["model_matches"] is (case not in {"missing", "wrong_model"})
            assert diagnostic["rejection_reason_matches"] is (
                case not in {"prepared", "dispatchable", "unknown", "different_reason", "missing"}
            )
            assert diagnostic["other_transition_exists"] is (case in {"dispatchable", "unknown", "provider_rejected"})
            assert set(diagnostic) == {
                "tenant_name",
                "usage_event_key",
                "usage_event_digest",
                "attempt_id",
                "attempt_found",
                "phase",
                "provider_matches",
                "model_matches",
                "rejection_reason_matches",
                "other_transition_exists",
            }


@pytest.mark.parametrize(
    "error_type", ["BudgetLimitReached", "BudgetEnforcementUnavailable", "DBAPIError", "TimeoutError"]
)
@pytest.mark.parametrize(
    "reason", ["admission_did_not_authorize_dispatch", "user_admission_did_not_authorize_dispatch"]
)
async def test_worker_archives_proven_non_dispatch_and_replays_after_lost_ack(monkeypatch, caplog, error_type, reason):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("archive-test"))
        async with sessions() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": reason},
            )
            await session.commit()
        payload = synthetic_payload(attempt, error_type=error_type)
        async with sessions() as session:
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.commit()
        # Commit the archive without acknowledging the queue, as on a worker crash.
        actions = []
        monkeypatch.setattr(outbox_service, "_schedule_post_commit", actions.append)
        await outbox_handlers._record_llm_usage(payload)
        assert actions == []
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)
        assert await outbox_service.drain_outbox(limit=1) == 1
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 1
            assert await session.scalar(sa.text("SELECT payload FROM rejected_admission_usage_archive")) == payload
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
        assert len(actions) == 1
        assert actions[0] is not None
        with caplog.at_level("INFO"):
            await actions[0].callback()
        completed = [
            entry
            for entry in caplog.records
            if getattr(entry, "event", None) == "outbox.llm_usage.rejected_admission_archived"
        ]
        assert len(completed) == 1
        assert completed[0].data == {
            "tenant_name": attempt.tenant_id,
            "usage_event_key": attempt.usage_event_key,
            "usage_event_digest": payload["usage_event_digest"],
            "error_type": error_type,
        }


@pytest.mark.parametrize("failure", ["archive", "ack"])
async def test_failed_archive_or_ack_preserves_retry_without_completion_signal(monkeypatch, failure):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("archive-rollback"))
        async with sessions() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
            payload = synthetic_payload(attempt, error_type="DBAPIError")
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.commit()
        actions = []
        monkeypatch.setattr(outbox_service, "_schedule_post_commit", actions.append)
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)

        def fail_write(conn, cursor, statement, parameters, context, executemany):
            target = (
                "INSERT INTO rejected_admission_usage_archive"
                if failure == "archive"
                else "DELETE FROM persistence_outbox"
            )
            if target in statement:
                raise RuntimeError("injected recovery write failure")

        sa.event.listen(database.sync_engine, "after_cursor_execute", fail_write)
        try:
            if failure == "archive":
                assert await outbox_service.drain_outbox(limit=1) == 0
            else:
                with pytest.raises(RuntimeError, match="injected recovery write failure"):
                    await outbox_service.drain_outbox(limit=1)
        finally:
            sa.event.remove(database.sync_engine, "after_cursor_execute", fail_write)
        assert actions == []
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == (
                0 if failure == "archive" else 1
            )
            await session.execute(sa.text("UPDATE persistence_outbox SET next_retry_at=now()"))
            await session.commit()
        assert await outbox_service.drain_outbox(limit=1) == 1
        assert len(actions) == 1
        assert actions[0] is not None
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 1


@pytest.mark.parametrize("error_type", ["BudgetEnforcementUnavailable", "DBAPIError"])
async def test_paid_outcome_is_never_archived_even_with_admission_error_label(monkeypatch, error_type):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await arm(scope("paid"))
        await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            event = replace(LlmUsageOutboxPayload.decode(payload), success=False, error_type=error_type)
            assert event.execution_charge is not None
            assert await archive_rejected_admission_usage(session, event, event.to_payload()) is False
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
