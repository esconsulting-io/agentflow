from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.bootstrap.tenant_bootstrap import (
    TenantBootstrapError,
    _assert_tenant_scoped_database,
    _retire_removed_system_skills,
    _sync_prompt_defaults,
    _sync_relationships,
    _sync_resource_catalog,
    _upsert_system_agents,
    bootstrap_tenant,
)
from framework.database.base import PromptBlockData
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.prompts.block_registry import PromptBlockRegistration, prompt_block, prompt_block_registry
from tests.utils.postgresql_helpers import make_postgresql_db


@dataclass
class _ExecResult:
    rowcount: int = 0


# Canonical-shape agent ids: grant resolution refuses non-UUID system agent ids.
MAIN_AGENT_ID = "11111111-1111-4111-8111-111111111111"
CHILD_AGENT_ID = "22222222-2222-4222-8222-222222222222"
NEW_AGENT_ID = "33333333-3333-4333-8333-333333333333"


class _FakeRowsResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def one_or_none(self):
        if len(self._rows) > 1:
            raise AssertionError("Expected at most one row")
        return self.first()

    def scalar(self):
        row = self.first()
        if row is None:
            return None
        if isinstance(row, tuple):
            return row[0]
        return row

    def scalar_one_or_none(self):
        return self.one_or_none()


class _FakePromptSyncSession:
    def __init__(
        self,
        *,
        rows: list[SimpleNamespace],
        insert_rowcounts: list[int],
    ) -> None:
        self._rows = rows
        self._insert_rowcounts = insert_rowcounts
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0
        self._insert_idx = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self.execute_calls.append({"stmt": stmt, "params": params})
        sql = str(stmt)
        if "FROM agents LEFT JOIN prompt_configs" in sql:
            return _FakeRowsResult(self._rows)
        if "SELECT id, name FROM agents" in sql:
            return _FakeRowsResult(self._rows)

        if self._insert_idx >= len(self._insert_rowcounts):
            raise AssertionError("Unexpected INSERT execute call count")
        rowcount = self._insert_rowcounts[self._insert_idx]
        self._insert_idx += 1
        return _ExecResult(rowcount=rowcount)

    async def commit(self):
        self.commit_count += 1


class _FakePromptSnapshotDb:
    def __init__(self, session: _FakePromptSyncSession, blocks: list[PromptBlockData] | None = None) -> None:
        self.session = session
        self.blocks = blocks or []
        self.ensure_calls: list[dict[str, object]] = []

    def async_session_factory(self):
        return self.session

    async def list_prompt_blocks(self, **_kwargs):
        return self.blocks

    async def seed_agent_prompt_snapshot_in_session(self, _session, **kwargs):
        self.ensure_calls.append(kwargs)
        return 1 if kwargs["agent_id"] == NEW_AGENT_ID else 0


@pytest.fixture
def tenant_scope():
    previous_tenant = get_current_tenant()
    set_current_tenant("tenant-a")
    try:
        yield
    finally:
        set_current_tenant(previous_tenant)


class _FakeSessionFactory:
    def __init__(self, session: object) -> None:
        self._session = session

    def __call__(self):
        return self._session


