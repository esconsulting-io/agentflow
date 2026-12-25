"""Bounded, read-only blocker diagnostics use real PostgreSQL JSON semantics."""

import json
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa

from agentflow_core.budget.deployment_activation import pending_usage_diagnostics
from agentflow_core.database.migration_models import PersistenceOutbox, PersistenceOutboxLlmUsage
from tests.integration.test_durable_attempt_evidence import isolated_attempts

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_blocked_enrollment_logs_counts_without_mutating_accounting(monkeypatch):
    from agentflow_core.budget import deployment_activation
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.config import settings as config
    from agentflow_core.workers.funder_recovery_worker import reconcile_missing_tenant_budget
    from tests.integration.test_funder_enrollment import enrollment_stack

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    logger = MagicMock()
    monkeypatch.setattr(deployment_activation, "get_logger", lambda: logger)
    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, authority):
        async with sessions() as session:
            await session.execute(
                sa.insert(PersistenceOutbox).values(
                    handler="record_llm_usage",
                    payload={"private": "do-not-log"},
                    attempts=3,
                    state="terminal",
                    next_retry_at=sa.text("'infinity'::timestamptz"),
                )
            )
            await session.commit()
        with pytest.raises(AuthorityUnavailable, match="Pending tenant accounting blocks enrollment"):
            await reconcile_missing_tenant_budget(sessions, authority)
        logger.warning.assert_called_once()
        data = logger.warning.call_args.kwargs["data"]
        assert data["event"] == "budget.enrollment.pending_usage"
        assert data["sampled_records"] == data["retrying_records"] == data["parked_records"] == 1
        assert "do-not-log" not in json.dumps(data)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


async def test_blocker_shapes_are_safe_read_only_and_scope_filtered(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, _):
        payloads = [
            {"private": "do-not-log"},
            {"accounting_contract_version": 1, "provider_attempt_id": "do-not-log"},
            {"accounting_contract_version": "1", "charge_digest": "do-not-log"},
            ["do-not-log"],
        ]
        async with sessions() as session:
            for payload in payloads:
                await session.execute(sa.insert(PersistenceOutbox).values(handler="record_llm_usage", payload=payload))
            other_id = await session.scalar(
                sa.insert(PersistenceOutbox)
                .values(handler="record_llm_usage", payload={})
                .returning(PersistenceOutbox.id)
            )
            await session.execute(
                sa.insert(PersistenceOutboxLlmUsage).values(outbox_id=other_id, usage_budget_subject_key="other")
            )
            await session.execute(sa.insert(PersistenceOutbox).values(handler="unrelated", payload={}))
            await session.commit()
            before = await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox"))
            report = await pending_usage_diagnostics(session, subject="selected", include_unscoped=True)
            assert report["sampled_records"] == 4
            assert report["has_more"] is False
            assert report["invalid_contract_records"] == 2
            assert report["current_contract_records"] == 1
            assert report["non_object_records"] == 1
            assert report["attempt_id_field_records"] == 1
            assert report["charge_evidence_field_records"] == 1
            assert "do-not-log" not in json.dumps(report)
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == before
            scoped = await pending_usage_diagnostics(session, subject="selected", include_unscoped=False)
            assert scoped["sampled_records"] == 0


@pytest.mark.parametrize("count", [1, 50, 51, 200])
async def test_diagnostic_sample_is_capped(monkeypatch, count):
    async with isolated_attempts(monkeypatch) as (sessions, database), sessions() as session:
        await session.execute(
            sa.insert(PersistenceOutbox), [{"handler": "record_llm_usage", "payload": {}} for _ in range(count)]
        )
        await session.commit()
        statements = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        sa.event.listen(database.sync_engine, "before_cursor_execute", capture)
        try:
            report = await pending_usage_diagnostics(session, subject="selected", include_unscoped=True)
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", capture)
        assert len(statements) == 1
        assert report["sampled_records"] == min(count, 50)
        assert report["has_more"] is (count > 50)
        assert report["invalid_contract_records"] == min(count, 50)
