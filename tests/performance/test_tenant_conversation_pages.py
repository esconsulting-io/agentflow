"""Repeatable million-conversation PostgreSQL gate (never a mocked/smaller profile).

Use a dedicated, disposable Docker container: this test RESTARTS it to empty
PostgreSQL shared buffers. It does not flush the host/VM filesystem cache;
"cold" below means cold PostgreSQL buffers, with OS cache state uncontrolled.

    docker run --name es389-postgres -e POSTGRES_PASSWORD=es389-test \
      -e POSTGRES_DB=es389 -p 127.0.0.1:55489:5432 -d pgvector/pgvector:pg16
    export DATABASE_URL=postgresql://postgres:es389-test@127.0.0.1:55489/es389
    export TENANT=es389 CONVERSATION_SCALE_CONTAINER=es389-postgres
    uv run pytest tests/performance/test_tenant_conversation_pages.py -q
    docker rm -f es389-postgres

The integration fixture creates, migrates and drops a separate tenant database.
The JSON report (default /tmp/tenant-conversation-pages.json) contains each SQL
statement, cold/warm EXPLAIN (ANALYZE, BUFFERS) plans, rows, buffers and p95 for
the complete page read. Override CONVERSATION_SCALE_REPORT to retain it elsewhere.
Twenty cold and twenty warm samples per scenario are mandatory; an explicit
CONVERSATION_SCALE_SAMPLES may increase that number. No latency threshold is
invented for a particular machine: bounded work and index access are the gate.
"""

import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import statistics
import time

import pytest
from sqlalchemy import event, literal, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError

from framework.conversation_pages import ConversationPageFilters, ConversationPagePosition
from framework.conversation_visibility import ConversationReadVisibility
from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService
from tests.integration.conftest import (
    disposable_processing_tenant as disposable_processing_tenant,
    processing_tenant as processing_tenant,
)

pytestmark = [pytest.mark.performance, pytest.mark.slow, pytest.mark.database, pytest.mark.timeout(1200)]

_ROWS = 1_000_000
_LIMIT = 50
_EPOCH = datetime(2026, 1, 1)


def _nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _p95(samples):
    return statistics.quantiles(samples, n=100, method="inclusive")[94]