class _FakeRelationshipSyncSession:
    def __init__(self) -> None:
        self.commit_count = 0
        self.deleted_edges: list[dict[str, object]] = []
        self.inserted_edges: list[dict[str, object]] = []
        self.select_params: list[dict[str, object]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        if "pg_advisory_xact_lock" in sql:
            return _FakeRowsResult([])
        if "SELECT name, id FROM agents" in sql:
            self.select_params.append(params)
            return _FakeRowsResult(
                [
                    SimpleNamespace(name="MainAgent", id=MAIN_AGENT_ID),
                    SimpleNamespace(name="ChildAgent", id=CHILD_AGENT_ID),
                ]
            )

        if "INSERT INTO agent_subagents" in sql:
            self.inserted_edges.append(params)
            return _ExecResult(rowcount=1)

        if "SELECT parent_id, child_id FROM agent_subagents" in sql:
            self.select_params.append(params)
            return _FakeRowsResult([SimpleNamespace(parent_id=MAIN_AGENT_ID, child_id=CHILD_AGENT_ID)])

        if "DELETE FROM agent_subagents" in sql:
            self.deleted_edges.append(params)
            return _ExecResult(rowcount=1)

        raise AssertionError(f"Unexpected SQL: {sql}")

    async def commit(self):
        self.commit_count += 1


class _FakeAgentLookupSession:
    def __init__(self, rows: list[object]) -> None:
        self.rows = rows
        self.select_params: list[dict[str, object]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params):
        sql = str(stmt)
        if (
            "SELECT is_system_agent, extra_metadata AS metadata, enable_reflection, "
            "max_reflection_attempts, reflection_model, reflection_criteria FROM agents" not in sql
        ):
            raise AssertionError(f"Unexpected SQL: {sql}")
        self.select_params.append(params)
        return _FakeRowsResult(self.rows)


class _FakeExistingAgentSession:
    def __init__(self, row: SimpleNamespace) -> None:
        self.row = row
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        if "pg_advisory_xact_lock" in str(stmt):
            return _FakeRowsResult([])
        return _FakeRowsResult([self.row])

    async def commit(self):
        self.commit_count += 1


class _FakeAgentUpsertDb:
    def __init__(self, rows: list[object]) -> None:
        self.lookup_session = _FakeAgentLookupSession(rows)
        self.async_session_factory = _FakeSessionFactory(self.lookup_session)
        self.upserts: list[dict[str, object]] = []
        self.clear_none_key_sets: list[set[str] | None] = []

    async def get_agent_by_name(self, _name: str):
        raise AssertionError("bootstrap should not hydrate AgentConfig via get_agent_by_name before upsert")

    async def upsert_agent(self, agent_data: dict[str, object], *, clear_none_keys: set[str] | None = None):
        self.upserts.append(agent_data)
        self.clear_none_key_sets.append(clear_none_keys)
        return SimpleNamespace(**agent_data)


class _ModelDumpConfig:
    def __init__(self, **payload: object) -> None:
        self.payload = payload

    def model_dump(self):
        return dict(self.payload)


class _FakeResourceCatalogSession:
    def __init__(self) -> None:
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def commit(self):
        self.commit_count += 1

    async def execute(self, stmt, params):
        self.execute_calls.append({"stmt": stmt, "params": params})
        sql = str(stmt)
        if "SELECT name, id FROM agents" in sql:
            return _FakeRowsResult([SimpleNamespace(name="MainAgent", id=MAIN_AGENT_ID)])
        if "WITH stale AS" in sql and "UPDATE skills" in sql:
            return _FakeRowsResult([0])
        raise AssertionError(f"Unexpected SQL: {sql}")


class _FakeResourceCatalogDb:
    def __init__(self, session: _FakeResourceCatalogSession) -> None:
        self.config = SimpleNamespace(connection_string="postgresql+asyncpg://user:pass@localhost/tenant-a")
        self.async_session_factory = _FakeSessionFactory(session)
        self.skills: list[dict[str, object]] = []
        self.artifacts: list[dict[str, object]] = []
        self.skill_assignments: list[tuple[str, str]] = []
        self.artifact_assignments: list[tuple[str, str]] = []
        self.conflicting_skill_ids: set[str] = set()
        self.conflicting_artifact_ids: set[str] = set()

    async def upsert_db_skill(self, **kwargs):
        if kwargs["id"] in self.conflicting_skill_ids:
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23505"))
        self.skills.append(kwargs)

    async def upsert_db_artifact(self, **kwargs):
        if kwargs["id"] in self.conflicting_artifact_ids:
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23505"))
        self.artifacts.append(kwargs)

    async def assign_default_resources_if_absent(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
    ):
        self.skill_assignments.extend(skill_assignments)
        self.artifact_assignments.extend(artifact_assignments)
        return len(skill_assignments), len(artifact_assignments)


class _FakeRetireSystemSkillsSession:
    def __init__(self) -> None:
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params):
        self.execute_calls.append({"stmt": stmt, "params": params})
        return _FakeRowsResult([(2, 1)])

    async def commit(self):
        self.commit_count += 1


