"""Titles change durably at human-message thresholds, without overwriting names or racing newer work."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, text

from agentflow_core.agents.conversation_title_service import ConversationTitleService
from agentflow_core.app import agent_start_service as execution
from agentflow_core.app.conversations import conversation_title_generation as jobs
from agentflow_core.app.endpoints import conversation_streams, conversations
from agentflow_core.app.endpoints.chat_preparation import ChatRunPreparation
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import conversation_title_store as store
from agentflow_core.database.connection import (
    close_database,
    get_async_session,
    get_current_tenant,
    get_database,
    tenant_context,
)
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.execution.runtime_context import RuntimeContext
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.settings import user_settings_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def sql(statement: str, **params):
    async with get_async_session() as session:
        result = await session.execute(text(statement), params)
        rows = result.mappings().all() if result.returns_rows else []
        await session.commit()
        return rows


@pytest.fixture
async def title_chat(requires_database, monkeypatch):
    await close_database()
    user = canonical_test_user_id(uuid4().hex)
    conversation = await ConversationService.create_conversation(owner_user_id=user)
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Quarterly sales review"))])
    llm = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion))
    service = ConversationTitleService(llm)
    monkeypatch.setattr(jobs, "title_service", service)
    monkeypatch.setattr(
        "agentflow_core.agents.conversation_title_service.get_tenant_llm_service",
        lambda: SimpleNamespace(
            resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini"))
        ),
    )
    principal = authenticated_principal_fixture(user_id=user, tenant_name=get_current_tenant())
    app = FastAPI()
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    app.include_router(conversations.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield conversation.id, service, llm, client
        finally:
            await sql("DELETE FROM conversations WHERE id=:id", id=conversation.id)
            await close_database()


async def user_message(identity: str, seq: int, content: str = "Plan the hiring pipeline", **flags):
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,seq,part_type,content,enrichment_data)
        VALUES (:part,:id,:seq,'user',:content,CAST(:flags AS jsonb))""",
        part=uuid4().hex,
        id=identity,
        seq=seq,
        content=content,
        flags=json.dumps(flags),
    )


async def initialized(title_chat):
    identity, service, llm, client = title_chat
    await user_message(identity, 0, "Review quarterly sales")
    await jobs.generate_title_background(identity, "Review quarterly sales", user_seq=0, budget_context=None)
    assert (await store.read_state(identity)) == ("Quarterly sales review", store.TitleState(last_user_seq=0))
    llm.create_chat_completion.return_value.choices[0].message.content = "Engineering hiring pipeline"
    return identity, service, llm, client


