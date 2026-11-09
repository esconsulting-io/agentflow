"""The guardrail settings list is one query that never resolves model choices; detail reads resolve them on demand."""

import pytest
from sqlalchemy import event, text

from framework.guardrails.definitions import load_guardrail_definitions
from framework.services import tenant_config_service as service
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_settings_list_is_one_query_and_unavailable_rows_remain_readable(monkeypatch):
    definitions = load_guardrail_definitions()
    async with disposable_guardrail_tenant("settings-catalog") as (tenant, db):
        llm = next(d for d in definitions if d.evaluator_type == "llm")
        deterministic = next(d for d in definitions if d.evaluator_type == "deterministic")
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE guardrails SET available=false WHERE slug=:slug"), {"slug": llm.slug})
            await session.commit()
        model_reads = []

        async def models(tenant):
            assert db.engine.sync_engine.pool.checkedout() == 0
            model_reads.append(tenant)
            return (llm.default_model,)

        monkeypatch.setattr(service, "_get_available_guardrail_models", models)
        statements, checkouts = [], []

        def query(_conn, _cursor, statement, *_args):
            statements.append(statement)

        def checkout(*_args):
            checkouts.append(1)

        engine = db.engine.sync_engine
        event.listen(engine, "before_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        try:
            rows = await service.get_guardrail_settings()
            assert [row["id"] for row in rows] == [definition.slug for definition in definitions]
            assert len(statements) == len(checkouts) == 1
            assert model_reads == []
            assert all("available_models" not in row for row in rows)
            assert next(row for row in rows if row["id"] == llm.slug)["available"] is False

            detail = await service.get_guardrail_setting(llm.slug)
            assert detail["policy"] == llm.default_policy
            assert detail["available"] is False
            assert detail["available_models"] == [llm.default_model]
            assert model_reads == [tenant]
            local = await service.get_guardrail_setting(deterministic.slug)
            assert local["config"] == deterministic.default_config
            assert local["available_models"] == []
            assert model_reads == [tenant]
            assert engine.pool.checkedout() == 0
        finally:
            event.remove(engine, "before_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