@pytest.mark.asyncio
async def test_upsert_system_agents_uses_lightweight_name_lookup_before_reconciling(monkeypatch):
    class _ConfiguredAgent:
        _agent_config = _ModelDumpConfig(
            id="agent-system-1",
            description="System agent",
            llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0, "max_tokens": 20480},
            label="Desired Label",
        )

    fake_db = _FakeAgentUpsertDb(
        [
            SimpleNamespace(
                is_system_agent=True,
                metadata={"tenant_label": "preserved"},
                llm_config={"model": "openai/gpt-5.5-mini", "temperature": 0.0, "max_tokens": 20480},
                enable_reflection=True,
                max_reflection_attempts=4,
                reflection_model="openai/gpt-5.4",
                reflection_criteria="Always cite the source table.",
            )
        ]
    )
    with monkeypatch.context() as patcher:
        patcher.setattr(
            "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
            lambda: {"ToolAgent": _ConfiguredAgent},
        )
        upserted = await _upsert_system_agents(fake_db)

    assert upserted == 1
    assert fake_db.lookup_session.select_params == [{"name": "ToolAgent"}]
    assert len(fake_db.upserts) == 1
    assert fake_db.upserts[0]["agent_id"] == "agent-system-1"
    assert fake_db.upserts[0]["llm_config"] == {
        "model": "openai/gpt-5.4-mini",
        "temperature": 0.0,
        "max_tokens": 20480,
    }
    assert fake_db.upserts[0]["enable_reflection"] is True
    assert fake_db.upserts[0]["max_reflection_attempts"] == 4
    assert fake_db.upserts[0]["reflection_model"] == "openai/gpt-5.4"
    assert fake_db.upserts[0]["reflection_criteria"] == "Always cite the source table."
    assert fake_db.upserts[0]["metadata"] == {"tenant_label": "preserved", "label": "Desired Label"}
    # Blocks-only agents carry no clearable free-text prompt fields.
    assert fake_db.clear_none_key_sets == [None]


@pytest.mark.asyncio
async def test_upsert_agent_clear_none_keys_reaches_real_apply_updates():
    existing = SimpleNamespace(
        id="314c9222-262c-4110-822f-f81e34b7859f",
        name="MainAgent",
        system_prompt="stale prompt",
        custom_instructions="tenant note",
        updated_at=None,
    )
    session = _FakeExistingAgentSession(existing)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)
    db._agent_to_data = lambda row: row  # type: ignore[method-assign]

    result = await db.upsert_agent(
        {
            "name": "MainAgent",
            "system_prompt": None,
            "custom_instructions": None,
        },
        clear_none_keys={"system_prompt"},
    )

    assert result is existing
    assert existing.system_prompt is None
    assert existing.custom_instructions == "tenant note"
    assert session.commit_count == 1


@pytest.mark.asyncio
async def test_upsert_agent_rejects_non_set_clear_none_keys():
    db = make_postgresql_db()

    with pytest.raises(TypeError, match=r"clear_none_keys must be a set\[str\]"):
        await db.upsert_agent({"name": "MainAgent"}, clear_none_keys="true")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_upsert_system_agents_preserves_user_agent_name_collision(monkeypatch):
    class _ConfiguredAgent:
        _agent_config = _ModelDumpConfig(
            id="agent-system-1",
            description="System agent",
            llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
        )

    fake_db = _FakeAgentUpsertDb(
        [
            SimpleNamespace(
                id="agent-user-1",
                name="ToolAgent",
                is_system_agent=False,
                extra_metadata=None,
            )
        ]
    )
    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"ToolAgent": _ConfiguredAgent},
    )

    upserted = await _upsert_system_agents(fake_db)

    assert upserted == 0
    assert fake_db.upserts == []


