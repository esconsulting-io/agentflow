"""A seeded tenant (tests/fixtures/seeded_tenants.py) names only itself and never sees another test's writes.

Suites that build an expensive world once per module (knowledge bases, uploads) hand every test its own tenant on
that world. These probes seed rows that name the seed tenant the way production writes do (a knowledge base's
storage bucket, a tenant-keyed accounting row), then check each test tenant.
"""

from __future__ import annotations

from datetime import date
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import KnowledgeBaseModel, usage_summary_dirty
from agentflow_core.storage.s3_service import get_tenant_s3_bucket_name
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.seeded_tenants import seeded_template, seeded_tenant
from tests.integration.tools.kb_files_world import cleanup_created_knowledge_bases as cleanup_created_knowledge_bases

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="function")]

_SEEDED_DAY = date(2026, 1, 1)
_SENTINEL_DAY = date(2026, 1, 2)


async def _seed(tenant: str) -> str:
    kb = make_knowledge_base(name="Seeded probe", tenant=tenant, created_by_user_id="seeded-probe")
    await kb.save_to_database()
    async with get_async_session() as session:
        await session.execute(
            sa.insert(usage_summary_dirty).values(tenant_name=tenant, usage_day=_SEEDED_DAY, usage_hour=sa.func.now())
        )
        await session.commit()
    return kb.id


async def _rows_naming(*labels: str) -> dict[str, int]:
    """How many rows of each table spell any of ``labels`` anywhere."""
    patterns = [f"%{label}%" for label in labels]
    async with get_async_session() as session:
        tables = (
            await session.scalars(
                sa.text(
                    "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
                    "WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
                )
            )
        ).all()
        counts = {}
        for table in tables:
            count = await session.scalar(
                sa.text(f"SELECT count(*) FROM {table} AS t WHERE t::text LIKE ANY (:patterns)"),  # noqa: S608  # QRY-5[fixed-identifier]: names come from pg_tables via format('%I')
                {"patterns": patterns},
            )
            if count:
                counts[table] = count
    return counts


async def test_each_tenant_names_itself_and_sees_none_of_the_previous_tenants_writes() -> None:
    """Fails when seeded rows keep naming the seed tenant or its bucket, or a test's write reaches the next test."""
    seeded_as: list[str] = []

    async def seed(tenant: str) -> str:
        seeded_as.append(tenant)
        return await _seed(tenant)

    async with seeded_template(seed) as template:
        for _ in range(2):
            tenant = f"processing-test-seeded-{uuid.uuid4().hex[:12]}"
            async with seeded_tenant(template, tenant) as kb_id:
                async with get_async_session() as session:
                    bucket = await session.scalar(
                        sa.select(KnowledgeBaseModel.s3_bucket).where(KnowledgeBaseModel.id == uuid.UUID(kb_id))
                    )
                    tenants = (await session.scalars(sa.select(usage_summary_dirty.c.tenant_name))).all()
                    days = (await session.scalars(sa.select(usage_summary_dirty.c.usage_day))).all()
                assert (bucket, tenants, days) == (get_tenant_s3_bucket_name(tenant), [tenant], [_SEEDED_DAY])
                assert await _rows_naming(seeded_as[0], get_tenant_s3_bucket_name(seeded_as[0])) == {}
                async with get_async_session() as session:
                    await session.execute(
                        sa.insert(usage_summary_dirty).values(
                            tenant_name=tenant, usage_day=_SENTINEL_DAY, usage_hour=sa.func.now()
                        )
                    )
                    await session.commit()
    assert len(seeded_as) == 1
