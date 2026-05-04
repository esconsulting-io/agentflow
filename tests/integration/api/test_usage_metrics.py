"""Integration tests for ``GET /api/v1/admin/usage/metrics``.

Requires a real disposable tenant Postgres, mirroring the usage summary
integration tests. The endpoint reads broad tenant-local operational tables
(``conversations`` and ``conversation_parts``), so these tests clear those
source rows around each case.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database, set_current_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(
        not os.getenv("TENANT"),
        reason="Explicit disposable TENANT required because usage source tables are cleared",
    ),
    pytest.mark.skipif(
        os.getenv("TENANT", "").lower() == "syncly" and os.getenv("ALLOW_USAGE_METRICS_TESTS_ON_SYNCLY") != "1",
        reason="Refusing to clear usage tables in TENANT=syncly without ALLOW_USAGE_METRICS_TESTS_ON_SYNCLY=1",
    ),
]

TENANT = os.getenv("TENANT", "")


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_usage_metric_sources():
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversation_parts"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations"))
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_metrics_agent_%'"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversation_parts"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations"))
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_metrics_agent_%'"))
        await session.commit()


@pytest.fixture
def authed_client():
    # See test_brand_profile_endpoints.py admin_client for the dev-bypass rationale.
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="dev|local-dev-user",
        email="admin@example.com",
        tenant_name=TENANT,
        token_scopes=[],
        raw_token=None,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def non_admin_client():
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="auth0|viewer",
        email="viewer@example.com",
        tenant_name=TENANT,
        token_scopes=[],
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def _insert_agent(*, agent_id: str, agent_name: str) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO agents (id, name, implementation_type, is_active)
        VALUES (:agent_id, :agent_name, 'user', true)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(sql, {"agent_id": agent_id, "agent_name": agent_name})
        await session.commit()


async def _insert_conversation(
    *,
    conversation_id: str,
    user_id: str,
    agent_id: str,
    created_at: datetime,
) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO conversations (id, user_id, title, agent_id, is_active, created_at, updated_at)
        VALUES (:conversation_id, :user_id, 'Usage metrics test', :agent_id, true, :created_at, :created_at)
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "created_at": _naive_utc(created_at),
            },
        )
        await session.commit()


async def _insert_event(
    *,
    user_id: str = "auth0|alice",
    principal_type: str = "human",
    agent_id: str = "usage_metrics_agent_main",
    agent_name: str = "Usage Metrics MainAgent",
    provider: str = "anthropic",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    duration_ms: int | None = 1000,
    success: bool = True,
    created_at: datetime | None = None,
) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO llm_usage_events (
            created_at, tenant_name, user_id, principal_type,
            agent_id, agent_name, provider, model_name,
            input_tokens, output_tokens, input_cost_usd, output_cost_usd, total_cost_usd,
            pricing_version, duration_ms, success
        ) VALUES (
            COALESCE(:created_at, NOW()), :tenant_name, :user_id, :principal_type,
            :agent_id, :agent_name, :provider, :model_name,
            :input_tokens, :output_tokens, 0, 0, 0,
            '2026-04-23', :duration_ms, :success
        )
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "created_at": created_at,
                "tenant_name": TENANT,
                "user_id": user_id,
                "principal_type": principal_type,
                "agent_id": agent_id,
                "agent_name": agent_name,
                "provider": provider,
                "model_name": model_name,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "duration_ms": duration_ms,
                "success": success,
            },
        )
        await session.commit()


async def _insert_part(
    *,
    conversation_id: str,
    part_type: str,
    seq: int,
    started_at: datetime,
    content: str = "",
    tool_name: str | None = None,
    status: str | None = "completed",
    duration_ms: int | None = None,
    feedback: str | None = None,
    feedback_updated_at: datetime | None = None,
) -> None:
    db = await get_database()
    completed_at = _naive_utc(started_at + timedelta(milliseconds=duration_ms or 0)) if duration_ms else None
    sql = sa.text(
        """
        INSERT INTO conversation_parts (
            id, conversation_id, part_type, seq, content, call_id, root_call_id,
            tool_name, status, started_at, completed_at, duration_ms, feedback, feedback_updated_at
        ) VALUES (
            :id, :conversation_id, :part_type, :seq, :content, :call_id, :root_call_id,
            :tool_name, :status, :started_at, :completed_at, :duration_ms, :feedback, :feedback_updated_at
        )
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "id": f"usage_metrics_part_{uuid.uuid4().hex}",
                "conversation_id": conversation_id,
                "part_type": part_type,
                "seq": seq,
                "content": content,
                "call_id": f"usage_metrics_call_{uuid.uuid4().hex}",
                "root_call_id": f"usage_metrics_root_{uuid.uuid4().hex}",
                "tool_name": tool_name,
                "status": status,
                "started_at": _naive_utc(started_at),
                "completed_at": completed_at,
                "duration_ms": duration_ms,
                "feedback": feedback,
                "feedback_updated_at": _naive_utc(feedback_updated_at) if feedback_updated_at else None,
            },
        )
        await session.commit()