@pytest.mark.asyncio
async def test_sync_prompt_defaults_snapshots_all_active_agents_without_shared_authority(monkeypatch, tenant_scope):
    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="MainAgent",
                id="agent-system",
                is_system_agent=True,
                block_ids=["saved_system"],
                configuration_source="tenant_custom",
            ),
            SimpleNamespace(
                name="User Agent",
                id=NEW_AGENT_ID,
                is_system_agent=False,
                block_ids=None,
                configuration_source=None,
            ),
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session)

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _ConfiguredAgent},
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.build_agent_prompt_block_catalog",
        lambda **kwargs: [kwargs["agent_name"]],
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.default_prompt_block_ids",
        lambda _catalog, **_kwargs: ["default_user_agent"],
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.prompt_block_snapshots",
        lambda catalog, selected: [{"block_id": selected[0], "agent": catalog[0], "selected": selected}],
    )
    invalidate_prompt_block_caches = AsyncMock()
    monkeypatch.setattr(
        "framework.services.prompt_config_service.invalidate_prompt_block_caches",
        invalidate_prompt_block_caches,
    )

    seeded = await _sync_prompt_defaults(fake_db)

    assert seeded == 1
    assert fake_session.commit_count == 1
    assert len(fake_session.execute_calls) == 1
    assert "ORDER BY agents.id" in str(fake_session.execute_calls[0]["stmt"])
    assert [call["agent_id"] for call in fake_db.ensure_calls] == ["agent-system", NEW_AGENT_ID]
    assert fake_db.ensure_calls[0]["block_ids"] == ["saved_system"]
    assert fake_db.ensure_calls[1]["block_ids"] == ["default_user_agent"]
    assert fake_db.ensure_calls[0]["configuration_source"] == "tenant_custom"
    assert fake_db.ensure_calls[1]["configuration_source"] == "system_default"
    invalidate_prompt_block_caches.assert_awaited_once_with(
        {"saved_system", "default_user_agent"},
        tenant_name="tenant-a",
    )


@pytest.mark.asyncio
async def test_sync_prompt_defaults_preserves_existing_composition(monkeypatch, tenant_scope):
    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="MainAgent",
                id="agent-system",
                is_system_agent=True,
                block_ids=["saved_role"],
                configuration_source="tenant_custom",
            )
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session)

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _ConfiguredAgent},
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.build_agent_prompt_block_catalog",
        lambda **_kwargs: ["catalog"],
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.prompt_block_snapshots",
        lambda _catalog, selected: [{"block_id": selected[0], "selected": selected}],
    )

    seeded = await _sync_prompt_defaults(fake_db)

    assert seeded == 0
    assert fake_db.ensure_calls[0]["block_ids"] == ["saved_role"]
    assert fake_db.ensure_calls[0]["snapshot_blocks"] == [{"block_id": "saved_role", "selected": ["saved_role"]}]


@pytest.mark.asyncio
async def test_sync_prompt_defaults_converges_system_default_composition(monkeypatch, tenant_scope):
    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="User Agent",
                id="agent-system",
                is_system_agent=False,
                block_ids=["legacy_default"],
                configuration_source="system_default",
            )
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session)
    monkeypatch.setattr(
        "framework.prompts.catalog.build_agent_prompt_block_catalog",
        lambda **_kwargs: ["catalog"],
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.default_prompt_block_ids",
        lambda _catalog, **_kwargs: ["neutral_default"],
    )
    monkeypatch.setattr(
        "framework.prompts.catalog.prompt_block_snapshots",
        lambda _catalog, selected: [{"block_id": selected[0]}],
    )

    await _sync_prompt_defaults(fake_db)

    assert fake_db.ensure_calls[0]["block_ids"] == ["neutral_default"]
    assert fake_db.ensure_calls[0]["snapshot_blocks"] == [{"block_id": "neutral_default"}]


@pytest.mark.asyncio
async def test_sync_prompt_defaults_honors_tenant_prompt_block_overrides(monkeypatch, tenant_scope):
    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    prompt_block_snapshot = dict(prompt_block_registry._blocks)

    @prompt_block(name="disabled_context", agents=["MainAgent"], configurable=True)
    async def disabled_context() -> str:
        return "disabled"

    now = datetime(2026, 1, 1)
    disabled_dynamic_block = PromptBlockData(
        id="prompt-block-disabled-context",
        name="disabled_context",
        description="Disabled tenant context",
        message="system",
        type="dynamic",
        mode="cached",
        scope="conversation",
        tags=[],
        order=10,
        ttl=None,
        agents=["MainAgent"],
        body=None,
        enabled=False,
        created_at=now,
        updated_at=now,
    )
    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="MainAgent",
                id=NEW_AGENT_ID,
                is_system_agent=True,
                block_ids=None,
                configuration_source=None,
            )
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session, [disabled_dynamic_block])

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _ConfiguredAgent},
    )
    try:
        seeded = await _sync_prompt_defaults(fake_db)

        assert seeded == 1
        assert fake_db.ensure_calls[0]["agent_id"] == NEW_AGENT_ID
        assert "disabled_context" not in fake_db.ensure_calls[0]["block_ids"]
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


