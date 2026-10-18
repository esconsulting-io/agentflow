"""Hot-path reuse: two retrievals in one conversation must reuse the
registry-cached KnowledgeBase and its warm embedder, so the query is
embedded via the provider exactly once across turns (audit H6).

These drive the real ``kb_lookup.list_knowledge_bases`` →
``_resolve_record`` → ``kb_registry`` path and the real ``LiteLLMEmbedder``
query LRU. Only the I/O boundaries are stubbed (the DB session, the
one-time ``load_from_database``/``initialize``, and ``litellm.aembedding``)
— exactly the pattern used by the sibling kb_lookup / embedder tests.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from framework.context.tool_context import clear_context
from framework.knowledge import kb_lookup, kb_registry
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.llm.litellm_service import _BudgetReservationBundle
from framework.plugins.contracts import ScopeRef
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal import retrieval as retrieval_module

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate():
    clear_context()
    kb_registry.clear(global_clear=True)
    yield
    clear_context()
    kb_registry.clear(global_clear=True)


@pytest.fixture(autouse=True)
def _provider_billing_identity():
    credentials = ResolvedLiteLLMCredentials(
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
    )
    with patch(
        "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
        new=AsyncMock(return_value=credentials),
    ):
        yield


class _ListResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def execute(self, _statement):
        return _ListResult(self._rows)


class _Db:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def async_session_factory(self):
        return _Session(self._rows)


def _record(kb_id: str, name: str, updated_at: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        id=kb_id,
        name=name,
        description="d",
        updated_at=updated_at,
        available=True,
    )


def _db_config() -> dict:
    return {
        "source_paths": [],
        "source_type": "file",
        "tenant": "tenant-a",
        "tags": [],
        "group": "Knowledge Bases",
        "icon": "circle_stack",
        "icon_variant": "outline",
        "icon_color": "blue",
        "animation_type": "none",
        "chunk_size": 1000,
        "overlap_percentage": 0.15,
        "chunking_strategy": None,
        "vector_db_type": "pgvector",
        "contextual_model": None,
        "enrichment_schema": None,
        "reranker_model": None,
        "multi_vector_fields": None,
        "contextual_mode": "field",
        "contextual_batch_size": 10,
        "context_max_chars": 2500,
        "default_title_alpha": None,
        "default_field_alphas": None,
        "reranker_top_n": 5,
        "query_processor_config": None,
        "source_config": {},
    }


def _real_kb(
    kb_id: str,
    name: str,
    updated_at: datetime,
    *,
    source_paths: list[str] | None = None,
) -> KnowledgeBase:
    """A real KnowledgeBase with a real LiteLLMEmbedder.

    ``initialize`` is stubbed to a no-op so ``kb_registry.register`` doesn't
    open a real vector-db connection — the embedder, its query LRU, and the
    registry caching under test are all genuine.
    """
    kb = KnowledgeBase(name=name, description="d", source_paths=source_paths or [], tenant="tenant-a")
    kb._id = kb_id
    kb._db_backed = True
    kb.updated_at = updated_at

    async def _initialize(*, load_source: bool = True) -> None:
        kb._initialized = True
        if load_source and kb.source_paths:
            kb._source_loaded = True

    kb.initialize = AsyncMock(side_effect=_initialize)  # type: ignore[method-assign]
    return kb


@pytest.fixture()
def _mock_embedding_io(admitted_budget_context):
    """Stub only the provider + budget boundaries of LiteLLMEmbedder.

    Returns the ``aembedding`` call list so a test can assert the query hit
    the provider exactly once across turns.
    """
    aembedding_calls: list[dict] = []

    async def _fake_aembedding(**kwargs):
        aembedding_calls.append(kwargs)
        return MagicMock(data=[{"embedding": [0.1, 0.2, 0.3]} for _ in kwargs["input"]])

    async def _noop_capacity(_tenant_id):
        return None

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
            side_effect=_fake_aembedding,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            side_effect=_noop_capacity,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/text-embedding-3-small")),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.LiteLLMEmbedder._require_embedding_pricing",
            lambda _self_or_cls, _model: None,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.observability.metrics.MetricsClient.get",
            return_value=MagicMock(),
        ),
    ):
        yield aembedding_calls


@pytest.mark.asyncio
async def test_two_retrievals_reuse_cached_kb_and_embedder(monkeypatch, _mock_embedding_io):
    """Turn 2 reuses the same KB + embedder instance; the query embeds once."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    updated_at = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    rows = [_record("kb-1", "KB One", updated_at)]
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(rows)),
    )

    built = _real_kb("kb-1", "KB One", updated_at, source_paths=["https://example.com/docs"])
    load_calls = 0

    async def _load_once(kb_id: str, *, include_unavailable: bool = False):
        nonlocal load_calls
        load_calls += 1
        assert kb_id == "kb-1"
        assert include_unavailable is False
        return built

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load_once))

    # Turn 1
    kbs_turn1 = await retrieval_module._get_available_kbs(["kb-1"])
    assert [kb.id for kb in kbs_turn1] == ["kb-1"]
    assert kbs_turn1[0].updated_at is not None
    await kbs_turn1[0].embedder.embed_query("what is the policy?")

    # Turn 2 — same conversation, same query
    kbs_turn2 = await retrieval_module._get_available_kbs(["kb-1"])
    assert [kb.id for kb in kbs_turn2] == ["kb-1"]
    await kbs_turn2[0].embedder.embed_query("what is the policy?")

    # The KB was constructed once and reused from the registry on turn 2.
    assert load_calls == 1
    assert kbs_turn1[0] is kbs_turn2[0]
    assert kbs_turn1[0].embedder is kbs_turn2[0].embedder
    built.initialize.assert_awaited_once_with(load_source=False)  # type: ignore[attr-defined]
    assert built._source_loaded is False
    # The embedder's per-instance LRU survived the second turn, so the query
    # hit the provider exactly once instead of being re-embedded every turn.
    assert len(_mock_embedding_io) == 1
    assert ("openai/text-embedding-3-small", "what is the policy?") in built.embedder._query_cache


