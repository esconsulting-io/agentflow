"""The historical write-off must never discard current or attempt-bound receipts."""

import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.migration_models import PersistenceOutbox
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, scope

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def upgrade(sync):
    with Operations.context(MigrationContext.configure(sync)):
        importlib.import_module("migrations.versions.0230_archive_legacy_usage").upgrade()


async def test_archive_preserves_new_malformed_and_attempt_bound_receipts(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await arm(scope(uuid.uuid4().hex))
        async with sessions() as session:
            key = await session.scalar(sa.text("SELECT usage_event_key FROM provider_attempt_evidence"))
            payloads = [
                {"accounting_contract_version": 1},
                {"accounting_contract_version": None},
                {"accounting_contract_version": "0"},
                {"accounting_contract_version": 2},
                {"charge_digest": "retained"},
                {"usage_event_key": key},
                {"accounting_contract_version": 0},
                {},
            ]
            for payload in payloads:
                await session.execute(sa.insert(PersistenceOutbox).values(handler="record_llm_usage", payload=payload))
            await session.execute(sa.insert(PersistenceOutbox).values(handler="other_handler", payload={}))
            await session.execute(
                sa.insert(PersistenceOutbox).values(handler="record_llm_usage", payload={}, usage_event_key=key)
            )
            await session.commit()
            before = dict((await session.execute(sa.text("SELECT id,to_jsonb(o) FROM persistence_outbox o"))).all())
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
            await conn.run_sync(upgrade)
        async with sessions() as session:
            archived = dict(
                (await session.execute(sa.text("SELECT id,source_row FROM legacy_usage_outbox_archive"))).all()
            )
            remaining = dict((await session.execute(sa.text("SELECT id,to_jsonb(o) FROM persistence_outbox o"))).all())
            expected = {
                row_id: row
                for row_id, row in before.items()
                if row["handler"] == "record_llm_usage"
                and row["payload"] in ({"accounting_contract_version": 0}, {})
                and row["usage_event_key"] is None
            }
            assert archived == expected
            assert len(archived) == 2
            assert remaining == {row_id: row for row_id, row in before.items() if row_id not in expected}
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "dispatchable"


async def test_archive_transaction_rollback_keeps_original_receipt(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        async with sessions() as session:
            row_id = await session.scalar(
                sa.insert(PersistenceOutbox)
                .values(handler="record_llm_usage", payload={})
                .returning(PersistenceOutbox.id)
            )
            await session.commit()
        with pytest.raises(RuntimeError, match="interrupted migration"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade)
                raise RuntimeError("interrupted migration")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == row_id
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT id FROM legacy_usage_outbox_archive")) == row_id
