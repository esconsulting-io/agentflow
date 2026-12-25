"""Paid-work safety: real PostgreSQL claims, catalog commits, and provider failure boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.conversation_topics import runner, store
from agentflow_core.conversation_topics.models import Classification, NewTopic, TopicSettings, TopicWrite
from agentflow_core.database.connection import get_async_session
from agentflow_core.llm import litellm_service as llm, model_dispatch
from agentflow_core.llm.providers import litellm_transport
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.tenant_model_policy import helper_assignments

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def sql(statement, **params):
    async with get_async_session() as session:
        result = await session.execute(text(statement), params)
        rows = result.mappings().all() if result.returns_rows else []
        await session.commit()
        return rows


@pytest.fixture
async def topic_conversation(processing_tenant):
    await sql("DELETE FROM conversation_topic_progress")
    await sql("DELETE FROM conversation_topic_assignments")
    await sql("DELETE FROM conversation_topics WHERE id <> 'other'")
    await sql("""UPDATE conversation_topic_settings SET enabled=false, last_run_at=NULL, revision=0,
        activity_start_at=now()-interval '60 days', cycle_pending=false, run_token=NULL, run_expires_at=NULL""")
    identity = uuid4().hex
    await sql(
        """INSERT INTO conversations(id,owner_user_id,last_message_at,next_conversation_part_seq, origin_type)
        VALUES (:id,:user,now()-interval '30 days',2, 'user_chat')""",
        id=identity,
        user=canonical_test_user_id(identity),
    )
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content)
        VALUES (:id || '-user',:id,'user',0,'How do I reset my password?'),
               (:id || '-agent',:id,'agent_text',1,'Use the reset link.')""",
        id=identity,
    )
    await store.save_settings(TopicSettings(enabled=True))
    try:
        yield identity
    finally:
        await sql("DELETE FROM conversations WHERE id=:id OR id LIKE :id || '-more-%'", id=identity)


async def prepared(identity):
    token = await store.claim(identity)
    rows = await store.transcript(identity)
    _, _, revision = await store.catalog()
    assert await store.prepare(identity, token, rows, "openai/gpt-5.4-mini", revision)
    return token, rows, revision