@pytest.mark.asyncio
async def test_load_from_database_hydrates_updated_at(monkeypatch):
    """Production load_from_database must hydrate updated_at for stale checks."""
    created_at = datetime(2026, 5, 16, 11, 0, 0, tzinfo=timezone.utc)
    updated_at = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    record = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        name="KB One",
        description="d",
        config=_db_config(),
        is_public=False,
        created_by_user_id=canonical_test_user_id("auth0|admin"),
        extra_metadata={"source": "test"},
        s3_bucket=None,
        s3_prefix=None,
        created_at=created_at,
        updated_at=updated_at,
        enrichment_completed_at=None,
        available=True,
        source_index_empty=False,
        owner_provider="xplor",
        owner_scope_type="account",
        owner_scope_id="downtown",
    )
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_database", AsyncMock(return_value=_Db([record])))

    kb = await KnowledgeBase.load_from_database(str(record.id))

    assert kb is not None
    assert kb.id == str(record.id)
    assert kb.created_at == created_at
    assert kb.updated_at == updated_at
    assert kb.owner_scope == ScopeRef(provider="xplor", scope_type="account", scope_id="downtown")


@pytest.mark.asyncio
async def test_kb_config_change_invalidates_cached_instance(monkeypatch, _mock_embedding_io):
    """A bumped ``updated_at`` (any KB config change) forces a one-time
    reload+re-register so a stale instance is never served."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    t0 = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    rows = [_record("kb-1", "KB One", t0)]
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(rows)),
    )

    instances: list[KnowledgeBase] = []

    async def _load(kb_id: str, *, include_unavailable: bool = False):
        assert include_unavailable is False
        # Each load reflects the current row's updated_at.
        kb = _real_kb(kb_id, "KB One", rows[0].updated_at)
        instances.append(kb)
        return kb

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load))

    first = (await retrieval_module._get_available_kbs(["kb-1"]))[0]
    first._vector_db = SimpleNamespace(close=AsyncMock())  # type: ignore[attr-defined]

    # No config change → cache hit, same instance, no extra load.
    again = (await retrieval_module._get_available_kbs(["kb-1"]))[0]
    assert again is first
    assert len(instances) == 1

    # Simulate a KB config update bumping the DB-managed updated_at.
    rows[0].updated_at = t0 + timedelta(minutes=5)

    refreshed = (await retrieval_module._get_available_kbs(["kb-1"]))[0]
    assert refreshed is not first
    assert len(instances) == 2
    # The stale instance was evicted from the registry in favor of the fresh one.
    assert kb_registry.get_by_id("kb-1") is refreshed
    first._vector_db.close.assert_awaited_once()  # type: ignore[union-attr]
    first.initialize.assert_awaited_once_with(load_source=False)  # type: ignore[attr-defined]
    refreshed.initialize.assert_awaited_once_with(load_source=False)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_concurrent_cold_runtime_loads_single_flight(monkeypatch):
    """Concurrent cold readers hydrate and connect exactly one KB instance."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )
    updated_at = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    rows = [_record("kb-1", "KB One", updated_at)]
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db(rows)))

    load_started = asyncio.Event()
    release_load = asyncio.Event()
    built = _real_kb("kb-1", "KB One", updated_at, source_paths=["https://example.com/docs"])
    load_calls = 0

    async def _load(_kb_id: str, *, include_unavailable: bool = False):
        nonlocal load_calls
        load_calls += 1
        assert include_unavailable is False
        load_started.set()
        await release_load.wait()
        return built

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load))

    tasks = [asyncio.create_task(kb_lookup.list_knowledge_bases()) for _ in range(8)]
    await load_started.wait()
    release_load.set()
    results = await asyncio.gather(*tasks)

    assert load_calls == 1
    assert all(result == [built] for result in results)
    built.initialize.assert_awaited_once_with(load_source=False)  # type: ignore[attr-defined]
    assert built._source_loaded is False


