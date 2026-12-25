"""PostgreSQL prerequisites and isolated tenant fixtures for integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
import json
import os
from types import SimpleNamespace
from typing import Any
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.bootstrap import database_registry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import (
    _tenant_database_registry,
    close_database,
    get_current_tenant,
    get_database,
    set_current_tenant,
    tenant_context,
)
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.job_admission import JobMetadata
from agentflow_core.llm.counter_redis import close_llm_counter_redis
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.tenant_discovery import build_tenant_database_url
from agentflow_core.tools import tenant_registry
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.guardrail_conversations import bound_session_tenant
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.legacy_lifecycle import legacy_lifecycle_schema
from tests.fixtures.migration_history import DatabaseAt, database_history
from tests.fixtures.session_database import (
    RollbackBase,
    clone_migrated_tenant,
    prepared_rollback_base,
    prepared_template,
    prepared_templates,
    rollback_scope,
)
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.tools.background_children import background_children

_PROCESSING_TENANT_PREFIX = "processing-test-"
_OWNED_TENANT_PREFIX = "owned-test-"

CatalogPreparation = Callable[[PostgreSQLSessionPool], Awaitable[object]]
PreparedCatalog = Callable[..., Callable[[str], Awaitable[None]]]


@pytest_asyncio.fixture
async def processing_tool_catalog(processing_tenant):
    """Seed the production catalog for tests that converge agent resource grants."""
    from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
    from agentflow_core.tools.discovery import import_tool_modules

    import_tool_modules()
    await create_tenant_tool_state().sync_system_tools_to_db(await get_database())


@pytest_asyncio.fixture
async def source_kb(processing_tenant):
    """A real KB and vector store shared by custody and ingestion regression tests."""
    from agentflow_core.database.connection import get_async_session

    kb = make_knowledge_base(
        name=f"source-custody-{uuid.uuid4()}", description="Owned custody fixture", tenant=processing_tenant
    )
    await kb.save_to_database()
    database = kb.vector_db
    try:
        yield kb, database
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": uuid.UUID(kb.id)})
            await session.commit()


@pytest_asyncio.fixture
async def funded_processing_tenant(processing_tenant, monkeypatch):
    """Real admission for provider tests; the owning processing DB is disposable."""
    from agentflow_core.budget import funder_runtime, tenant_budget_context
    from agentflow_core.budget.deployment_activation import inspect_tenant_activation
    from agentflow_core.budget.funder_authority import FunderRedisAuthority
    from agentflow_core.budget.funder_enrollment import enroll_funder
    from agentflow_core.budget.run_budget import RunCounter
    from agentflow_core.budget.user_reconciliation import reconcile_runs, reconcile_users
    from agentflow_core.budget.user_redis import UserCounter
    from agentflow_core.config import settings as config

    context = tenant_budget_context(processing_tenant)
    url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    async with FunderRedisAuthority.connect(url) as authority:
        db = await get_database()
        fence, _ = await inspect_tenant_activation(
            db.async_session_factory, environment=config.settings.ENVIRONMENT, context=context
        )
        fence = await enroll_funder(
            db.async_session_factory,
            authority,
            fence,
            context=context,
            include_unscoped=True,
            actor="test",
            reason="provider integration",
        )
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
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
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


_MISSING_SESSION_TENANT = (
    "Prerequisite missing: DATABASE_URL is set but TENANT is not. The test session sets TENANT to the "
    "database it provisions (tests/fixtures/session_database.py), so an unset TENANT means session "
    "provisioning did not run; run integration tests through pytest from the repository root."
)
_MISSING_QUALIFICATION_KEY = (
    "Prerequisite missing: this real_api qualification test calls OpenRouter, so "
    "INTEGRATION_QUALIFICATION_OPENROUTER_KEY must hold an explicit key (no dotenv autoload). "
    "CI deselects real_api tests; select this test only when you can supply the key."
)


@pytest.fixture(scope="session", autouse=True)
def _integration_prerequisites() -> None:
    """Fail every integration test whose PostgreSQL prerequisite is missing; never skip it.

    Integration tests run in CI's serial shard against PostgreSQL and Redis. A
    selected test either runs its contract or fails here naming the missing
    variable. Fixtures run only for selected tests, so collecting ``tests/``
    without ``DATABASE_URL`` (the unit shard) is unaffected.
    """
    if not os.getenv("DATABASE_URL"):
        pytest.fail(_MISSING_DATABASE_PREREQUISITE)
    if not os.getenv("TENANT"):
        pytest.fail(_MISSING_SESSION_TENANT)


@pytest.fixture
def qualification_openrouter_key() -> str:
    """The explicit OpenRouter key a real_api qualification test spends; fails when it is absent."""
    key = os.getenv("INTEGRATION_QUALIFICATION_OPENROUTER_KEY")
    if not key:
        pytest.fail(_MISSING_QUALIFICATION_KEY)
    return key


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


async def _drop_tenant_database(provisioner: TenantProvisioner, tenant: str) -> None:
    entry = _tenant_database_registry.detach_for_testing(tenant)
    if entry is not None:
        await entry.close()
    result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
    if not result.database_dropped:
        raise RuntimeError(f"Disposable tenant database was not dropped: {tenant}")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_processing_tenant() -> AsyncIterator[str]:
    """A migrated database that holds no system agents; its tests own every row they create."""
    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(tenant)
    try:
        yield tenant
    finally:
        await _drop_tenant_database(provisioner, tenant)


async def _prepare_catalog(prepare: CatalogPreparation, template: str) -> None:
    """Prepare ``template`` and close this process's connections to it, so it can be copied."""
    try:
        async with tenant_context(template):
            await prepare(await get_database())
    finally:
        entry = _tenant_database_registry.detach_for_testing(template)
        if entry is not None:
            await entry.close()