async def test_historical_claim_concurrency_and_success_never_replays(topic_conversation, processing_tenant):
    identity = topic_conversation
    assert identity in await store.candidates(10)
    claims = await asyncio.gather(*(store.claim(identity) for _ in range(8)))
    assert sum(c is not None for c in claims) == 1
    token = next(c for c in claims if c is not None)
    rows = await store.transcript(identity)
    _, _, revision = await store.catalog()
    assert await store.prepare(identity, token, rows, "test", revision)
    result = Classification(
        existing_topic_ids=[], new_topic=NewTopic(name="Account access", description="Login and password help.")
    )
    # Appended messages do not invalidate the reviewed snapshot or trigger another paid call.
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content)
        VALUES (:id || '-continued',:id,'user',2,'Thank you')""",
        id=identity,
    )
    # An unchanged settings save must not discard a paid result or postpone the schedule.
    schedule = await sql("SELECT next_run_at FROM scheduled_jobs WHERE job_type='conversation_topics'")
    await store.save_settings(TopicSettings(enabled=True))
    assert await sql("SELECT next_run_at FROM scheduled_jobs WHERE job_type='conversation_topics'") == schedule
    await store.apply_result(identity, token, result, rows, revision)
    await store.apply_result(identity, token, result, rows, revision)
    assert await store.claim(identity) is None
    assert identity not in await store.candidates(10)
    topics = (await store.assignments([identity]))[identity]
    assert [t.name for t in topics] == ["Account access"]
    await store.save_topic(
        TopicWrite(name=topics[0].name, description=topics[0].description, active=False), topics[0].id
    )
    assert (await store.assignments([identity]))[identity][0].active is False
    assert await store.claim(identity) is None
    await sql("DELETE FROM conversations WHERE id=:id", id=identity)
    assert not await sql("SELECT * FROM conversation_topic_progress WHERE conversation_id=:id", id=identity)
    assert not await store.assignments([identity])


@pytest.mark.parametrize("change", ["source", "catalog"])
async def test_concurrent_edit_rejects_atomic_application(topic_conversation, change):
    token, rows, revision = await prepared(topic_conversation)
    if change == "source":
        await sql("UPDATE conversation_parts SET content='edited' WHERE id=:id || '-user'", id=topic_conversation)
    else:
        await store.save_topic(TopicWrite(name="Support", description="Support requests"))
    with pytest.raises(ValueError, match="changed"):
        await store.apply_result(
            topic_conversation,
            token,
            Classification(existing_topic_ids=[], new_topic=NewTopic(name="Login", description="Login requests")),
            rows,
            revision,
        )
    assert not await store.assignments([topic_conversation])
    assert await store.claim(topic_conversation) is None


async def test_run_lease_and_due_retry_fence(topic_conversation):
    claims = await asyncio.gather(*(store.begin_run() for _ in range(8)))
    assert sum(claim is not None for claim in claims) == 1
    token = await store.claim(topic_conversation)
    await store.finish(topic_conversation, token, "retry", "pre-dispatch failure")
    assert await store.claim(topic_conversation) is None
    await sql(
        "UPDATE conversation_topic_progress SET retry_not_before=now()-interval '1 second' WHERE conversation_id=:id",
        id=topic_conversation,
    )
    replacement = await store.claim(topic_conversation)
    assert replacement and replacement != token
    await store.finish(topic_conversation, token, "failed")
    assert (
        await sql("SELECT status FROM conversation_topic_progress WHERE conversation_id=:id", id=topic_conversation)
    )[0]["status"] == "claimed"
    await store.finish(topic_conversation, replacement, "retry")
    await sql(
        "UPDATE conversation_topic_progress SET failure_streak=8,retry_not_before=now()-interval '1 day' "
        "WHERE conversation_id=:id",
        id=topic_conversation,
    )
    assert await store.claim(topic_conversation) is None


@pytest.mark.parametrize("dispatched", [False, True])
async def test_provider_failure_retries_only_when_no_dispatch(topic_conversation, monkeypatch, dispatched):
    monkeypatch.setattr(runner, "get_model_context_window", lambda _: 64000)
    monkeypatch.setattr(runner, "count_local_tokens", lambda **_: 20)

    async def provider(**kwargs):
        if dispatched:
            kwargs["_on_provider_dispatch"]()
        raise TimeoutError("provider timeout")

    service = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=provider))
    outcome = await runner.classify_one(
        topic_conversation, "test", SimpleNamespace(model="openai/gpt-5.4-mini"), service
    )
    assert outcome == ("uncertain" if dispatched else "retry")
    await sql(
        "UPDATE conversation_topic_progress SET retry_not_before=now()-interval '1 day' WHERE conversation_id=:id",
        id=topic_conversation,
    )
    assert (await store.claim(topic_conversation) is None) is dispatched
    assert service.create_chat_completion.await_count == 1


async def test_first_model_topic_is_available_to_next_conversation(topic_conversation, monkeypatch):
    monkeypatch.setattr(runner, "get_model_context_window", lambda _: 64000)
    monkeypatch.setattr(runner, "count_local_tokens", lambda **_: 20)

    async def provider(**kwargs):
        kwargs["_on_provider_dispatch"]()
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"existing_topic_ids":[],"new_topic":{"name":"Login","description":"Account access help"}}'
                        )
                    )
                )
            ]
        )

    service = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=provider))
    assert (
        await runner.classify_one(topic_conversation, "test", SimpleNamespace(model="openai/gpt-5.4-mini"), service)
        == "succeeded"
    )
    assert (
        await runner.classify_one(topic_conversation, "test", SimpleNamespace(model="openai/gpt-5.4-mini"), service)
        == "deferred"
    )
    settings, topics, _ = await store.catalog()
    assert [t.name for t in topics] == ["Login", "Other"]
    assert service.create_chat_completion.await_count == 1
    assert (await sql("SELECT count(*) AS count FROM conversation_topic_progress WHERE status='succeeded'"))[0][
        "count"
    ] == 1


@pytest.mark.parametrize(
    "change",
    [
        "last_message_at=now()",
        "archived_at=now()",
        "scope_partition_key='automation:test'",
        "origin_type='system_chat'",
    ],
)
async def test_selection_and_claim_reject_ineligible_conversations(topic_conversation, change):
    await sql(f"UPDATE conversations SET {change} WHERE id=:id", id=topic_conversation)
    assert topic_conversation not in await store.candidates(10)
    assert await store.claim(topic_conversation) is None


async def test_oversized_input_is_terminal_without_provider_call(topic_conversation, monkeypatch):
    monkeypatch.setattr(runner, "get_model_context_window", lambda _: 64000)
    monkeypatch.setattr(runner, "count_local_tokens", lambda **_: 40000)
    service = SimpleNamespace(create_chat_completion=AsyncMock())
    assert (
        await runner.classify_one(topic_conversation, "test", SimpleNamespace(model="openai/gpt-5.4-mini"), service)
        == "too_large"
    )
    service.create_chat_completion.assert_not_awaited()
    assert await store.claim(topic_conversation) is None


async def test_disable_stops_scheduler_and_preserves_completion_gate(topic_conversation, processing_tenant):
    assert await store.begin_run()
    await store.save_settings(TopicSettings(enabled=False))
    assert not await store.begin_run()
    assert not (await sql("SELECT active FROM scheduled_jobs WHERE job_type='conversation_topics'"))[0]["active"]
    await store.save_settings(TopicSettings(enabled=True))
    assert not await store.begin_run()
    assert (await sql("SELECT schedule FROM scheduled_jobs WHERE job_type='conversation_topics'"))[0][
        "schedule"
    ] == "*/5 * * * *"


@pytest.mark.parametrize("refusal", [runner.BudgetLimitReached, runner.RunBudgetReached])
async def test_budget_deferral_does_not_exhaust_conversation_retries(topic_conversation, monkeypatch, refusal):
    monkeypatch.setattr(runner, "get_model_context_window", lambda _: 64000)
    monkeypatch.setattr(runner, "count_local_tokens", lambda **_: 20)
    await sql(
        "INSERT INTO conversation_topic_progress(conversation_id,status,claim_token,failure_streak,retry_not_before) "
        "VALUES (:id,'retry',gen_random_uuid(),7,now()-interval '1 day')",
        id=topic_conversation,
    )
    service = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=refusal()))
    assert (
        await runner.classify_one(topic_conversation, "test", SimpleNamespace(model="openai/gpt-5.4-mini"), service)
        == "budget_deferred"
    )
    row = (
        await sql(
            "SELECT status,failure_streak FROM conversation_topic_progress WHERE conversation_id=:id",
            id=topic_conversation,
        )
    )[0]
    assert dict(row) == {"status": "retry", "failure_streak": 7}


@pytest.mark.parametrize("time_slice", [False, True])
async def test_replicas_drain_all_batches_and_each_call_sees_committed_topics(
    topic_conversation, processing_tenant, monkeypatch, time_slice
):
    import json

    await sql(
        """INSERT INTO conversations(id,owner_user_id,last_message_at,next_conversation_part_seq, origin_type)
        SELECT :id || '-more-' || i,:user,now()-interval '30 days',1, 'user_chat' FROM generate_series(1,11) i""",
        id=topic_conversation,
        user=canonical_test_user_id(topic_conversation),
    )
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content)
        SELECT :id || '-more-part-' || i,:id || '-more-' || i,'user',0,'Help me log in' FROM generate_series(1,11) i""",
        id=topic_conversation,
    )
    monkeypatch.setattr(runner, "get_model_context_window", lambda _: 64000)
    monkeypatch.setattr(runner, "count_local_tokens", lambda **_: 20)
    calls = []

    async def provider(**kwargs):
        kwargs["_on_provider_dispatch"]()
        props = kwargs["response_format"]["json_schema"]["schema"]["properties"]
        selection = props["existing_topic_ids"]
        ids = selection["items"].get("enum", [])
        calls.append(ids)
        if len(calls) == 1:
            assert ids == []
            assert selection["maxItems"] == 0
            result = {
                "existing_topic_ids": [],
                "new_topic": {"name": "Login", "description": "Signing in and passwords"},
            }
        else:
            assert len(ids) == 1 and "other" not in ids
            assert "Login — Signing in and passwords" in props["existing_topic_ids"]["description"]
            result = {"existing_topic_ids": ids, "new_topic": None}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(result)))])

    service = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=provider))
    helper = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini")))
    monkeypatch.setattr(runner, "get_tenant_llm_service", lambda: helper)
    monkeypatch.setattr(runner.ServiceRegistry, "get", lambda *_: service)
    if time_slice:
        monkeypatch.setattr(
            runner, "time", SimpleNamespace(monotonic=lambda: runner.RUN_SECONDS if len(calls) >= 10 else 0)
        )
        assert (await runner.run(processing_tenant, {}))["succeeded"] == 10
        assert (await store.processing_status()).cycle_pending is True
        assert len(await store.candidates(10)) == 2
        monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: 0))
        assert (await runner.run(processing_tenant, {}))["succeeded"] == 2
        assert (await store.processing_status()).cycle_pending is False
        assert helper.resolve_helper_model.await_count == 2
    else:
        outcomes = await asyncio.gather(*(runner.run(processing_tenant, {}) for _ in range(3)))
        assert sum(r.get("succeeded", 0) for r in outcomes) == 12
        helper.resolve_helper_model.assert_awaited_once()
    assert len(calls) == 12
    assert await store.candidates(10) == []


