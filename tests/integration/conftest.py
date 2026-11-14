"""PostgreSQL prerequisites and isolated tenant fixtures for integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import uuid

from psycopg import sql as psycopg_sql
import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.database.connection import (
    _tenant_database_registry,
    get_current_tenant,
    get_database,
    set_current_tenant,
    tenant_context,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.tenant_discovery import build_tenant_database_url
from tests.fixtures.session_database import record_provisioned_database

_PROCESSING_TENANT_PREFIX = "processing-test-"
_OWNED_TENANT_PREFIX = "owned-test-"
_TENANT_TEMPLATE_PREFIX = "tenant-template-"


@pytest_asyncio.fixture
async def processing_tool_catalog(processing_tenant):
    """Seed the production catalog for tests that converge agent resource grants."""
    from framework.registry import TenantToolState
    from framework.tools.discovery import import_tool_modules

    import_tool_modules()
    await TenantToolState().sync_system_tools_to_db(await get_database())


@pytest_asyncio.fixture
async def source_kb(processing_tenant):
    """A real KB and vector store shared by custody and ingestion regression tests."""
    from framework.database.connection import get_async_session
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=f"source-custody-{uuid.uuid4()}", description="Owned custody fixture", tenant=processing_tenant
    )
    await kb.save_to_database()
    database = kb.vector_db
    await database._bootstrap()
    try:
        yield kb, database
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": uuid.UUID(kb.id)})
            await session.commit()
        await database.close()


@pytest_asyncio.fixture
async def funded_processing_tenant(processing_tenant, monkeypatch):
    """Real admission for provider tests; the owning processing DB is disposable."""
    from config import settings as config
    from framework.budget import funder_runtime, tenant_budget_context
    from framework.budget.funder_authority import FunderFence, FunderRedisAuthority
    from framework.budget.funder_rebuild import initialize_funder
    from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
    from framework.budget.run_budget import RunCounter
    from framework.budget.user_reconciliation import reconcile_runs, reconcile_users
    from framework.budget.user_redis import UserCounter

    context = tenant_budget_context(processing_tenant)
    fence = FunderFence(
        TenantShardIdentity.from_tenant_database(
            environment=config.settings.ENVIRONMENT, tenant_database=processing_tenant
        ),
        canonical_budget_subject_key(context),
        datetime.now(timezone.utc).date().replace(day=1),
        uuid.uuid4(),
        "a" * 64,
        Decimal("1000"),
    )
    url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    async with FunderRedisAuthority.connect(url) as authority:
        db = await get_database()
        await initialize_funder(db.async_session_factory, authority, fence, actor="test", reason="provider integration")
        # The deployed worker initializes both projections before enforced
        # traffic. Exercise that real baseline, not a synthetic zero counter.
        assert await reconcile_users(
            db.async_session_factory,
            authority,
            tenant_id=processing_tenant,
            shard=fence.shard,
            period_start=fence.period_start,
        )
        assert await reconcile_runs(db.async_session_factory, authority, tenant_id=processing_tenant, shard=fence.shard)
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        try:
            yield context, fence, authority
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)
            user_prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
            user_keys = [key async for key in authority.redis.scan_iter(match=user_prefix + ":*")]
            run_prefix = RunCounter(fence.shard, "baseline").prefix
            user_keys += [key async for key in authority.redis.scan_iter(match=run_prefix + ":*")]
            if user_keys:
                await authority.redis.delete(*user_keys)
            # Immutable attempts and audits survive until the fixture drops the
            # entire disposable processing database; no financial history reset.


_MISSING_DATABASE_PREREQUISITE = (
    "Prerequisite missing: this test runs against PostgreSQL, so DATABASE_URL must locate a server "
    "(CI uses pgvector/pgvector:pg16 - see .github/workflows/ci.yml). The test session creates, migrates, "
    "and drops its own database there (tests/fixtures/session_database.py)."
)


@pytest.fixture
def requires_database() -> Iterator[str]:
    """Declare the Postgres prerequisite, and bind the session tenant the test writes through.

    Two things this makes explicit that were previously ambient. First, without
    ``DATABASE_URL`` the first ``get_database()`` call raises a bare
    ``RuntimeError: DATABASE_URL environment variable is required but not set.``
    from deep inside the connection layer, which reads like a product bug rather
    than a missing prerequisite. Second, tenant-scoped writes need a bound tenant
    contextvar; ``tests/component/conftest.py`` supplies one autouse for every
    component test, so tests written there inherit it invisibly and break when
    read or moved anywhere else.

    This fails and never skips: per ``.cursor/rules/05-testing-and-ops.mdc`` a
    selected test either executes its contract or fails prerequisite setup.
    """
    if not os.getenv("DATABASE_URL"):
        pytest.fail(_MISSING_DATABASE_PREREQUISITE)

    previous_tenant = get_current_tenant()
    set_current_tenant(os.environ["TENANT"])
    try:
        yield os.environ["DATABASE_URL"]
    finally:
        set_current_tenant(previous_tenant)


async def _clone_tenant_database(provisioner: TenantProvisioner, *, template: str, tenant: str) -> None:
    """Create ``tenant`` as a copy of an already-migrated template database."""
    connection = await provisioner._connect_admin_database()
    try:
        await connection.execute(
            psycopg_sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                psycopg_sql.Identifier(tenant), psycopg_sql.Identifier(template)
            )
        )
        record_provisioned_database(tenant)
    finally:
        await connection.close()


async def _drop_tenant_database(provisioner: TenantProvisioner, tenant: str) -> None:
    entry = _tenant_database_registry.detach_for_testing(tenant)
    if entry is not None:
        await entry.close()
    result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
    if not result.database_dropped:
        raise RuntimeError(f"Disposable tenant database was not dropped: {tenant}")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def migrated_tenant_template() -> AsyncIterator[str]:
    """Run the full migration plan once per session for every disposable tenant to clone.

    Each migration plan run spawns a fresh interpreter that walks every
    revision; doing that inside per-test setup made disposable-tenant setup
    cost scale with the migration history and machine load, which is how
    setup alone exceeded the per-test timeout in long runs.
    """
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Disposable tenant integration tests require DATABASE_URL")

    template = f"{_TENANT_TEMPLATE_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(template)
        if not created:
            raise RuntimeError(f"Disposable tenant template already exists: {template}")
        await provisioner.run_migrations(template)
        yield template
    finally:
        if created:
            await _drop_tenant_database(provisioner, template)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_processing_tenant(migrated_tenant_template: str) -> AsyncIterator[str]:
    """A migrated database that holds no system agents; its tests own every row they create."""
    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await _clone_tenant_database(provisioner, template=migrated_tenant_template, tenant=tenant)
    try:
        yield tenant
    finally:
        await _drop_tenant_database(provisioner, tenant)


@pytest_asyncio.fixture
async def owned_tenant(migrated_tenant_template: str, cleanup_created_knowledge_bases) -> AsyncIterator[str]:
    """Bind a test to a freshly migrated database it owns outright.

    For tests whose real bootstrap or catalog writes would leak into, or
    prune rows from, a database other tests share.
    """
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await _clone_tenant_database(provisioner, template=migrated_tenant_template, tenant=tenant)
    try:
        async with tenant_context(tenant):
            try:
                yield tenant
            finally:
                await cleanup_created_knowledge_bases(tenant)
    finally:
        await _drop_tenant_database(provisioner, tenant)


@pytest_asyncio.fixture
async def owned_database_url(migrated_tenant_template: str) -> AsyncIterator[str]:
    """Give a test that opens its own engine a freshly migrated database it owns outright.

    For tests of database-wide machinery, such as the budget Redis-epoch singleton and
    recovery sweeps over every balance, whose real writes and DDL would otherwise race
    with, or be swept up by, whatever else shares the configured tenant database.
    """
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await _clone_tenant_database(provisioner, template=migrated_tenant_template, tenant=tenant)
    try:
        yield build_tenant_database_url(tenant)
    finally:
        await _drop_tenant_database(provisioner, tenant)


@asynccontextmanager
async def _bound_tenant(tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Bind a test to a generated database and verify the live connection."""
    monkeypatch.setenv("TENANT", tenant)
    async with tenant_context(tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            current_database = await session.scalar(sa.text("SELECT current_database()"))
        if current_database != tenant:
            raise RuntimeError(
                f"Refusing disposable-tenant write: expected {tenant!r}, connected to {current_database!r}"
            )
        yield tenant


@pytest_asyncio.fixture
async def processing_tenant(
    owned_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    """Give each processing flow its own migrated rows, catalog, and model policy."""
    async with _bound_tenant(owned_tenant, monkeypatch) as tenant:
        yield tenant


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_bootstrapped_tenant(migrated_tenant_template: str) -> AsyncIterator[str]:
    """A separate migrated database for tests that run real tenant bootstrap.

    Bootstrap seeds the system agents, which ``processing_tenant`` tests create
    themselves, so the two kinds of test never share a database.
    """
    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await _clone_tenant_database(provisioner, template=migrated_tenant_template, tenant=tenant)
    try:
        yield tenant
    finally:
        await _drop_tenant_database(provisioner, tenant)


@pytest_asyncio.fixture
async def bootstrapped_tenant(
    disposable_bootstrapped_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    async with _bound_tenant(disposable_bootstrapped_tenant, monkeypatch) as tenant:
        yield tenant


@dataclass
class CompletionIntent:
    """Shared funded runtime state; the legacy-reader wrapper optionally adds completion business rows."""

    tenant: str
    owner: str
    agent_id: str
    child_name: str
    cid: str
    partition: str
    call_id: str
    source_id: str
    payload: dict
    provider_calls: list[dict] = field(default_factory=list)
    provider_response_ids: list[str] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)
    # 1-based provider call numbers that answer with a calculator call instead of text.
    calculator_calls: set[int] = field(default_factory=set)
    # Awaited when the given 1-based provider call starts.
    on_call: dict[int, Callable[[], Awaitable[None]]] = field(default_factory=dict)


async def create_completed_sub_agent_source(
    state: CompletionIntent,
    *,
    finding: int | str = 17,
    status: str = "completed",
    parent_call_id: str = "original_root",
    root_call_id: str = "original_root",
    agent_id: str | None = None,
) -> dict:
    """Seed LEGACY reader business rows, not a current claimed producer or writer proof.

    Compatibility scenarios deliberately predate persisted writer issuers. Modern
    producer/claim/terminal-seal behavior belongs to the actual outbox lifecycle flow.
    """
    from framework.batch import background_follow_up, job_store
    from framework.budget.providers import tenant_budget_context
    from framework.database.migration_models import BatchJob, Conversation, ConversationPart
    from framework.execution.runtime_context import RuntimeContext
    from framework.services.execution_contract import build_execution_part_id, build_execution_response_part_id
    from framework.utils.datetime_utils import as_utc_naive

    call_id = f"completion_child_{uuid.uuid4().hex}"
    source_id = job_store.sub_agent_async_job_id(state.cid, call_id)
    request_id = build_execution_part_id(state.cid, call_id)
    metadata = job_store.JobMetadata(
        operation="sub_agent_async",
        tenant_id=state.tenant,
        config={
            "agent_id": state.agent_id if agent_id is None else agent_id,
            "conversation_id": state.cid,
            "tool_call_id": call_id,
            "tool_name": state.child_name,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "depth": 1,
            "request_context": RuntimeContext(background_task_id=source_id).to_payload(),
        },
        budget_context=tenant_budget_context(state.tenant).model_dump(mode="json", by_alias=True),
        model_policy_overlay=None,
        runtime_scope_snapshot=None,
    )
    now = datetime.now(timezone.utc)
    part_time = as_utc_naive(now)
    db = await get_database()
    async with db.async_session_factory() as session:
        conversation = await session.get(Conversation, state.cid, with_for_update=True)
        assert conversation is not None
        latest_seq = await session.scalar(
            sa.select(sa.func.max(ConversationPart.seq)).where(ConversationPart.conversation_id == state.cid)
        )
        seq = max(conversation.next_conversation_part_seq, 0 if latest_seq is None else latest_seq + 1)
        conversation.next_conversation_part_seq = seq + 2
        row_count = 2 if status == "completed" else 1
        conversation.append_seq += row_count
        conversation.structural_version += row_count
        conversation.updated_at = part_time
        session.add(
            BatchJob(
                id=source_id,
                created_by_user_id=state.owner,
                status=status,
                total_items=0,
                processed_items=0,
                job_metadata=json.loads(metadata.to_json()),
                completed_at=now if status == "completed" else None,
            )
        )
        session.add(
            ConversationPart(
                id=request_id,
                conversation_id=state.cid,
                part_type="sub_agent_request",
                seq=seq,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                tool_name=state.child_name,
                input_data={"input": "Return the supported finding"},
                status="completed" if status == "completed" else "running",
                started_at=part_time,
                completed_at=part_time if status == "completed" else None,
            )
        )
        if status == "completed":
            session.add(
                ConversationPart(
                    id=build_execution_response_part_id(request_id),
                    conversation_id=state.cid,
                    part_type="sub_agent_response",
                    seq=seq + 1,
                    call_id=call_id,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    tool_name=state.child_name,
                    output_data={"finding": finding},
                    status="completed",
                    started_at=part_time,
                    completed_at=part_time,
                    duration_ms=0,
                )
            )
        await session.commit()
    return background_follow_up.build_background_completion_follow_up_payload(
        job_id=source_id,
        conversation_id=state.cid,
        role="sub-agent",
        tool_name=state.child_name,
        tool_call_id=call_id,
        success=True,
        result={"finding": finding},
    )


@pytest_asyncio.fixture
async def funded_agent_runtime(
    processing_tenant, funded_processing_tenant, monkeypatch
) -> AsyncIterator[CompletionIntent]:
    """Real funded tenant/agents/Redis and scripted provider SDK, with no generated source seed."""
    async with _agent_runtime(processing_tenant, monkeypatch) as state:
        yield state


@pytest_asyncio.fixture
async def first_use_agent_runtime(processing_tenant, monkeypatch) -> AsyncIterator[CompletionIntent]:
    """The same runtime in a tenant whose budget authority and projections nothing has opened yet."""
    from config import settings as config_settings
    from framework.budget.funder_delivery import fence_from_row
    from framework.budget.funder_runtime import runtime_authority
    from framework.budget.identity import TenantShardIdentity
    from framework.budget.run_budget import RunCounter
    from framework.budget.user_redis import UserCounter

    async with _agent_runtime(processing_tenant, monkeypatch) as state:
        shard = TenantShardIdentity.from_tenant_database(
            environment=config_settings.settings.ENVIRONMENT, tenant_database=processing_tenant
        )
        period = datetime.now(timezone.utc).date().replace(day=1)
        prefixes = [UserCounter(shard, period, "baseline").prefix, RunCounter(shard, "baseline").prefix]
        redis = runtime_authority().redis
        assert [key for prefix in prefixes async for key in redis.scan_iter(match=prefix + ":*")] == []
        async with (await get_database()).async_session_factory() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
        try:
            yield state
        finally:
            async with (await get_database()).async_session_factory() as session:
                rows = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all()
            prefixes += [fence_from_row(row).prefix for row in rows]
            keys = [key for prefix in prefixes async for key in redis.scan_iter(match=prefix + ":*")]
            if keys:
                await redis.delete(*keys)


@asynccontextmanager
async def _agent_runtime(processing_tenant, monkeypatch) -> AsyncIterator[CompletionIntent]:
    from config import settings as config_settings
    from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from framework.context.tool_context import clear_context
    from framework.execution.runtime_partition import bound_scope_partition
    from framework.llm import litellm_service
    from framework.models.agent_models import AgentConfig
    from framework.services.conversation_service import ConversationService
    from framework.utils import redis_pool
    from framework.utils.async_tasks import drain_background_tasks
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    # Real admission and cancellation run against an isolated Redis database.
    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url)
    monkeypatch.setattr(litellm_service, "REDIS_URL", redis_url)
    redis_pool.reset_shared_redis()
    await close_funder_runtime()
    await start_funder_runtime()
    owner = canonical_test_user_id(f"completion_owner_{uuid.uuid4().hex}")
    agent_id = f"completion_parent_{uuid.uuid4().hex}"
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=owner, agent_id=agent_id)
    db = await get_database()
    await db.create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            is_system_agent=False,
            enable_reflection=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    child_id = f"completion_child_agent_{uuid.uuid4().hex}"
    child_name = f"ResearchChild_{uuid.uuid4().hex[:12]}"
    await db.create_agent(
        AgentConfig(
            id=child_id,
            name=child_name,
            is_system_agent=False,
            enable_reflection=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO agent_subagents (parent_id, child_id, is_active) VALUES (:parent, :child, true)"),
            {"parent": agent_id, "child": child_id},
        )
        await session.commit()
    partition = f"test:completion:{uuid.uuid4().hex}"
    with bound_scope_partition(partition):
        conversation = await ConversationService.create_conversation(
            owner_user_id=owner, agent_id=agent_id, title="Background completion"
        )
    state = CompletionIntent(processing_tenant, owner, agent_id, child_name, conversation.id, partition, "", "", {})

    async def provider_stream(**kwargs):
        state.provider_calls.append(kwargs)
        number = len(state.provider_calls)
        hook = state.on_call.get(number)
        if hook is not None:
            await hook()

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_completion_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            state.provider_response_ids.append(response.id)
            yield SimpleNamespace(type="response.created", response=response)
            if number in state.calculator_calls:
                item_id, call_id = f"fc_{uuid.uuid4().hex}", f"call_{uuid.uuid4().hex}"
                item = {"type": "function_call", "call_id": call_id, "id": item_id, "name": "calculator"}
                yield SimpleNamespace(
                    type="response.output_item.added",
                    output_index=0,
                    item=SimpleNamespace(**item, arguments="", model_dump=lambda: {**item, "arguments": ""}),
                )
                yield SimpleNamespace(
                    type="response.function_call_arguments.done",
                    output_index=0,
                    item_id=item_id,
                    arguments='{"number1": 6, "number2": 7, "operator": "*"}',
                )
            else:
                reply = state.replies.pop(0) if state.replies else "Supported finding: 17."
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta=reply)
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr("framework.llm.litellm_service._litellm_any.aresponses", provider_stream)
    try:
        yield state
    finally:
        await drain_background_tasks(timeout=10)
        set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=owner, agent_id=agent_id)
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "DELETE FROM persistence_outbox WHERE payload->>'conversation_id'=:cid "
                    "OR payload->'writer'->>'conversation_id'=:cid"
                ),
                {"cid": state.cid},
            )
            await session.execute(
                sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'conversation_id'=:cid"),
                {"cid": state.cid},
            )
            await session.commit()
        with bound_scope_partition(partition):
            await ConversationService.delete_conversation(state.cid)
        await db.delete_agent(agent_id)
        await db.delete_agent(child_id)
        clear_context()
        await litellm_service.close_litellm_request_cache()
        await close_funder_runtime()
        await redis_pool.close_shared_redis()