@pytest.mark.asyncio
async def test_sync_prompt_defaults_reseeds_agent_scoped_static_block_for_system_default_row(monkeypatch, tenant_scope):
    """A static block registered with ``agents=["MainAgent"]`` joins MainAgent's
    ``system_default`` composition on re-sync, positioned by its registered
    ``order`` (20) ahead of ``execution_protocol`` (order 50) — the exact gap
    this fix closes: static agent-scoped blocks are ``configurable`` by
    default, so ``project_prompt_block_ids`` never re-inserts them on its
    own; a seeded ``block_ids`` list must name them explicitly.
    """

    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agent_scoped_extra",
            content="Agent-scoped extra content",
            agents=["MainAgent"],
            configurable=True,
            order=20,
        )
    )

    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="MainAgent",
                id=NEW_AGENT_ID,
                is_system_agent=True,
                block_ids=None,
                configuration_source=None,
            )
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session)

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _ConfiguredAgent},
    )
    try:
        seeded = await _sync_prompt_defaults(fake_db)

        assert seeded == 1
        block_ids = fake_db.ensure_calls[0]["block_ids"]
        assert "agent_scoped_extra" in block_ids
        assert block_ids.index("agent_scoped_extra") < block_ids.index("execution_protocol")
        assert fake_db.ensure_calls[0]["configuration_source"] == "system_default"
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


@pytest.mark.asyncio
async def test_sync_prompt_defaults_leaves_tenant_authored_row_untouched_by_new_agent_scoped_block(
    monkeypatch, tenant_scope
):
    """A ``tenant_custom`` row's saved composition is not re-derived — it must
    not silently gain a newly-registered agent-scoped block just because the
    block now targets that agent.
    """

    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agent_scoped_extra",
            content="Agent-scoped extra content",
            agents=["MainAgent"],
            configurable=True,
            order=20,
        )
    )

    saved_block_ids = ["execution_protocol", "communication"]
    fake_session = _FakePromptSyncSession(
        rows=[
            SimpleNamespace(
                name="MainAgent",
                id=NEW_AGENT_ID,
                is_system_agent=True,
                block_ids=list(saved_block_ids),
                configuration_source="tenant_custom",
            )
        ],
        insert_rowcounts=[],
    )
    fake_db = _FakePromptSnapshotDb(fake_session)

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _ConfiguredAgent},
    )
    try:
        await _sync_prompt_defaults(fake_db)

        assert fake_db.ensure_calls[0]["block_ids"] == saved_block_ids
        assert fake_db.ensure_calls[0]["configuration_source"] == "tenant_custom"
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


@pytest.mark.asyncio
async def test_bootstrap_tenant_blocks_when_prompt_snapshot_sync_fails():
    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("prompt default write failed")

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _boom),
        patch("framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs", _ok_int),
        # bootstrap_tenant resolves tenant-scoped KB specs before catalog sync.
        # Stub the seed-template path to keep this isolated unit test focused on
        # prompt-default error handling.
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
        pytest.raises(TenantBootstrapError) as excinfo,
    ):
        await bootstrap_tenant(_FakeDb())

    result = excinfo.value.result
    assert result.agents_upserted == 1
    assert result.orphans_deleted == 1
    assert result.relationships_synced == 1
    assert result.tools_synced == 1
    assert result.kbs_synced == 2
    assert result.counts_updated == 1
    assert result.prompt_defaults_seeded == 0
    assert any("Prompt snapshot sync failed: prompt default write failed" in error for error in result.errors)


@pytest.mark.asyncio
async def test_bootstrap_tenant_raises_on_agent_upsert_errors():
    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("agent write failed")

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _boom),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs", _ok_int),
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
        pytest.raises(TenantBootstrapError) as excinfo,
    ):
        await bootstrap_tenant(_FakeDb())

    result = excinfo.value.result
    assert any("Agent upsert failed: agent write failed" in err for err in result.errors)