async def test_run_deadline_cancels_stalled_preflight_without_dispatch(
    topic_conversation, processing_tenant, monkeypatch
):
    async def stalled(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, "RUN_SECONDS", 0.1)
    monkeypatch.setattr(runner, "get_tenant_llm_service", lambda: SimpleNamespace(resolve_helper_model=stalled))
    service = SimpleNamespace(create_chat_completion=AsyncMock())
    monkeypatch.setattr(runner.ServiceRegistry, "get", lambda *_: service)
    with pytest.raises(TimeoutError):
        await runner.run(processing_tenant, {})
    service.create_chat_completion.assert_not_awaited()
    assert (await sql("SELECT last_error FROM conversation_topic_settings"))[0][
        "last_error"
    ] == "Conversation tagging run reached its time limit."
    assert await store.claim(topic_conversation) is not None


async def test_topic_filter_matches_count_pagination_and_archived_assignments(topic_conversation):
    from agentflow_core.conversation_management.conversation_service import ConversationService

    await store.save_topic(TopicWrite(name="Archived topic", description="Historical support", active=False))
    topic = (await sql("SELECT id FROM conversation_topics WHERE name='Archived topic'"))[0]["id"]
    # Multiple labels must never duplicate a conversation or inflate the count.
    await sql(
        "INSERT INTO conversation_topic_assignments(conversation_id,topic_id) VALUES (:id,:topic),(:id,'other')",
        id=topic_conversation,
        topic=topic,
    )
    rows = await ConversationService.list_conversations(topic_id=topic, limit=1)
    assert [row.id for row in rows] == [topic_conversation]
    assert await ConversationService.count_conversations(topic_id=topic) == 1
    assert await ConversationService.list_conversations(topic_id="missing-topic") == []
    assert await ConversationService.count_conversations(topic_id="missing-topic") == 0