async def test_refresh_counts_human_messages_and_retries_a_missed_threshold(title_chat, monkeypatch):
    identity, service, llm, _ = await initialized(title_chat)
    await user_message(identity, 10)
    await user_message(identity, 20, automated=True)
    await user_message(identity, 22, regenerated=True)
    await user_message(identity, 23)
    await sql("UPDATE conversation_parts SET replaced_at=now() WHERE conversation_id=:id AND seq=23", id=identity)
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,seq,part_type,content)
        VALUES (:part,:id,21,'agent_text','Assistant response')""",
        part=uuid4().hex,
        id=identity,
    )
    await user_message(identity, 30)
    await jobs.refresh_title_background(identity, user_seq=30, interval=3, budget_context=None)
    assert (await store.read_state(identity))[0] == "Quarterly sales review"
    assert llm.create_chat_completion.await_count == 1
    await user_message(identity, 40)
    await user_message(identity, 50, "")
    # Four human messages since the title, not an exact multiple of three.
    tasks = []

    def start_job(coro, **_kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(execution, "fire_and_forget", start_job)
    prepared = ChatRunPreparation(
        agent_input="Plan the hiring pipeline",
        capability_query="Plan the hiring pipeline",
        request_context=RuntimeContext(memory_enabled=True),
        conversation_history=[],
        should_auto_title=True,
        schedule_memory=False,
        initial_seq=51,
        seq_block_end=51 + 65535,
        user_seq=50,
    )
    execution._schedule_auto_title_if_needed(
        prepared,
        conversation=await ConversationService.get_conversation(identity),
        user_settings=user_settings_fixture({"general": {"titleRegenerationInterval": 3}}),
    )
    await asyncio.gather(*tasks)
    assert await service.get_title(identity) == "Engineering hiring pipeline"
    assert (await store.read_state(identity))[1].last_user_seq == 50
    assert llm.create_chat_completion.await_count == 2
    assert "Plan the hiring pipeline" in llm.create_chat_completion.await_args.kwargs["messages"][1]["content"]
    await jobs.refresh_title_background(identity, user_seq=50, interval=3, budget_context=None)
    assert llm.create_chat_completion.await_count == 2


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('"Spring yoga promotion ideas"', "Spring yoga promotion ideas"),
        ("“Spring yoga promotion ideas”", "Spring yoga promotion ideas"),
        ('Spring "yoga" promotion ideas', 'Spring "yoga" promotion ideas'),
        ('"Spring yoga promotion ideas', '"Spring yoga promotion ideas'),
    ],
)
async def test_generated_title_quotes_roundtrip_through_database_and_http(title_chat, content, expected):
    identity, service, llm, client = await initialized(title_chat)
    llm.create_chat_completion.return_value.choices[0].message.content = content
    assert await service.generate_title("Plan spring promotions", identity, force=True) == expected
    assert (await store.read_state(identity))[0] == expected
    response = await client.get(f"/conversations/{identity}")
    assert response.status_code == 200
    assert response.json()["title"] == expected


async def test_title_reads_see_renames_from_another_server(title_chat):
    identity, _, _, client = await initialized(title_chat)
    observer = ConversationTitleService()
    assert await observer.get_title(identity) == "Quarterly sales review"
    response = await client.patch(f"/conversations/{identity}", json={"title": "My saved name"})
    assert response.status_code == 200
    assert response.json()["title"] == "My saved name"
    assert await observer.get_title(identity) == "My saved name"
    assert (await store.read_state(identity))[1].mode == "manual"


async def test_manual_title_and_metadata_write_are_both_persisted(title_chat):
    identity, _, _, _ = title_chat
    db = await get_database()
    updates = {"title": "My saved name", "metadata": {"category": "planning"}}
    updated = await ConversationStore(db).update_conversation(identity, updates)
    assert updates == {"title": "My saved name", "metadata": {"category": "planning"}}
    assert updated.title == "My saved name"
    assert updated.metadata == {
        "category": "planning",
        store.TITLE_STATE_KEY: store.TitleState(mode="manual").model_dump(),
    }
    saved = await ConversationService.get_conversation(identity)
    assert (saved.title, saved.metadata) == (updated.title, updated.metadata)


async def test_concurrent_forced_titles_from_one_seed_share_one_provider_call_and_persist(title_chat):
    identity, service, llm, _ = await initialized(title_chat)
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(**_kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Shared generated title"))])

    llm.create_chat_completion.side_effect = complete
    first = asyncio.create_task(service.generate_title("Plan hiring", identity, force=True))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = asyncio.create_task(service.generate_title("Plan hiring", identity, force=True))
    await asyncio.sleep(0)  # the second request joins the in-flight generation before it finishes
    release.set()
    assert await asyncio.gather(first, second) == ["Shared generated title"] * 2
    assert llm.create_chat_completion.await_count == 2  # initial title plus the shared refresh
    assert (await store.read_state(identity))[0] == "Shared generated title"


async def test_creation_preserves_reusable_caller_metadata(title_chat):
    identity, _, _, _ = title_chat
    owner = (await ConversationService.get_conversation(identity)).owner_user_id
    metadata = {"surface": "chat"}
    created = []
    try:
        for _ in range(2):
            conversation = await ConversationService.create_conversation(owner_user_id=owner, metadata=metadata)
            created.append(conversation.id)
            assert conversation.metadata[store.TITLE_STATE_KEY] == store.TitleState().model_dump()
        assert metadata == {"surface": "chat"}
    finally:
        for conversation_id in created:
            await sql("DELETE FROM conversations WHERE id=:id", id=conversation_id)


async def test_disabled_title_helper_uses_initial_seed_but_preserves_title_on_refresh(title_chat, monkeypatch):
    identity, _, llm, client = title_chat
    monkeypatch.setattr(
        "agentflow_core.agents.conversation_title_service.get_tenant_llm_service",
        lambda: SimpleNamespace(resolve_helper_model=AsyncMock(return_value=None)),
    )
    await jobs.generate_title_background(
        identity, "Summarize the renewal blockers and next steps", user_seq=0, budget_context=None
    )
    response = await client.get(f"/conversations/{identity}")
    assert response.status_code == 200
    assert response.json()["title"] == "Summarize the renewal blockers and next steps"
    await user_message(identity, 10, "A completely different topic")
    await jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None)
    assert await store.read_state(identity) == (
        "Summarize the renewal blockers and next steps",
        store.TitleState(last_user_seq=0),
    )
    llm.create_chat_completion.assert_not_awaited()


async def test_generation_of_the_same_chat_id_is_isolated_between_tenant_databases(
    title_chat, disposable_processing_tenant
):
    identity, service, llm, _ = title_chat
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(**kwargs):
        if "First tenant" in kwargs["messages"][1]["content"]:
            started.set()
            await release.wait()
            title = "First tenant title"
        else:
            title = "Second tenant title"
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=title))])

    llm.create_chat_completion.side_effect = complete
    first = asyncio.create_task(service.generate_title("First tenant", identity))
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        async with tenant_context(disposable_processing_tenant):
            await sql(
                """INSERT INTO conversations(id,title,extra_metadata, origin_type)
                VALUES (:id,:title,CAST(:metadata AS jsonb), 'user_chat')""",
                id=identity,
                title=store.DEFAULT_TITLE,
                metadata=json.dumps({store.TITLE_STATE_KEY: store.TitleState().model_dump()}),
            )
            assert await asyncio.wait_for(service.generate_title("Second tenant", identity), timeout=5) == (
                "Second tenant title"
            )
            assert await service.get_title(identity) == "Second tenant title"
    finally:
        release.set()
        await first
        async with tenant_context(disposable_processing_tenant):
            await sql("DELETE FROM conversations WHERE id=:id", id=identity)
    assert await service.get_title(identity) == "First tenant title"


@pytest.mark.parametrize("saved_title", [None, "My saved name", "New Conversation"])
async def test_legacy_and_manually_renamed_titles_are_preserved(title_chat, saved_title):
    identity, service, llm, client = await initialized(title_chat)
    if saved_title is None:
        await sql("UPDATE conversations SET extra_metadata=extra_metadata-'title_generation' WHERE id=:id", id=identity)
    else:
        response = await client.patch(f"/conversations/{identity}", json={"title": saved_title})
        assert response.status_code == 200
    await user_message(identity, 10)
    await jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None)
    await jobs.generate_title_background(identity, "Another topic", user_seq=10, budget_context=None)
    assert (await store.read_state(identity))[0] == ("Quarterly sales review" if saved_title is None else saved_title)
    assert llm.create_chat_completion.await_count == 1


async def test_initial_title_uses_two_checkouts_and_releases_sql_before_provider(title_chat):
    identity, _, llm, _ = title_chat
    db = await get_database()
    assert db.engine is not None
    engine = db.engine.sync_engine
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    async def complete(**_kwargs):
        assert engine.pool.checkedout() == 0
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Quarterly sales review"))])

    llm.create_chat_completion.side_effect = complete
    event.listen(engine, "checkout", checkout)
    try:
        await jobs.generate_title_background(identity, "Review quarterly sales", user_seq=0, budget_context=None)
    finally:
        event.remove(engine, "checkout", checkout)
    assert len(checkouts) == 2
    assert await store.read_state(identity) == ("Quarterly sales review", store.TitleState(last_user_seq=0))


async def test_manual_rename_wins_over_inflight_refresh(title_chat):
    identity, service, llm, client = await initialized(title_chat)
    await user_message(identity, 10)
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(**_kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Late automatic title"))])

    llm.create_chat_completion.side_effect = complete
    refresh = asyncio.create_task(jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None))
    await asyncio.wait_for(started.wait(), timeout=5)
    response = await client.patch(f"/conversations/{identity}", json={"title": "My saved name"})
    release.set()
    await refresh
    assert response.status_code == 200
    assert await service.get_title(identity) == "My saved name"
    assert (await store.read_state(identity))[1].mode == "manual"


@pytest.mark.parametrize("failure", ["provider_error", "empty_choices", "empty_title"])
async def test_failed_refresh_keeps_checkpoint_and_next_send_retries(title_chat, failure):
    identity, service, llm, _ = await initialized(title_chat)
    await user_message(identity, 10)
    completion = llm.create_chat_completion.return_value
    if failure == "provider_error":
        llm.create_chat_completion.side_effect = RuntimeError("Provider temporarily unavailable")
    elif failure == "empty_choices":
        llm.create_chat_completion.return_value = SimpleNamespace(choices=[])
    else:
        llm.create_chat_completion.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=" "))]
        )
    await jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None)
    assert await store.read_state(identity) == ("Quarterly sales review", store.TitleState(last_user_seq=0))
    llm.create_chat_completion.side_effect = None
    llm.create_chat_completion.return_value = completion
    await user_message(identity, 20)
    await jobs.refresh_title_background(identity, user_seq=20, interval=1, budget_context=None)
    assert await service.get_title(identity) == "Engineering hiring pipeline"
    assert (await store.read_state(identity))[1].last_user_seq == 20


async def test_stale_refresh_cannot_replace_a_newer_checkpoint(title_chat):
    identity, _, _, _ = await initialized(title_chat)
    assert await store.write_generated_title(identity, "Newest topic", user_seq=20)
    assert not await store.write_generated_title(identity, "Stale topic", user_seq=10)
    assert await store.read_state(identity) == ("Newest topic", store.TitleState(last_user_seq=20))


async def test_pending_refresh_keeps_idle_http_stream_open_until_title_published(title_chat, monkeypatch):
    identity, _, llm, client = await initialized(title_chat)
    await user_message(identity, 10)
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(**_kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="New topic after reply"))])

    llm.create_chat_completion.side_effect = complete
    refresh = asyncio.create_task(jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None))
    await asyncio.wait_for(started.wait(), timeout=5)
    snapshot_ready = asyncio.Event()
    open_stream = conversation_streams.open_conversation_stream

    async def observe_snapshot(*args, **kwargs):
        # The stream builds its first snapshot before it returns.
        stream = await open_stream(*args, **kwargs)
        snapshot_ready.set()
        return stream

    monkeypatch.setattr(conversation_streams, "open_conversation_stream", observe_snapshot)
    stream_request = asyncio.create_task(client.get(f"/conversations/{identity}/stream?poll_interval=0.2"))
    await asyncio.wait_for(snapshot_ready.wait(), timeout=5)
    release.set()
    await refresh
    response = await asyncio.wait_for(stream_request, timeout=5)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    first = events[0]
    assert first["content"]["is_active"] is False
    assert first["content"]["conversation"]["title"] == "Quarterly sales review"
    assert events[1]["content"]["delta"]["conversation"]["title"] == "New topic after reply"
    assert events[-1]["type"] == "conversation_stream_complete"


async def test_refresh_claim_is_exclusive_and_expired_worker_cannot_publish(title_chat):
    identity, _, _, _ = await initialized(title_chat)
    first, second = await asyncio.gather(
        store.claim_refresh(identity, after_seq=0), store.claim_refresh(identity, after_seq=0)
    )
    tokens = [token for token in (first, second) if token is not None]
    assert len(tokens) == 1
    await sql(
        """UPDATE conversations SET extra_metadata=jsonb_set(extra_metadata,
        '{title_generation,pending_until}','0') WHERE id=:id""",
        id=identity,
    )
    replacement = await store.claim_refresh(identity, after_seq=0)
    assert replacement is not None
    assert not await store.write_generated_title(identity, "Expired worker", user_seq=10, claim_token=tokens[0])
    assert await store.write_generated_title(identity, "Current worker", user_seq=10, claim_token=replacement)
    assert (await store.read_state(identity))[0] == "Current worker"


async def test_replacement_refresh_does_not_join_an_expired_owners_generation(title_chat, monkeypatch):
    identity, _, llm, _ = await initialized(title_chat)
    await user_message(identity, 10)
    started, replacement_claimed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def complete(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            title = "Expired worker title"
        else:
            title = "Current worker title"
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=title))])

    llm.create_chat_completion.side_effect = complete
    first = asyncio.create_task(jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None))
    await asyncio.wait_for(started.wait(), timeout=5)
    await sql(
        "UPDATE conversations SET extra_metadata=jsonb_set(extra_metadata,"
        "'{title_generation,pending_until}','0') WHERE id=:id",
        id=identity,
    )
    claim = store.claim_refresh

    async def claim_replacement(*args, **kwargs):
        token = await claim(*args, **kwargs)
        assert token is not None
        replacement_claimed.set()
        return token

    monkeypatch.setattr(store, "claim_refresh", claim_replacement)
    second = asyncio.create_task(jobs.refresh_title_background(identity, user_seq=10, interval=1, budget_context=None))
    try:
        await asyncio.wait_for(replacement_claimed.wait(), timeout=5)
    finally:
        release.set()
    await asyncio.gather(first, second)
    assert calls == 2
    assert await store.read_state(identity) == ("Current worker title", store.TitleState(last_user_seq=10))


async def test_automatic_custom_placeholder_can_generate_its_first_title(title_chat):
    identity, service, _, _ = title_chat
    await sql("UPDATE conversations SET title='Agent Lab' WHERE id=:id", id=identity)
    assert await service.get_title(identity) == "Agent Lab"
    assert await store.reset_auto_title(identity)
    await jobs.generate_title_background(identity, "Review quarterly sales", user_seq=0, budget_context=None)
    assert await service.get_title(identity) == "Quarterly sales review"


async def test_title_context_queries_stay_bounded_as_chat_grows(title_chat):
    identity, _, _, _ = await initialized(title_chat)
    await sql(
        """INSERT INTO conversation_parts(id,conversation_id,seq,part_type,content)
        SELECT :id || '_' || n, :id, n, 'user', 'Topic ' || n FROM generate_series(1,100) n""",
        id=identity,
    )
    async with get_async_session() as session:
        engine = session.bind.sync_engine
    statements = []

    def count_queries(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count_queries)
    try:
        small = await store.refresh_seed(identity, after_seq=0, through_seq=1, interval=1)
        small_count = len(statements)
        statements.clear()
        large = await store.refresh_seed(identity, after_seq=0, through_seq=100, interval=100)
        assert small_count == len(statements) == 2
        assert small == "Recent user messages, oldest to newest:\nReview quarterly sales\n\nTopic 1"
        assert large == "Recent user messages, oldest to newest:\n" + "\n\n".join(
            f"Topic {seq}" for seq in range(95, 101)
        )
    finally:
        event.remove(engine, "before_cursor_execute", count_queries)


async def test_idle_stream_closes_after_an_abandoned_title_claim_expires(title_chat):
    identity, _, _, _ = await initialized(title_chat)
    token = await store.claim_refresh(identity, after_seq=0)
    assert token is not None
    await sql(
        """UPDATE conversations SET extra_metadata=jsonb_set(extra_metadata,
        '{title_generation,pending_until}',to_jsonb(extract(epoch from now())-1)) WHERE id=:id""",
        id=identity,
    )
    conversation = await ConversationService.get_conversation(identity)
    async with asyncio.timeout(5):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                identity, conversation.owner_user_id, poll_interval=0.01
            )
        ]
    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]


@pytest.mark.integration
async def test_concurrent_snapshot_writes_only_fill_missing_conversation_metadata(owned_tenant):
    import asyncio

    from agentflow_core.app.endpoints.chat_preparation import _persist_conversation_start_prompt_snapshots
    from agentflow_core.conversation_management.conversation_service import ConversationService

    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("snapshot-owner"), metadata={"source": "retained"}
    )
    key = "llm_prompt_snapshot_account"
    await asyncio.gather(
        *(
            _persist_conversation_start_prompt_snapshots(conversation_id=conversation.id, metadata={key: content})
            for content in ("first", "second")
        )
    )
    stored = await ConversationService.get_conversation(conversation.id)
    assert stored is not None
    winner = stored.metadata[key]
    assert winner in {"first", "second"}
    await _persist_conversation_start_prompt_snapshots(
        conversation_id=conversation.id, metadata={key: "late", "llm_prompt_snapshot_region": "EMEA"}
    )
    stored = await ConversationService.get_conversation(conversation.id)
    assert stored is not None
    assert (stored.metadata[key], stored.metadata["source"], stored.metadata["llm_prompt_snapshot_region"]) == (
        winner,
        "retained",
        "EMEA",
    )