@pytest.mark.asyncio
async def test_bootstrap_tenant_treats_scheduled_job_seed_runtime_error_as_hard_failure():
    """A RuntimeError from scheduled-job seeding (e.g. missing tenant context) is a
    contract failure that must block bootstrap, not degrade to a warning."""

    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    async def _seed_boom(*_args, **_kwargs):
        raise RuntimeError("Cannot seed scheduled jobs without a current tenant")

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs", _seed_boom),
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
        pytest.raises(TenantBootstrapError) as excinfo,
    ):
        await bootstrap_tenant(_FakeDb())

    result = excinfo.value.result
    assert any("Scheduled job seed failed" in err for err in result.errors)
    assert not any("Scheduled job seed failed" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_bootstrap_tenant_treats_scheduled_job_seed_infra_error_as_warning():
    """A transient infra error (OSError) from scheduled-job seeding degrades to a
    warning so bootstrap still succeeds and the next run retries."""

    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    async def _seed_infra_boom(*_args, **_kwargs):
        raise OSError("connection reset")

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs", _seed_infra_boom),
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
    ):
        result = await bootstrap_tenant(_FakeDb())

    assert result.errors == []
    assert any("Scheduled job seed failed: connection reset" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_bootstrap_tenant_syncs_tools_before_counts():
    class _FakeDb:
        pass

    calls: list[str] = []

    async def _ok_int(name: str, value: int):
        calls.append(name)
        return value

    async def _ok_pair(*_args, **_kwargs):
        calls.append("resources")
        return 1, 1

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", lambda *_a, **_k: _ok_int("agents", 1)),
        patch(
            "framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents",
            lambda *_a, **_k: _ok_int("orphans", 1),
        ),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", lambda *_a, **_k: _ok_int("rels", 1)),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", lambda *_a, **_k: _ok_int("tools", 7)),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch(
            "framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog",
            lambda *_a, **_k: _ok_int("guardrails", 3),
        ),
        patch(
            "framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts",
            lambda *_a, **_k: _ok_int("counts", 1),
        ),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", lambda *_a, **_k: _ok_int("prompts", 1)),
        patch(
            "framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs",
            lambda *_a, **_k: _ok_int("scheduled", 1),
        ),
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 1}),
        ),
    ):
        result = await bootstrap_tenant(_FakeDb())

    assert result.tools_synced == 7
    assert calls.index("tools") < calls.index("counts")


@pytest.mark.asyncio
async def test_sync_relationships_prunes_stale_edge_when_subagent_has_no_parents(monkeypatch):
    from framework.agents.sub_agent import SubAgent

    class _MainAgent:
        pass

    class _ChildAgent(SubAgent):
        _parent_agent_names: list[str] = []

    fake_session = _FakeRelationshipSyncSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _MainAgent, "ChildAgent": _ChildAgent},
    )

    synced = await _sync_relationships(fake_db)

    assert synced == 0
    assert fake_session.inserted_edges == []
    assert fake_session.deleted_edges == [{"parent_id": MAIN_AGENT_ID, "child_id": CHILD_AGENT_ID}]
    assert fake_session.commit_count == 1


@pytest.mark.asyncio
async def test_sync_relationships_includes_extension_defaults(monkeypatch):
    from framework.agents.sub_agent import SubAgent
    from framework.extensions import register_agent_relationship_defaults
    from framework.extensions.contributions import extension_contribution_registry

    class _MainAgent:
        pass

    class _ChildAgent(SubAgent):
        _parent_agent_names: list[str] = []

    fake_session = _FakeRelationshipSyncSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))
    snapshot = extension_contribution_registry.snapshot()
    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {"MainAgent": _MainAgent, "ChildAgent": _ChildAgent},
    )
    try:
        register_agent_relationship_defaults("MainAgent", {"ChildAgent"})
        synced = await _sync_relationships(fake_db)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert synced == 1
    assert fake_session.inserted_edges == [{"parent_id": MAIN_AGENT_ID, "child_id": CHILD_AGENT_ID}]
    assert fake_session.deleted_edges == []
    assert fake_session.commit_count == 1