async def test_color_edit_preserves_inflight_classification_and_completed_progress(topic_conversation):
    await store.save_topic(TopicWrite(name="Support", description="Product help", color="#7E57C2"))
    _, catalog, _ = await store.catalog()
    topic = next(t for t in catalog if t.name == "Support")
    token, rows, revision = await prepared(topic_conversation)
    await store.save_topic(TopicWrite(name=topic.name, description=topic.description, color="#0A8043"), topic.id)
    assert (await store.catalog())[2] == revision
    await store.apply_result(
        topic_conversation, token, Classification(existing_topic_ids=[topic.id], new_topic=None), rows, revision
    )
    assigned = (await store.assignments([topic_conversation]))[topic_conversation]
    assert [(t.id, t.color) for t in assigned] == [(topic.id, "#0A8043")]
    await store.save_topic(TopicWrite(name=topic.name, description=topic.description, color="#EF6C00"), topic.id)
    assert await store.claim(topic_conversation) is None
    assert (await store.assignments([topic_conversation]))[topic_conversation][0].color == "#EF6C00"


async def test_haiku_preflight_preserves_unpaid_conversation(topic_conversation, processing_tenant, monkeypatch):
    """A supported helper must fit the output cap before financial admission."""
    from agentflow_core.llm.helper_models import AgentFlowLLMHelper
    from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
    from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

    name = "anthropic/claude-haiku-4-5-20251001"
    helpers = helper_assignments("openai/gpt-5.4-mini")
    helpers["conversation_topics"] = name
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"anthropic"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({name}),
    )
    model = TenantLLMService.helper_model_for_policy(policy, helpers, AgentFlowLLMHelper.CONVERSATION_TOPICS)
    assert model is not None
    monkeypatch.setattr(
        "agentflow_core.llm.billing.usage_recording.require_provider_execution_accounting", lambda **_: None
    )
    admission = AsyncMock(side_effect=runner.BudgetLimitReached())
    monkeypatch.setattr(model_dispatch, "resolve_tenant_litellm_credentials", admission)
    provider = AsyncMock()
    monkeypatch.setattr(litellm_transport.litellm, "acompletion", provider)
    service = llm.LiteLLMService.__new__(llm.LiteLLMService)
    service.default_model = name
    service.request_timeout = 45

    assert await runner.classify_one(topic_conversation, processing_tenant, model, service) == "budget_deferred"
    admission.assert_awaited_once()
    provider.assert_not_awaited()
    row = (
        await sql(
            "SELECT status,failure_streak FROM conversation_topic_progress WHERE conversation_id=:id",
            id=topic_conversation,
        )
    )[0]
    assert dict(row) == {"status": "retry", "failure_streak": 0}