@pytest.mark.asyncio
async def test_usage_metrics_rejects_non_admin_users(non_admin_client):
    async with non_admin_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics")

    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_usage_metrics_empty_state_returns_seeded_ranges(authed_client):
    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["range"] == "7d"
    assert body["totals"]["requests"] == 0
    assert body["totals"]["success_rate"] is None
    assert body["totals"]["active_users"] == 0
    assert body["totals"]["conversations"] == 0
    assert body["totals"]["tool_calls"] == 0
    assert body["totals"]["feedback_total"] == 0
    assert body["totals"]["feedback_coverage"] is None
    assert len(body["by_day"]) == 7
    assert all(row["requests"] == 0 and row["tool_calls"] == 0 for row in body["by_day"])
    assert body["by_model"] == []
    assert body["by_tool"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []
    assert len(body["heatmap"]) == 7 * 24
    assert all(bucket["requests"] == 0 and bucket["tool_calls"] == 0 for bucket in body["heatmap"])


@pytest.mark.asyncio
async def test_usage_metrics_aggregates_requests_latency_feedback_tools_and_heatmap(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    main_agent_id = "usage_metrics_agent_main"
    sub_agent_id = "usage_metrics_agent_sub"
    alice_conv_id = "usage_metrics_conv_alice"
    bob_conv_id = "usage_metrics_conv_bob"

    await _insert_agent(agent_id=main_agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_agent(agent_id=sub_agent_id, agent_name="Usage Metrics SubAgent")
    await _insert_conversation(
        conversation_id=alice_conv_id,
        user_id="auth0|alice",
        agent_id=main_agent_id,
        created_at=now,
    )
    await _insert_conversation(
        conversation_id=bob_conv_id,
        user_id="auth0|bob",
        agent_id=sub_agent_id,
        created_at=now,
    )

    await _insert_event(
        user_id="auth0|alice",
        agent_id=main_agent_id,
        agent_name="Usage Metrics MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=100,
        output_tokens=40,
        duration_ms=1000,
        created_at=now,
    )
    await _insert_event(
        user_id="auth0|alice",
        principal_type="service",
        agent_id=main_agent_id,
        agent_name="Legacy MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=50,
        output_tokens=30,
        duration_ms=3000,
        created_at=now,
    )
    await _insert_event(
        user_id="auth0|bob",
        agent_id=sub_agent_id,
        agent_name="Usage Metrics SubAgent",
        model_name="claude-sonnet-4-5",
        input_tokens=20,
        output_tokens=10,
        duration_ms=5000,
        success=False,
        created_at=now,
    )

    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        duration_ms=600,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="tool_request",
        seq=2,
        tool_name="search_web",
        duration_ms=1200,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="resolve_users",
        status="failed",
        duration_ms=2400,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="agent_text",
        seq=3,
        content="Helpful answer",
        feedback="thumbs_up",
        feedback_updated_at=now,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_text",
        seq=2,
        content="Less helpful answer",
        feedback="thumbs_down",
        feedback_updated_at=now,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_text",
        seq=3,
        content="Unrated answer",
        started_at=now,
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    totals = body["totals"]
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 1
    assert totals["success_rate"] == pytest.approx(66.666666)
    assert totals["input_tokens"] == 170
    assert totals["output_tokens"] == 80
    assert totals["total_tokens"] == 250
    assert totals["active_users"] == 2
    assert totals["conversations"] == 2
    assert totals["tool_calls"] == 3
    assert totals["failed_tool_calls"] == 1
    assert totals["tool_success_rate"] == pytest.approx(66.666666)
    assert totals["feedback_total"] == 2
    assert totals["feedback_thumbs_up"] == 1
    assert totals["feedback_thumbs_down"] == 1
    assert totals["feedback_positive_rate"] == pytest.approx(50.0)
    assert totals["feedback_coverage"] == pytest.approx(66.666666)
    assert totals["assistant_messages"] == 3
    assert totals["avg_request_duration_ms"] == pytest.approx(3000.0)
    assert totals["p50_request_duration_ms"] == pytest.approx(3000.0)
    assert totals["p95_request_duration_ms"] == pytest.approx(4800.0)
    assert totals["avg_tool_duration_ms"] == pytest.approx(1400.0)
    assert totals["avg_tokens_per_request"] == pytest.approx(250 / 3)
    assert totals["requests_per_active_user"] == pytest.approx(1.5)

    by_model = {row["model"]: row for row in body["by_model"]}
    assert by_model["claude-opus-4-7"]["requests"] == 2
    assert by_model["claude-opus-4-7"]["failed_requests"] == 0
    assert by_model["claude-opus-4-7"]["total_tokens"] == 220
    assert by_model["claude-sonnet-4-5"]["requests"] == 1
    assert by_model["claude-sonnet-4-5"]["success_rate"] == pytest.approx(0.0)

    assert [(tool["tool_name"], tool["calls"]) for tool in body["by_tool"]] == [
        ("search_web", 2),
        ("resolve_users", 1),
    ]
    assert body["by_tool"][0]["success_rate"] == pytest.approx(100.0)
    assert body["by_tool"][1]["failed_calls"] == 1

    populated_day = next(row for row in body["by_day"] if row["date"] == now.strftime("%Y-%m-%d"))
    assert populated_day["requests"] == 3
    assert populated_day["active_users"] == 2
    assert populated_day["conversations"] == 2
    assert populated_day["tool_calls"] == 3
    assert populated_day["feedback_thumbs_up"] == 1
    assert populated_day["feedback_thumbs_down"] == 1

    by_user = {row["user_id"]: row for row in body["by_user"]}
    assert len(body["by_user"]) == 2
    assert by_user["auth0|alice"]["requests"] == 2
    assert by_user["auth0|alice"]["tool_calls"] == 2
    assert by_user["auth0|alice"]["feedback_thumbs_up"] == 1
    assert by_user["auth0|bob"]["failed_requests"] == 1
    assert by_user["auth0|bob"]["failed_tool_calls"] == 1
    assert by_user["auth0|bob"]["feedback_thumbs_down"] == 1

    by_agent = {row["agent_id"]: row for row in body["by_agent"]}
    assert len(body["by_agent"]) == 2
    assert by_agent[main_agent_id]["requests"] == 2
    assert by_agent[main_agent_id]["conversations"] == 1
    assert by_agent[main_agent_id]["tool_calls"] == 2
    assert by_agent[sub_agent_id]["failed_requests"] == 1
    assert by_agent[sub_agent_id]["failed_tool_calls"] == 1

    day_of_week = int(now.strftime("%w"))
    heatmap_bucket = next(
        bucket for bucket in body["heatmap"] if bucket["day_of_week"] == day_of_week and bucket["hour_utc"] == now.hour
    )
    assert heatmap_bucket["requests"] == 3
    assert heatmap_bucket["active_users"] == 2
    assert heatmap_bucket["tool_calls"] == 3


@pytest.mark.asyncio
async def test_usage_metrics_range_filter_applies_to_operational_sources(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    recent = now - timedelta(days=3)
    old = now - timedelta(days=40)
    agent_id = "usage_metrics_agent_main"
    recent_conv_id = "usage_metrics_conv_recent"
    old_conv_id = "usage_metrics_conv_old"

    await _insert_agent(agent_id=agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_conversation(
        conversation_id=recent_conv_id,
        user_id="auth0|alice",
        agent_id=agent_id,
        created_at=recent,
    )
    await _insert_conversation(
        conversation_id=old_conv_id,
        user_id="auth0|old",
        agent_id=agent_id,
        created_at=old,
    )
    await _insert_event(user_id="auth0|alice", agent_id=agent_id, created_at=recent)
    await _insert_event(user_id="auth0|old", agent_id=agent_id, created_at=old)
    await _insert_part(
        conversation_id=recent_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        started_at=recent,
    )
    await _insert_part(
        conversation_id=old_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        started_at=old,
    )
    await _insert_part(
        conversation_id=recent_conv_id,
        part_type="agent_text",
        seq=2,
        feedback="thumbs_up",
        feedback_updated_at=recent,
        started_at=recent,
    )
    await _insert_part(
        conversation_id=old_conv_id,
        part_type="agent_text",
        seq=2,
        feedback="thumbs_down",
        feedback_updated_at=old,
        started_at=old,
    )

    async with authed_client as client:
        recent_resp = await client.get("/api/v1/admin/usage/metrics?range=7d")
        all_resp = await client.get("/api/v1/admin/usage/metrics?range=all")

    assert recent_resp.status_code == 200, recent_resp.text
    assert all_resp.status_code == 200, all_resp.text
    recent_totals = recent_resp.json()["totals"]
    all_totals = all_resp.json()["totals"]
    assert recent_totals["requests"] == 1
    assert recent_totals["conversations"] == 1
    assert recent_totals["tool_calls"] == 1
    assert recent_totals["feedback_total"] == 1
    assert all_totals["requests"] == 2
    assert all_totals["conversations"] == 2
    assert all_totals["tool_calls"] == 2
    assert all_totals["feedback_total"] == 2