def test_tenant_scoped_database_guard_rejects_mismatched_database():
    set_current_tenant("tenant-a")
    try:
        fake_db = SimpleNamespace(
            config=SimpleNamespace(connection_string="postgresql+asyncpg://user:pass@localhost/tenant-b")
        )

        with pytest.raises(RuntimeError, match="tenant-b"):
            _assert_tenant_scoped_database(fake_db)
    finally:
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_sync_resource_catalog_agent_lookup_pins_current_tenant_database(monkeypatch):
    fake_session = _FakeResourceCatalogSession()
    fake_db = _FakeResourceCatalogDb(fake_session)
    skill_default = SimpleNamespace(
        id="skill-1",
        name="Revenue Skill",
        description="Skill body",
        body="Do the thing",
        files=[],
        tags=["revenue"],
        required_tools=[],
        default_agents=["MainAgent"],
        # Match the real ``SkillDefault`` shape since
        # ``_sync_resource_catalog`` filters on this flag before rendering.
        is_templated=False,
    )
    artifact_default = SimpleNamespace(
        id="artifact-1",
        name="Revenue Artifact",
        description="Artifact body",
        body="Render the thing",
        label="Revenue",
        icon="book",
        default_status="draft",
        in_progress_status="streaming",
        actions=[],
        requires_review=False,
        review_resolves_on=(),
        supports_streaming=False,
        display_mode="inline",
        summarizer_name=None,
        default_agents=["MainAgent"],
    )

    monkeypatch.setattr("framework.skills.defaults.load_skill_defaults", lambda **_kwargs: [skill_default])
    monkeypatch.setattr("framework.artifacts.defaults.load_artifact_defaults", lambda **_kwargs: [artifact_default])

    set_current_tenant("tenant-a")
    try:
        synced = await _sync_resource_catalog(fake_db)
    finally:
        set_current_tenant(None)

    assert synced == (1, 1)
    assert "current_database() = :tenant_id" in str(fake_session.execute_calls[0]["stmt"])
    assert fake_session.execute_calls[0]["params"] == {
        "names": ["MainAgent"],
        "tenant_id": "tenant-a",
    }
    assert fake_db.skill_assignments == [(MAIN_AGENT_ID, "skill-1")]
    assert fake_db.artifact_assignments == [(MAIN_AGENT_ID, "artifact-1")]


@pytest.mark.asyncio
async def test_sync_resource_catalog_applies_extension_agent_artifact_default(monkeypatch):
    from framework.extensions.contributions import extension_contribution_registry

    fake_session = _FakeResourceCatalogSession()
    fake_db = _FakeResourceCatalogDb(fake_session)
    artifact_default = SimpleNamespace(
        id="artifact-warehouse",
        name="warehouse_query_result",
        description="Warehouse query result",
        body="Render query rows",
        label="Query result",
        icon="table_cells",
        default_status="loaded",
        in_progress_status="querying",
        actions=[],
        requires_review=False,
        review_resolves_on=(),
        supports_streaming=False,
        display_mode="panel",
        summarizer_name="warehouse_query_result",
        default_agents=[],
    )
    monkeypatch.setattr("framework.skills.defaults.load_skill_defaults", lambda **_kwargs: [])
    monkeypatch.setattr("framework.artifacts.defaults.load_artifact_defaults", lambda **_kwargs: [artifact_default])

    snapshot = extension_contribution_registry.snapshot()
    extension_contribution_registry.register_agent_artifact_defaults("MainAgent", ["warehouse_query_result"])
    set_current_tenant("tenant-a")
    try:
        synced = await _sync_resource_catalog(fake_db)
    finally:
        set_current_tenant(None)
        extension_contribution_registry.restore(snapshot)

    assert synced == (0, 1)
    assert fake_db.artifact_assignments == [(MAIN_AGENT_ID, "artifact-warehouse")]


@pytest.mark.asyncio
async def test_retire_removed_system_skills_deactivates_only_bootstrap_owned_rows():
    fake_session = _FakeRetireSystemSkillsSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    retired = await _retire_removed_system_skills(fake_db, active_skill_ids=["skill-live"])

    assert retired == 2
    assert fake_session.commit_count == 1
    assert fake_session.execute_calls[0]["params"] == {"active_skill_ids": ["skill-live"]}
    sql = str(fake_session.execute_calls[0]["stmt"])
    assert "WHERE is_system_skill = true" in sql
    assert "AND is_active = true" in sql
    assert "cardinality(CAST(:active_skill_ids AS uuid[])) > 0" in sql
    assert "id = ANY(CAST(:active_skill_ids AS uuid[]))" in sql
    assert "UPDATE agent_skills" in sql