@pytest_asyncio.fixture
async def completion_intent(funded_agent_runtime) -> CompletionIntent:
    """Funded runtime plus explicit LEGACY completion rows for reader compatibility.

    These business rows contain no current writer issuer, claim or seal. They
    do not demonstrate contemporary producer admission or protected writes.
    """
    state = funded_agent_runtime
    state.payload = await create_completed_sub_agent_source(state)
    state.call_id = state.payload["tool_call_id"]
    state.source_id = state.payload["job_id"]
    return state


async def assign_calculator(agent_id: str) -> None:
    """Give an agent the real calculator tool so a turn can make a second model call."""
    from framework.registry import tool_registry

    db = await get_database()
    await tool_registry.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        tool_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name='calculator'"))
    if tool_id is None:
        raise RuntimeError("The calculator tool must be in the tenant catalog")
    assert await db.assign_tool_to_agent(agent_id, str(tool_id))


def provider_user_text(call: dict) -> str:
    """Every user-role text item the provider received."""
    texts = []
    for item in call["input"]:
        if item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(block.get("text", "") for block in content if isinstance(block, dict))
    return "\n".join(texts)


@pytest_asyncio.fixture
async def owned_agent_runtime(processing_tenant, monkeypatch):
    """A real owner/agent for stored-result flows, in the canonical disposable tenant."""
    from framework.context.tool_context import clear_context
    from framework.models.agent_models import AgentConfig
    from framework.tools.runtime_context import build_tool_runtime_context
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    user_id = canonical_test_user_id(f"result_owner_{uuid.uuid4().hex}")
    agent_id = f"result_agent_{uuid.uuid4().hex}"
    monkeypatch.setenv("TENANT", processing_tenant)
    set_full_context_fixture(None, processing_tenant, user_id, agent_id=agent_id)
    await (await get_database()).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    yield build_tool_runtime_context(
        call_id=f"result_fixture_{uuid.uuid4().hex}",
        parent_call_id="root_1",
        root_call_id="root_1",
        agent_id=agent_id,
        tenant_id=processing_tenant,
        user_id=user_id,
    )
    clear_context()