@pytest.mark.parametrize("interruption", ["cancel", "error"])
async def test_interrupted_claim_acquisition_releases_only_unpaid_claim(topic_conversation, monkeypatch, interruption):
    from contextlib import asynccontextmanager

    real_scope = store.tenant_session_scope
    committed = asyncio.Event()
    release_commit = asyncio.Event()
    session_count = 0

    @asynccontextmanager
    async def interrupted_sessions(session_arg):
        nonlocal session_count
        session_count += 1
        async with real_scope(session_arg) as session:
            if session_count == 1:
                real_commit = session.commit

                async def interrupted_commit():
                    await real_commit()
                    committed.set()
                    if interruption == "cancel":
                        await release_commit.wait()
                    else:
                        raise RuntimeError("after commit")

                session.commit = interrupted_commit
            yield session

    monkeypatch.setattr(store, "tenant_session_scope", interrupted_sessions)
    provider = AsyncMock()
    task = asyncio.create_task(
        runner.classify_one(
            topic_conversation,
            "test",
            SimpleNamespace(model="openai/gpt-5.4-mini"),
            SimpleNamespace(create_chat_completion=provider),
        )
    )
    await committed.wait()
    if interruption == "cancel":
        task.cancel()
        release_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="after commit"):
            await task
    provider.assert_not_awaited()
    row = (
        await sql(
            "SELECT status,failure_streak FROM conversation_topic_progress WHERE conversation_id=:id",
            id=topic_conversation,
        )
    )[0]
    assert dict(row) == {"status": "retry", "failure_streak": 0}
    await sql(
        "UPDATE conversation_topic_progress SET retry_not_before=now()-interval '1 second' WHERE conversation_id=:id",
        id=topic_conversation,
    )
    assert topic_conversation in await store.candidates(10)
    assert await store.claim(topic_conversation) is not None


@pytest.mark.parametrize("enabled", [False, True])
async def test_topic_schedule_is_owned_by_settings(topic_conversation, processing_tenant, enabled):
    from agentflow_core.workers.scheduled_job_service import (
        UnknownScheduledJobTypeError,
        activate_scheduled_job,
        find_catalog_drift,
    )

    await store.save_settings(TopicSettings(enabled=enabled))
    assert all(item["job_type"] != "conversation_topics" for item in await find_catalog_drift(processing_tenant))
    before = await sql("SELECT schedule,active,next_run_at FROM scheduled_jobs WHERE job_type='conversation_topics'")
    with pytest.raises(UnknownScheduledJobTypeError):
        await activate_scheduled_job("conversation_topics")
    assert (
        await sql("SELECT schedule,active,next_run_at FROM scheduled_jobs WHERE job_type='conversation_topics'")
        == before
    )
    assert before[0]["schedule"] == "*/5 * * * *"
    assert before[0]["active"] is enabled


async def test_incompatible_reasoning_blocks_run_before_claiming(topic_conversation, processing_tenant, monkeypatch):
    from dataclasses import replace

    from agentflow_core.llm.model_registry import get_model_spec

    name = "anthropic/claude-haiku-4-5-20251001"
    spec = get_model_spec(name)
    assert spec is not None and spec.reasoning is not None
    incompatible = replace(spec, reasoning=replace(spec.reasoning, supports_disabled=False))
    monkeypatch.setattr(runner, "get_model_spec", lambda _: incompatible)
    helper = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model=name)))
    monkeypatch.setattr(runner, "get_tenant_llm_service", lambda: helper)
    with pytest.raises(runner.ReasoningNotSupportedError):
        await runner.run(processing_tenant, {})
    assert not await sql("SELECT * FROM conversation_topic_progress WHERE conversation_id=:id", id=topic_conversation)
    assert (await sql("SELECT last_error FROM conversation_topic_settings"))[0]["last_error"]


