"""A settings index must not resolve model choices or load policies until selection."""

from contextlib import asynccontextmanager
import os

import pytest
from sqlalchemy import event, text

from app.endpoints import tenant_settings
from framework.database.connection import parse_database_url, set_current_tenant
from framework.database.postgresql import PostgreSQLDatabase
from framework.guardrails.definitions import load_guardrail_definitions
from framework.services import tenant_config_service as service

pytestmark = [pytest.mark.integration, pytest.mark.database]


@asynccontextmanager
async def guardrail_page_fixture(monkeypatch):
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    definitions = load_guardrail_definitions()

    async def database():
        return db

    monkeypatch.setattr(service, "get_database", database)
    set_current_tenant(os.environ["TENANT"])
    try:
        for definition in definitions:
            await db.upsert_db_guardrail(
                id=definition.id,
                slug=definition.slug,
                label=definition.label,
                description=definition.description,
                stage=definition.stage,
                execution_mode=definition.execution_mode,
                evaluator_type=definition.evaluator_type,
                default_policy=definition.default_policy,
                default_model=definition.default_model,
                default_config=definition.default_config,
                default_replacement_message=definition.default_replacement_message,
                cadence=definition.cadence,
            )
        yield db, definitions
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM guardrails WHERE slug=ANY(:slugs)"), {"slugs": [d.slug for d in definitions]}
            )
            await session.commit()
        set_current_tenant(None)
        await db.close()


async def test_settings_catalog_is_narrow_and_unavailable_rows_remain_editable(monkeypatch):
    async with guardrail_page_fixture(monkeypatch) as (db, definitions):
        llm = next(d for d in definitions if d.evaluator_type == "llm")
        deterministic = next(d for d in definitions if d.evaluator_type == "deterministic")
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE guardrails SET available_in_catalog=false WHERE slug=:slug"), {"slug": llm.slug}
            )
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
            rows = await tenant_settings.list_tenant_guardrail_summaries()
            assert [row.id for row in rows] == [definition.slug for definition in definitions]
            assert len(statements) == len(checkouts) == 1
            assert model_reads == []
            assert all(
                not (
                    {"policy", "default_policy", "config", "config_schema", "allowed_models", "available_models"}
                    & row.model_dump().keys()
                )
                for row in rows
            )
            assert next(row for row in rows if row.id == llm.slug).available_in_catalog is False
            detail = await tenant_settings.get_tenant_guardrail(llm.slug)
            assert detail.policy == llm.default_policy
            assert detail.available_in_catalog is False
            assert detail.allowed_models == [llm.default_model]
            assert model_reads == [os.environ["TENANT"]]
            local = await tenant_settings.get_tenant_guardrail(deterministic.slug)
            assert local.config == deterministic.default_config
            assert local.config_schema == deterministic.config_schema
            assert local.allowed_models == []
            assert model_reads == [os.environ["TENANT"]]
            assert engine.pool.checkedout() == 0
        finally:
            event.remove(engine, "before_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