@pytest.mark.asyncio
async def test_retire_removed_system_skills_skips_empty_active_skill_ids():
    fake_session = _FakeRetireSystemSkillsSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    retired = await _retire_removed_system_skills(fake_db, active_skill_ids=[])

    assert retired == 0
    assert fake_session.execute_calls == []
    assert fake_session.commit_count == 0


@pytest.mark.asyncio
async def test_sync_resource_catalog_skips_name_collisions_without_granting_defaults(monkeypatch):
    fake_session = _FakeResourceCatalogSession()
    fake_db = _FakeResourceCatalogDb(fake_session)
    fake_db.conflicting_skill_ids.add("skill-conflict")
    fake_db.conflicting_artifact_ids.add("artifact-conflict")

    skill_defaults = [
        SimpleNamespace(
            id="skill-ok",
            name="Revenue Skill",
            description="Skill body",
            body="Do the thing",
            files=[],
            tags=["revenue"],
            required_tools=[],
            default_agents=["MainAgent"],
            is_templated=False,
        ),
        SimpleNamespace(
            id="skill-conflict",
            name="Tenant Skill",
            description="Conflicting skill",
            body="Do something else",
            files=[],
            tags=[],
            required_tools=[],
            default_agents=["MainAgent"],
            is_templated=False,
        ),
    ]
    artifact_defaults = [
        SimpleNamespace(
            id="artifact-ok",
            name="Revenue Artifact",
            description="Artifact body",
            body="Render the thing",
            label="Revenue",
            icon="book",
            default_status="draft",
            in_progress_status="streaming",
            actions=[],
            requires_review=False,
            review_resolves_on=(),
            supports_streaming=False,
            display_mode="inline",
            summarizer_name=None,
            default_agents=["MainAgent"],
        ),
        SimpleNamespace(
            id="artifact-conflict",
            name="Tenant Artifact",
            description="Conflicting artifact",
            body="Render something else",
            label="Tenant",
            icon="sparkles",
            default_status="draft",
            in_progress_status="",
            actions=[],
            requires_review=False,
            review_resolves_on=(),
            supports_streaming=True,
            display_mode="panel",
            summarizer_name=None,
            default_agents=["MainAgent"],
        ),
    ]

    monkeypatch.setattr("framework.skills.defaults.load_skill_defaults", lambda **_kwargs: skill_defaults)
    monkeypatch.setattr("framework.artifacts.defaults.load_artifact_defaults", lambda **_kwargs: artifact_defaults)

    set_current_tenant("tenant-a")
    try:
        synced = await _sync_resource_catalog(fake_db)
    finally:
        set_current_tenant(None)

    assert synced == (1, 1)
    assert [row["id"] for row in fake_db.skills] == ["skill-ok"]
    assert [row["id"] for row in fake_db.artifacts] == ["artifact-ok"]
    assert fake_db.skill_assignments == [(MAIN_AGENT_ID, "skill-ok")]
    assert fake_db.artifact_assignments == [(MAIN_AGENT_ID, "artifact-ok")]


@pytest.mark.asyncio
async def test_bootstrap_tenant_survives_a_failing_reserved_name_check():
    """A reporting-only collision probe must never block tenant bootstrap."""

    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    async def _probe_boom(*_args, **_kwargs):
        raise AttributeError("agents probe unavailable")

    with (
        patch("framework.bootstrap.tenant_bootstrap.AgentFactory.ensure_implementations_registered", lambda: None),
        patch("framework.bootstrap.tenant_bootstrap._assert_tenant_scoped_database", lambda _db: None),
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._report_reserved_attribution_name_collisions", _probe_boom),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_tenant_tools", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_guardrail_catalog", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_sub_agent_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._seed_scheduled_jobs", _ok_int),
        patch("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", new=AsyncMock(return_value=[])),
        patch("framework.bootstrap.seed_kbs.apply_seed_kbs", new=lambda _: None),
        patch(
            "framework.knowledge.system_kbs.sync_system_kb_catalog",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
    ):
        result = await bootstrap_tenant(_FakeDb())

    assert result.errors == []
    assert result.reserved_name_collisions == 0
    assert any("Reserved attribution name check failed: agents probe unavailable" in w for w in result.warnings)