@pytest.fixture(scope="module")
def catalog_bootstrap():
    return bootstrap_tenant


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def clone_catalog_tenant(catalog_bootstrap):
    """Prepare one catalog per module and worker, inside the first test's provider environment."""

    async with prepared_template(partial(_prepare_catalog, catalog_bootstrap)) as clone:
        yield clone


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def catalog_rollback_base(catalog_bootstrap):
    """One catalog-seeded rollback base per module and worker, prepared inside the first test's environment."""

    async def prepare(base: str) -> None:
        async with tenant_context(base):
            await catalog_bootstrap(await get_database())

    async with prepared_rollback_base(prepare) as base:
        yield base


@pytest.fixture(scope="session")
def database_at() -> Iterator[DatabaseAt]:
    """Open a new database at an old migration revision: ``with database_at(revision) as (config, engine)``."""
    with database_history() as open_at:
        yield open_at


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _clone_prepared_catalog():
    """Copy one prepared catalog per setup and worker process, however a module's tests are dealt to workers."""
    async with prepared_templates() as clone:
        yield clone


@pytest.fixture
def managed_catalog(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Make the agent and tool registries load the tenant's catalog on first use instead of bootstrapping it again."""

    def enable() -> None:
        for registry in (database_registry, tenant_registry):
            monkeypatch.setattr(registry, "AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)

    return enable


@pytest.fixture
def prepared_catalog(
    _clone_prepared_catalog, managed_catalog: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> PreparedCatalog:
    """Copy a tenant that real tenant bootstrap prepared once in this worker process.

    ``prepared_catalog("OPENAI_API_KEY")`` makes those the platform's only provider keys, for the bootstrap and for
    the test, and returns ``clone(tenant)``. ``prepare`` replaces ``bootstrap_tenant`` for a setup that registers or
    seeds more. The keys and ``prepare`` identify the prepared catalog, so ``prepare`` must be a module-level function.

    The copy is already synced, so the test runs as a deployment with a managed catalog does: the agent and tool
    registries load it on first use instead of bootstrapping it again. A test of bootstrap itself does not use this.
    """

    def setup(*provider_keys: str, prepare: CatalogPreparation = bootstrap_tenant) -> Callable[[str], Awaitable[None]]:
        use_platform_provider_keys(monkeypatch, *provider_keys)
        register_runtime_catalog_modules()
        managed_catalog()
        return partial(_clone_prepared_catalog, (frozenset(provider_keys), prepare), partial(_prepare_catalog, prepare))

    return setup


@pytest.fixture
def clone_owned_tenant(request: pytest.FixtureRequest, prepared_catalog: PreparedCatalog):
    """An empty catalog, or the ``prepared_catalog`` a test or module asks for with its marker's provider keys.

    A marker does not follow a fixture that another module imports; such a fixture uses ``catalog_tenant``.
    """
    marker = request.node.get_closest_marker("prepared_catalog")
    return clone_migrated_tenant if marker is None else prepared_catalog(*marker.args)


@pytest.fixture
def catalog_tenant(
    prepared_catalog: PreparedCatalog, cleanup_created_knowledge_bases, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., AbstractAsyncContextManager[str]]:
    """Bind a test to its own ``prepared_catalog`` copy, for a fixture that other modules import without a marker."""

    @asynccontextmanager
    async def bound(*provider_keys: str, prepare: CatalogPreparation = bootstrap_tenant) -> AsyncIterator[str]:
        tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
        await prepared_catalog(*provider_keys, prepare=prepare)(tenant)
        try:
            async with _bound_tenant(tenant, monkeypatch):
                try:
                    yield tenant
                finally:
                    await cleanup_created_knowledge_bases(tenant)
        finally:
            await _drop_tenant_database(TenantProvisioner(), tenant)

    return bound


@pytest.fixture
def owned_tenant_base() -> Callable[[], Awaitable[RollbackBase]] | None:
    """Opt a module into rollback isolation: return the getter of the base ``owned_tenant`` scopes each test on.

    ``None`` (the default) clones a fresh database per test. A module whose tests are rollback-safe overrides this
    with ``empty_rollback_base`` or a ``prepared_rollback_base`` getter such as ``catalog_rollback_base``; see
    ``tests/fixtures/session_database.py`` for what a rollback scope does not preserve.
    """
    return None


@pytest_asyncio.fixture
async def owned_tenant(cleanup_created_knowledge_bases, clone_owned_tenant, owned_tenant_base) -> AsyncIterator[str]:
    """Bind a test to a migrated tenant it owns outright, so its writes never reach another test.

    By default the tenant is a freshly cloned database that is dropped afterwards. When the module overrides
    ``owned_tenant_base``, it is instead a rollback scope on that base: one outer transaction that every session of
    the test joins as a SAVEPOINT and that is rolled back afterwards.
    """
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    if owned_tenant_base is not None:
        async with rollback_scope(await owned_tenant_base(), tenant), tenant_context(tenant):
            try:
                yield tenant
            finally:
                await cleanup_created_knowledge_bases(tenant)
        return
    provisioner = TenantProvisioner()
    await clone_owned_tenant(tenant)
    try:
        async with tenant_context(tenant):
            try:
                yield tenant
            finally:
                await cleanup_created_knowledge_bases(tenant)
    finally:
        await _drop_tenant_database(provisioner, tenant)


@pytest_asyncio.fixture
async def _legacy_lifecycle_database(processing_tenant):
    """Only compatibility tests need the columns removed after 0509."""
    db = await get_database()
    async with legacy_lifecycle_schema(db):
        yield db


@pytest_asyncio.fixture
async def owned_database_url() -> AsyncIterator[str]:
    """Give a test that opens its own engine a freshly migrated database it owns outright.

    For tests of database-wide machinery, such as the budget Redis-epoch singleton and
    recovery sweeps over every balance, whose real writes and DDL would otherwise race
    with, or be swept up by, whatever else shares the configured tenant database.
    """
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(tenant)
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
async def disposable_bootstrapped_tenant() -> AsyncIterator[str]:
    """A separate migrated database for tests that run real tenant bootstrap.

    Bootstrap seeds the system agents, which ``processing_tenant`` tests create
    themselves, so the two kinds of test never share a database.
    """
    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(tenant)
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
    replies: list[str] = field(default_factory=list)
    # 1-based provider call numbers that answer with a calculator call instead of text.
    calculator_calls: set[int] = field(default_factory=set)
    # (reasoning, text) each calculator call streams before the tool call.
    calculator_preamble: tuple[str, str] | None = None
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
    from agentflow_core.batch import background_follow_up
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.database.migration_models import BatchJob, Conversation, ConversationPart
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
    from agentflow_core.utils.datetime_utils import as_utc_aware

    call_id = f"completion_child_{uuid.uuid4().hex}"
    source_id = job_identity.sub_agent_async_job_id(state.cid, call_id)
    request_id = build_execution_part_id(state.cid, call_id)
    metadata = JobMetadata(
        operation="sub_agent_async",
        config={
            "agent_id": state.agent_id if agent_id is None else agent_id,
            "conversation_id": state.cid,
            "tool_call_id": call_id,
            "tool_name": state.child_name,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "depth": 1,
            "request_context": RuntimeContext(memory_enabled=True, background_task_id=source_id).to_payload(),
        },
        budget_context=tenant_budget_context(state.tenant).model_dump(mode="json", by_alias=True),
        model_policy_overlay=None,
        runtime_scope_snapshot=None,
    )
    now = datetime.now(timezone.utc)
    part_time = as_utc_aware(now)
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
    from agentflow_core.budget.funder_delivery import fence_from_row
    from agentflow_core.budget.funder_runtime import runtime_authority
    from agentflow_core.budget.identity import TenantShardIdentity
    from agentflow_core.budget.run_budget import RunCounter
    from agentflow_core.budget.user_redis import UserCounter
    from agentflow_core.config import settings as config_settings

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
    import litellm

    from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from agentflow_core.config import settings as config_settings
    from agentflow_core.context.tool_context import clear_context
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.runtime_partition import bound_scope_partition
    from agentflow_core.models.agent_models import AgentConfig
    from agentflow_core.utils import redis_pool
    from agentflow_core.utils.async_tasks import drain_background_tasks
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    # Real admission and cancellation run against an isolated Redis database.
    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", redis_url)
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", redis_url)
    redis_pool.reset_shared_redis()
    await close_funder_runtime()
    await start_funder_runtime()
    owner = canonical_test_user_id(f"completion_owner_{uuid.uuid4().hex}")
    agent_id = f"completion_parent_{uuid.uuid4().hex}"
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=owner, agent_id=agent_id)
    db = await get_database()
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
    from tests.fixtures.tenant_model_policy import use_platform_provider_keys

    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    model_service = get_tenant_llm_service()
    policy = await model_service.get_model_policy(processing_tenant)
    await model_service.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models | {"openai/gpt-5.4"}),
        updated_by="completion-runtime-test",
    )
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            is_system_agent=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    child_id = f"completion_child_agent_{uuid.uuid4().hex}"
    child_name = f"ResearchChild_{uuid.uuid4().hex[:12]}"
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=child_id,
            name=child_name,
            is_system_agent=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO agent_subagents (parent_id, child_id, archived_at) VALUES (:parent, :child, NULL)"),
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
            yield SimpleNamespace(type="response.created", response=response)
            if number in state.calculator_calls:
                if state.calculator_preamble is not None:
                    reasoning, text = state.calculator_preamble
                    yield SimpleNamespace(
                        type="response.reasoning_summary_text.delta", output_index=0, summary_index=0, delta=reasoning
                    )
                    yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta=text)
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

    async def rejected_completion(**kwargs):
        """The title written in the background after a turn: the provider rejects the test's key."""
        raise litellm.AuthenticationError("Incorrect API key provided", llm_provider="openai", model=kwargs["model"])

    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.aresponses", provider_stream)
    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.acompletion", rejected_completion)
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
        await AgentCatalogStore(db).delete_agent(agent_id)
        await AgentCatalogStore(db).delete_agent(child_id)
        clear_context()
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

    db = await get_database()
    await tenant_tools.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        tool_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name='calculator'"))
    if tool_id is None:
        raise RuntimeError("The calculator tool must be in the tenant catalog")
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool_id))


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
    from agentflow_core.context.tool_context import clear_context
    from agentflow_core.models.agent_models import AgentConfig
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    user_id = canonical_test_user_id(f"result_owner_{uuid.uuid4().hex}")
    agent_id = f"result_agent_{uuid.uuid4().hex}"
    monkeypatch.setenv("TENANT", processing_tenant)
    set_full_context_fixture(None, processing_tenant, user_id, agent_id=agent_id)
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(id=agent_id, name=agent_id, is_system_agent=False)
    )
    yield build_tool_runtime_context(
        call_id=f"result_fixture_{uuid.uuid4().hex}",
        parent_call_id="root_1",
        root_call_id="root_1",
        agent_id=agent_id,
        tenant_id=processing_tenant,
        user_id=user_id,
    )
    clear_context()