@pytest.mark.asyncio
async def test_concurrent_stale_runtime_loads_single_flight(monkeypatch):
    """Concurrent stale readers publish one replacement and close the old instance once."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )
    t0 = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    stale = _real_kb("kb-1", "KB One", t0, source_paths=["https://example.com/old"])
    stale._initialized = True
    stale.close = AsyncMock()  # type: ignore[method-assign]
    await kb_registry.register(stale, auto_initialize=False)

    record = _record("kb-1", "KB One", t0 + timedelta(minutes=5))
    load_started = asyncio.Event()
    release_load = asyncio.Event()
    fresh = _real_kb("kb-1", "KB One", record.updated_at, source_paths=["https://example.com/new"])
    load_calls = 0

    async def _load(_kb_id: str, *, include_unavailable: bool = False):
        nonlocal load_calls
        load_calls += 1
        assert include_unavailable is False
        load_started.set()
        await release_load.wait()
        return fresh

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load))

    tasks = [asyncio.create_task(kb_lookup._resolve_record(record, load_source=False)) for _ in range(8)]
    await load_started.wait()
    release_load.set()
    results = await asyncio.gather(*tasks)

    assert load_calls == 1
    assert results == [fresh] * 8
    assert kb_registry.get_by_id("kb-1") is fresh
    fresh.initialize.assert_awaited_once_with(load_source=False)  # type: ignore[attr-defined]
    stale.close.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_source_loading_path_promotes_cached_runtime_instance(monkeypatch):
    """An effectful caller deliberately loads sources after a prior read-only load."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )
    updated_at = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    record = _record("kb-1", "KB One", updated_at)
    built = _real_kb("kb-1", "KB One", updated_at, source_paths=["https://example.com/docs"])
    load = AsyncMock(return_value=built)
    monkeypatch.setattr(KnowledgeBase, "load_from_database", load)

    runtime_kb = await kb_lookup._resolve_record(record, load_source=False)
    source_loaded_kb = await kb_lookup._resolve_record(record, load_source=True)

    assert runtime_kb is built
    assert source_loaded_kb is built
    assert load.await_count == 1
    assert built.initialize.await_args_list == [  # type: ignore[attr-defined]
        call(load_source=False),
        call(load_source=True),
    ]
    assert built._source_loaded is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_paths", "s3_bucket"),
    [
        (["https://example.com/docs"], None),
        ([], "tenant-a-kb-bucket"),
    ],
)
async def test_runtime_registration_connects_source_and_s3_backed_kbs_without_loading_sources(
    source_paths: list[str],
    s3_bucket: str | None,
) -> None:
    """Both persisted source shapes open PGVector without crawling or downloading."""
    kb = KnowledgeBase(name="KB One", description="d", source_paths=source_paths, tenant="tenant-a")
    kb._id = "kb-1"
    kb._db_backed = True
    kb._s3_bucket = s3_bucket
    kb._embedder = SimpleNamespace(initialize=AsyncMock())
    vector_db = SimpleNamespace(document_count=AsyncMock(return_value=0))
    kb._create_vector_db = MagicMock(return_value=vector_db)  # type: ignore[method-assign]
    kb.build_or_load = AsyncMock()  # type: ignore[method-assign]

    await kb_registry.register_runtime(kb)

    assert kb._initialized is True
    assert kb.vector_db is vector_db
    assert kb._search_orchestrator is not None
    assert kb._source_loaded is False
    kb.build_or_load.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_stale_refresh_failure_keeps_cached_kb_registered(monkeypatch, _mock_embedding_io):
    """A transient refresh init failure must not destroy the still-serving cached KB."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    t0 = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    rows = [_record("kb-1", "KB One", t0)]
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(rows)),
    )

    first = _real_kb("kb-1", "KB One", t0)
    first._vector_db = SimpleNamespace(close=AsyncMock())  # type: ignore[attr-defined]
    fresh = _real_kb("kb-1", "KB One", t0 + timedelta(minutes=5))
    fresh._vector_db = SimpleNamespace(close=AsyncMock())  # type: ignore[attr-defined]
    fresh.initialize = AsyncMock(side_effect=TimeoutError("init failed"))  # type: ignore[method-assign]
    loads = [first, fresh]

    async def _load(_kb_id: str, *, include_unavailable: bool = False):
        assert include_unavailable is False
        return loads.pop(0)

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load))

    cached = (await retrieval_module._get_available_kbs(["kb-1"]))[0]
    assert cached is first

    rows[0].updated_at = t0 + timedelta(minutes=5)
    after_failed_refresh = (await retrieval_module._get_available_kbs(["kb-1"]))[0]

    assert after_failed_refresh is first
    assert kb_registry.get_by_id("kb-1") is first
    first._vector_db.close.assert_not_awaited()  # type: ignore[union-attr]
    fresh._vector_db.close.assert_awaited_once()  # type: ignore[union-attr]
    fresh.initialize.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_source_loading_promotion_failure_does_not_serve_runtime_only_cached_kb(monkeypatch):
    """A failed same-record promotion must propagate instead of serving a runtime-only KB."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    t0 = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    cached = _real_kb("kb-1", "KB One", t0, source_paths=["https://example.com/source"])
    cached._initialized = True
    cached.initialize = AsyncMock(side_effect=TimeoutError("source promotion failed"))  # type: ignore[method-assign]
    await kb_registry.register(cached, auto_initialize=False)

    with pytest.raises(TimeoutError, match="source promotion failed"):
        await kb_lookup._resolve_record(_record("kb-1", "KB One", t0), load_source=True)

    assert kb_registry.get_by_id("kb-1") is cached
    assert cached._source_loaded is False
    cached.initialize.assert_awaited_once_with(load_source=True)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_source_loading_failure_does_not_serve_runtime_only_cached_kb(monkeypatch):
    """Effectful callers must not receive a cached KB whose sources were never loaded."""
    t0 = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    cached = _real_kb("kb-1", "KB One", t0, source_paths=["https://example.com/old"])
    cached._initialized = True
    await kb_registry.register(cached, auto_initialize=False)

    record = _record("kb-1", "KB One", t0 + timedelta(minutes=5))
    fresh = _real_kb("kb-1", "KB One", record.updated_at, source_paths=["https://example.com/new"])
    fresh.close = AsyncMock()  # type: ignore[method-assign]
    fresh.initialize = AsyncMock(side_effect=TimeoutError("source load failed"))  # type: ignore[method-assign]
    monkeypatch.setattr(KnowledgeBase, "load_from_database", AsyncMock(return_value=fresh))

    with pytest.raises(TimeoutError, match="source load failed"):
        await kb_lookup._resolve_record(record, load_source=True)

    assert kb_registry.get_by_id("kb-1") is cached
    assert cached._source_loaded is False
    fresh.close.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_cached_kb_with_naive_timestamp_can_still_be_reused(monkeypatch, _mock_embedding_io):
    """Write endpoints may leave cached timestamps naive; stale checks normalize to UTC."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    aware_updated_at = datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc)
    rows = [_record("kb-1", "KB One", aware_updated_at)]
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(rows)),
    )

    built = _real_kb("kb-1", "KB One", aware_updated_at.replace(tzinfo=None))
    load_calls = 0

    async def _load(_kb_id: str, *, include_unavailable: bool = False):
        nonlocal load_calls
        load_calls += 1
        assert include_unavailable is False
        return built

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(_load))

    first = (await retrieval_module._get_available_kbs(["kb-1"]))[0]
    second = (await retrieval_module._get_available_kbs(["kb-1"]))[0]

    assert first is second
    assert load_calls == 1


@pytest.mark.asyncio
async def test_registry_replace_removes_stale_name_alias():
    """Renamed KB refreshes should not leave the old name resolving in the registry."""
    stale = _real_kb("kb-1", "Old Name", datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc))
    fresh = _real_kb("kb-1", "New Name", datetime(2026, 5, 16, 12, 5, 0, tzinfo=timezone.utc))

    await kb_registry.register(stale, auto_initialize=False)
    await kb_registry.replace(stale, fresh, auto_initialize=False)

    assert kb_registry.get_by_id("kb-1") is fresh
    assert kb_registry.get_by_name("New Name") is fresh
    assert kb_registry.get_by_name("Old Name") is None


@pytest.mark.asyncio
async def test_registry_duplicate_names_are_ambiguous_until_one_is_removed():
    first = _real_kb("kb-1", "Parking Policy", datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc))
    second = _real_kb("kb-2", "Parking Policy", datetime(2026, 5, 16, 12, 1, 0, tzinfo=timezone.utc))

    await kb_registry.register(first, auto_initialize=False)
    await kb_registry.register(second, auto_initialize=False)

    assert kb_registry.get_by_id("kb-1") is first
    assert kb_registry.get_by_id("kb-2") is second
    assert kb_registry.get_by_name("Parking Policy") is None

    kb_registry.unregister_if_current(second)

    assert kb_registry.get_by_name("Parking Policy") is first


@pytest.mark.asyncio
async def test_registry_evict_closes_removed_knowledge_base():
    knowledge_base = _real_kb(
        "kb-1",
        "KB One",
        datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc),
    )
    knowledge_base.close = AsyncMock()  # type: ignore[method-assign]
    await kb_registry.register(knowledge_base, auto_initialize=False)

    await kb_registry.evict(knowledge_base.id, knowledge_base.name)

    assert kb_registry.get_by_id(knowledge_base.id) is None
    knowledge_base.close.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_batched_query_embedding_single_provider_call(_mock_embedding_io):
    """LiteLLMEmbedder.embed_queries collapses K queries into one provider
    round trip while keeping the per-query LRU (audit H7)."""
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    queries = ["alpha question", "beta question", "gamma question"]
    out = await embedder.embed_queries(queries)

    assert len(out) == 3
    assert all(vec == [0.1, 0.2, 0.3] for vec in out)
    # One batched aembedding call carrying all three query strings.
    assert len(_mock_embedding_io) == 1
    assert _mock_embedding_io[0]["input"] == queries

    # All three are now cached; a repeat batch makes zero provider calls.
    out2 = await embedder.embed_queries(queries)
    assert out2 == out
    assert len(_mock_embedding_io) == 1


@pytest.mark.asyncio
async def test_batched_query_embedding_fallback_only_retries_uncached_non_empty_misses(monkeypatch):
    """A failed batch call must not send cache hits or blank queries through fallback."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|admin"), is_tenant_admin=True
    )

    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    embedder._query_cache[("openai/text-embedding-3-small", "cached question")] = [0.9, 0.8, 0.7]

    aembedding_calls: list[dict] = []

    async def _fake_aembedding(**kwargs):
        aembedding_calls.append(kwargs)
        if kwargs["input"] == ["miss one", "miss two"]:
            raise ValueError("batch failed")
        return MagicMock(data=[{"embedding": [float(len(aembedding_calls)), 0.2, 0.3]}])

    capacity = AsyncMock(return_value=_BudgetReservationBundle())
    metrics_client = MagicMock()

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
            side_effect=_fake_aembedding,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            capacity,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/text-embedding-3-small")),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.LiteLLMEmbedder._require_embedding_pricing",
            lambda _self_or_cls, _model: None,
        ),
        patch.object(LiteLLMEmbedder, "_safe_record_embedding_usage", new=AsyncMock()),
        patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.observability.metrics.MetricsClient.get", return_value=metrics_client),
    ):
        out = await embedder.embed_queries(["cached question", "  ", "miss one", "miss two"])

    assert out[0] == [0.9, 0.8, 0.7]
    assert out[1] is None
    assert out[2] == [2.0, 0.2, 0.3]
    assert out[3] == [3.0, 0.2, 0.3]

    assert [call["input"] for call in aembedding_calls] == [
        ["miss one", "miss two"],
        ["miss one"],
        ["miss two"],
    ]
    assert capacity.await_count == 3

    cache_metric_tags = [
        call.kwargs["tags"]
        for call in metrics_client.increment.mock_calls
        if call.args and call.args[0] == "embedder.query_cache"
    ]
    assert cache_metric_tags.count(["model:openai/text-embedding-3-small", "outcome:hit"]) == 1
    assert cache_metric_tags.count(["model:openai/text-embedding-3-small", "outcome:miss"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [None, "eval:lease:1"])
async def test_selected_eval_source_failure_is_not_reported_as_empty_catalog(monkeypatch, namespace):
    """A bound source outage is an error, not a successful empty retrieval catalog."""
    from framework.exceptions import ToolError

    error = ToolError("source unavailable", tool_name="retrieval", error_type="SOURCE_UNAVAILABLE")
    rows = [_record("kb-id", "Knowledge", datetime.now(timezone.utc))]
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db(rows)))
    monkeypatch.setattr("framework.evals.knowledge.resolve_knowledge_source", AsyncMock(side_effect=error))
    monkeypatch.setattr("framework.evals.knowledge.knowledge_cache_namespace", lambda: namespace)
    if namespace is None:
        assert await kb_lookup.list_knowledge_bases() == []
    else:
        with pytest.raises(ToolError) as raised:
            await kb_lookup.list_knowledge_bases()
        assert raised.value is error