async def _seed(db):
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
            INSERT INTO conversations (id, title, scope_partition_key, created_at, updated_at, extra_metadata,
            origin_type)
            SELECT 'scale-' || lpad(n::text, 7, '0'), 'Scale conversation ' || n,
                'account-' || lpad((n % 1000)::text, 4, '0'),
                timestamp '2026-01-01', timestamp '2026-01-01' + (n / 4) * interval '1 second', '{}', 'user_chat'
            FROM generate_series(0, 999999) n
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversation_runs (id, conversation_id, status, started_at, updated_at, extra_metadata)
            SELECT 'base-run-' || n, 'scale-' || lpad(n::text, 7, '0'), 'completed',
                timestamp '2026-01-01', timestamp '2026-01-01', '{}'
            FROM generate_series(0, 999999, 4) n
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts (id, conversation_id, seq, part_type, content, feedback, extra_metadata)
            SELECT 'base-part-' || n, 'scale-' || lpad(n::text, 7, '0'), 0, 'agent_text', 'History',
                CASE WHEN n % 1000 = 0 THEN 'thumbs_up' WHEN n % 1000 = 10 THEN 'thumbs_down' END, '{}'
            FROM generate_series(0, 999999, 10) n
        """)
        )
        # Histories are deliberately concentrated on first/deep page winners
        # in all three scopes, rather than hidden in irrelevant old rows.
        await session.execute(
            text("""
            INSERT INTO conversation_runs (id, conversation_id, status, started_at, updated_at, extra_metadata)
            SELECT 'skew-run-' || c || '-' || n, 'scale-' || lpad(c::text, 7, '0'), 'completed',
                timestamp '2025-01-01' + n * interval '1 second', timestamp '2026-01-01', '{}'
            FROM unnest(ARRAY[999999,999001,999127,799999,799001,799127]) c
            CROSS JOIN generate_series(1, 10000) n
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts (id, conversation_id, seq, part_type, content, feedback, extra_metadata)
            SELECT 'skew-part-' || c || '-' || n, 'scale-' || lpad(c::text, 7, '0'), n, 'agent_text', 'History',
                CASE WHEN n = 1 THEN 'thumbs_up' WHEN n = 2 THEN 'thumbs_down' END, '{}'
            FROM unnest(ARRAY[999999,999001,999127,799999,799001,799127]) c
            CROSS JOIN generate_series(1, 20000) n
        """)
        )
        await session.commit()
    async with db.engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        for table in ("conversations", "conversation_runs", "conversation_parts", "conversation_markers"):
            await connection.execute(text(f"VACUUM (ANALYZE) {table}"))


async def _cold_buffers(db, container):
    await db.engine.dispose()
    process = await asyncio.create_subprocess_exec(
        "docker",
        "restart",
        "--time",
        "1",
        container,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate()
    assert process.returncode == 0, error.decode()
    for attempt in range(100):
        try:
            async with db.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            return
        except (OSError, ConnectionError, DBAPIError):
            if attempt == 99:
                raise
            await asyncio.sleep(0.1)


async def _plans(db, statements):
    plans = []
    async with db.async_session_factory() as session:
        for statement in statements:
            sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            raw = await session.scalar(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql))
            plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]
            nodes = list(_nodes(plan["Plan"]))
            plans.append(
                {
                    "sql": sql,
                    "execution_ms": plan["Execution Time"],
                    "rows_visited": sum(
                        (n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1)
                        for n in nodes
                        if "Relation Name" in n
                    ),
                    "shared_hit_blocks": plan["Plan"].get("Shared Hit Blocks", 0),
                    "shared_read_blocks": plan["Plan"].get("Shared Read Blocks", 0),
                    "plan": plan,
                }
            )
    return plans


async def _generic_summary_plan(db, statement):
    """Explain the parameterized SQL with a generic plan, not a literal proxy."""
    compiled = statement.compile(dialect=postgresql.asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
    arguments = []
    for name in compiled.positiontup:
        bind = compiled.binds[name] if name in compiled.binds else compiled.binds[name.rsplit("_", 1)[0]]
        arguments.append(
            str(
                literal(compiled.params[name], type_=bind.type).compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
        )
    async with db.async_session_factory() as session:
        await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        await session.execute(text("PREPARE conversation_scale_summary AS " + str(compiled)))
        try:
            raw = await session.scalar(
                text(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE conversation_scale_summary ("
                    + ", ".join(arguments)
                    + ")"
                )
            )
        finally:
            await session.execute(text("DEALLOCATE conversation_scale_summary"))
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]
    nodes = list(_nodes(plan["Plan"]))
    assert any(n.get("Index Name") == "idx_conversation_parts_cursor_feedback" for n in nodes)
    assert any(n.get("Index Name") == "idx_conversation_runs_active_cursor" for n in nodes)
    assert not any(
        n.get("Node Type") == "Seq Scan" and n.get("Relation Name") in {"conversation_runs", "conversation_parts"}
        for n in nodes
    )
    assert (
        sum(
            (n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1)
            for n in nodes
            if "Relation Name" in n
        )
        <= 5 * _LIMIT
    )
    return plan


def _assert_bounded(plans, partitions):
    page = plans[0]
    nodes = list(_nodes(page["plan"]["Plan"]))
    expected_index = "idx_conversations_cursor" if partitions is None else "idx_conversations_partition_cursor"
    eligible_indexes = {expected_index}
    if partitions is None:
        eligible_indexes.add("idx_conversations_active_updated_at")
    assert any(n.get("Index Name") in eligible_indexes for n in nodes)
    assert not any(n["Node Type"] == "Seq Scan" and n.get("Relation Name") == "conversations" for n in nodes)
    maximum_candidates = (1 if partitions is None else len(partitions)) * (_LIMIT + 1)
    assert page["rows_visited"] <= maximum_candidates + _LIMIT + 1
    for node in nodes:
        if node["Node Type"] == "Sort":
            assert partitions is not None and len(partitions) > 1
            assert sum(c["Actual Rows"] * c["Actual Loops"] for c in node["Plans"]) <= maximum_candidates
    for plan in plans:
        assert "count(" not in plan["sql"].lower()
        for node in _nodes(plan["plan"]["Plan"]):
            assert node["Node Type"] != "Seq Scan" or node.get("Relation Name") not in {
                "conversation_runs",
                "conversation_parts",
            }
    summary = next(p for p in plans if "ORDER BY conversation_runs.started_at DESC" in p["sql"])
    assert summary["rows_visited"] <= 5 * _LIMIT
    assert any(n.get("Index Name") == "idx_conversation_runs_latest" for n in _nodes(summary["plan"]["Plan"]))
    assert any(n.get("Index Name") == "idx_conversation_parts_cursor_feedback" for n in _nodes(summary["plan"]["Plan"]))


async def test_million_conversation_first_and_deep_pages(processing_tenant):
    container = os.environ.get("CONVERSATION_SCALE_CONTAINER", "")
    assert container.startswith("es389-"), "Set CONVERSATION_SCALE_CONTAINER to a dedicated es389-* Docker container"
    samples = int(os.environ.get("CONVERSATION_SCALE_SAMPLES", "20"))
    assert samples >= 20
    db = await get_database()
    await _seed(db)
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM conversations")) == _ROWS
        server = await session.scalar(text("SELECT version()"))
    report = {
        "rows": _ROWS,
        "accounts": 1000,
        "hq_children": 128,
        "page_size": _LIMIT,
        "server": server,
        "cache_definition": "cold PostgreSQL shared buffers; OS cache uncontrolled",
        "cases": [],
    }
    filters = ConversationPageFilters()
    after = ConversationPagePosition(_EPOCH + timedelta(seconds=800000 // 4), "scale-0800000")
    for name, keys in [
        ("tenant", None),
        ("account", ("account-0001",)),
        ("hq", tuple(f"account-{n:04}" for n in range(128))),
    ]:
        visibility = ConversationReadVisibility(processing_tenant, keys)
        for depth, position in [("first", None), ("deep", after)]:

            async def read(position=position, visibility=visibility):
                return await ConversationService.list_conversation_page(
                    filters=filters, limit=_LIMIT, after=position, visibility=visibility
                )

            statements = []

            def capture(_conn, _cursor, sql, _params, context, _many, statements=statements):
                assert sql.lstrip().upper().startswith("SELECT"), sql
                statements.append(context.compiled.statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
            try:
                page = await read()
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
            assert len(page.conversations) == _LIMIT and page.has_more is True
            assert len(statements) == 3  # page, status+feedback+active flags, attention
            if keys is not None:
                assert all(c.scope_partition_key in keys for c in page.conversations)
            await _cold_buffers(db, container)
            cold_plans = await _plans(db, statements)
            Path("/tmp/conversation-pages-current-plans.json").write_text(json.dumps(cold_plans, indent=2))
            _assert_bounded(cold_plans, keys)
            assert sum(p["shared_read_blocks"] for p in cold_plans) > 0
            cold, warm = [], []
            for _ in range(samples):
                await _cold_buffers(db, container)
                start = time.perf_counter()
                result = await read()
                cold.append((time.perf_counter() - start) * 1000)
                assert [c.id for c in result.conversations] == [c.id for c in page.conversations]
            for _ in range(samples):
                start = time.perf_counter()
                await read()
                warm.append((time.perf_counter() - start) * 1000)
            warm_plans = await _plans(db, statements)
            _assert_bounded(warm_plans, keys)
            summary_statement = next(s for s in statements if "ORDER BY conversation_runs.started_at DESC" in str(s))
            generic_summary_plan = await _generic_summary_plan(db, summary_statement)
            report["cases"].append(
                {
                    "scope": name,
                    "depth": depth,
                    "samples": samples,
                    "cold_p95_ms": _p95(cold),
                    "warm_p95_ms": _p95(warm),
                    "cold_samples_ms": cold,
                    "warm_samples_ms": warm,
                    "cold_plans": cold_plans,
                    "warm_plans": warm_plans,
                    "generic_summary_plan": generic_summary_plan,
                }
            )
            destination = Path(os.environ.get("CONVERSATION_SCALE_REPORT", "/tmp/tenant-conversation-pages.json"))
            destination.write_text(json.dumps(report, indent=2) + "\n")
            print(f"{name}/{depth}: cold p95={_p95(cold):.2f}ms warm p95={_p95(warm):.2f}ms", flush=True)