@pytest_asyncio.fixture
async def children(
    monkeypatch: pytest.MonkeyPatch, prepared_catalog: PreparedCatalog
) -> AsyncIterator[Callable[..., Any]]:
    """Start background child agents against the fake provider (tests/integration/tools/background_children.py)."""
    async with background_children(monkeypatch, prepared_catalog) as start:
        yield start


@pytest.fixture
async def session_tenant() -> AsyncIterator[str]:
    """The session tenant, bound for a guardrail conversation test."""
    async with bound_session_tenant() as name:
        yield name


@pytest.fixture
def platform_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Platform OpenAI and Anthropic keys for tests whose agents resolve platform models."""
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


@pytest_asyncio.fixture
async def close_llm_counter_redis_after_test() -> AsyncIterator[None]:
    """Close the LLM counter Redis client the test opened, so the next test's loop opens its own."""
    yield
    await close_llm_counter_redis()


@pytest.fixture
def default_database_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Size pools this test opens as production does, not as ``session_database`` retains them.

    For tests that assert how many connections open: a larger idle floor would hide an extra concurrent checkout.
    Request it with ``usefixtures`` so it applies before another fixture opens the tenant's pool.
    """
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    monkeypatch.delenv("DB_MAX_OVERFLOW", raising=False)


@pytest_asyncio.fixture
async def fresh_database_instance() -> AsyncIterator[None]:
    """Drop the cached database instance before and after the test, so it binds the test's own event loop."""
    await close_database()
    yield
    await close_database()


@pytest.fixture
def fixed_encryption_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A fixed ENCRYPTION_KEY, with the cached encryption service rebuilt around it."""
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()