async def test_reasoning_drift_stops_run_without_terminalizing_backlog(
    topic_conversation, processing_tenant, monkeypatch
):
    provider = AsyncMock(side_effect=runner.ReasoningNotSupportedError("Model configuration changed"))
    helper = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini")))
    monkeypatch.setattr(runner, "get_tenant_llm_service", lambda: helper)
    monkeypatch.setattr(runner.ServiceRegistry, "get", lambda *_: SimpleNamespace(create_chat_completion=provider))
    with pytest.raises(runner.ReasoningNotSupportedError, match="Model configuration changed"):
        await runner.run(processing_tenant, {})
    provider.assert_awaited_once()
    row = (
        await sql(
            "SELECT status,failure_streak FROM conversation_topic_progress WHERE conversation_id=:id",
            id=topic_conversation,
        )
    )[0]
    assert dict(row) == {"status": "retry", "failure_streak": 0}
    assert (await sql("SELECT last_error FROM conversation_topic_settings"))[0][
        "last_error"
    ] == "Model configuration changed"


async def test_reserved_other_explains_create_versus_edit(topic_conversation):
    with pytest.raises(ValueError, match="reserved topic name"):
        await store.save_topic(TopicWrite(name="Other", description="Anything else"))
    with pytest.raises(ValueError, match="cannot be edited"):
        await store.save_topic(TopicWrite(name="Renamed", description="Anything else"), "other")


async def test_forward_window_excludes_history_but_accepts_new_activity(topic_conversation):
    old = topic_conversation + "-more-old"
    await sql(
        """INSERT INTO conversations(id,owner_user_id,last_message_at, origin_type)
        SELECT :old, owner_user_id, now()-interval '90 days', 'user_chat' FROM conversations WHERE id=:id""",
        old=old,
        id=topic_conversation,
    )
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content)
        VALUES (:old || '-user',:old,'user',0,'Help me log in')""",
        old=old,
    )
    assert old not in await store.candidates(10)
    assert await store.claim(old) is None
    assert topic_conversation in await store.candidates(10)
    await sql("UPDATE conversations SET last_message_at=now()-interval '2 days' WHERE id=:id", id=old)
    assert old in await store.candidates(10)
    assert await store.claim(old) is not None


async def test_expired_slice_recovers_cycle_and_fences_old_completion(topic_conversation):
    first = await store.begin_run()
    assert first is not None
    assert await store.begin_run() is None
    await sql("UPDATE conversation_topic_settings SET run_expires_at=now()-interval '1 second'")
    second = await store.begin_run()
    assert second is not None and second.token != first.token
    assert second.cutoff == first.cutoff
    await store.end_run(first, {"succeeded": 999})
    assert await store.begin_run() is None
    await store.end_run(second, {"succeeded": 0}, pending=True)
    scheduled = (
        await sql("""SELECT next_run_at <= now()+interval '61 seconds' AS soon
        FROM scheduled_jobs WHERE job_type='conversation_topics'""")
    )[0]
    assert scheduled["soon"] is True
    third = await store.begin_run()
    assert third is not None and third.cutoff == second.cutoff
    await store.end_run(third, {})
    status = await store.processing_status()
    assert status.cycle_pending is False and status.run_expires_at is None
    assert status.last_result == {}


async def test_forward_migration_preserves_assignments_and_disables_unsafe_rollback(
    topic_conversation, processing_tenant
):

    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    from agentflow_core.database.tenant_provisioning import TenantProvisioner

    token, rows, revision = await prepared(topic_conversation)
    await store.apply_result(
        topic_conversation,
        token,
        Classification(existing_topic_ids=[], new_topic=NewTopic(name="Login", description="Login requests")),
        rows,
        revision,
    )
    database_url = (
        TenantProvisioner()
        ._build_connection_url(processing_tenant, drivername="postgresql+psycopg")
        .render_as_string(hide_password=False)
    )
    migration = importlib.import_module("agentflow_core.migrations.versions.0323_topic_collection_cycles")

    def apply(operation):
        engine = create_engine(database_url)
        try:
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                operation()
        finally:
            engine.dispose()

    await asyncio.to_thread(apply, migration.downgrade)
    assert (await sql("SELECT enabled FROM conversation_topic_settings"))[0]["enabled"] is False
    assert (await sql("SELECT active FROM scheduled_jobs WHERE job_type='conversation_topics'"))[0]["active"] is False
    before = (await sql("SELECT now() AS time"))[0]["time"]
    await asyncio.to_thread(apply, migration.upgrade)
    state = await store.processing_status()
    assert state.activity_start_at >= before
    assert state.status_counts == {"succeeded": 1}
    assert [topic.name for topic in (await store.assignments([topic_conversation]))[topic_conversation]] == ["Login"]
    await store.save_settings(TopicSettings(enabled=True))
    assert (await store.processing_status()).activity_start_at == state.activity_start_at
    assert await store.candidates(10) == []
