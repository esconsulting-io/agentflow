"""Prompt authority transition contract tests.

The fake session executes the real ``PromptAuthorityService`` queries against
in-memory ORM rows, so import/status behavior (idempotency, dispositions,
validation rollback, cache invalidation) is exercised end to end.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
import uuid

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList

from app.endpoints import prompts as prompts_endpoint, subagents
from framework.database.migration_models import Agent, PromptBlock, PromptConfig, PromptLegacyDisposition
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_registry, static_block
from framework.prompts.builder.prompt_builder import PromptBuilder
from framework.prompts.catalog import build_prompt_block_catalog
from framework.prompts.errors import PromptBlockContractError
import framework.services.prompt_authority_service as authority_module
from framework.services.prompt_authority_service import (
    LEGACY_CUSTOM_BLOCK_NAME,
    LEGACY_SYSTEM_BLOCK_NAME,
    PromptAuthorityService,
    PromptAuthorityTransitionError,
    _import_composition,
)
from framework.services.prompt_config_service import PromptConfigService

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_NOW = datetime(2026, 7, 13, 12, 0)


# =============================================================================
# In-memory session harness
# =============================================================================


def _clause_value(right: Any) -> Any:
    name = type(right).__name__
    if name == "Null":
        return None
    if name == "True_":
        return True
    if name == "False_":
        return False
    return right.value


def _matches(obj: Any, clause: Any) -> bool:
    if clause is None:
        return True
    if isinstance(clause, BooleanClauseList):
        return all(_matches(obj, element) for element in clause.clauses)
    actual = getattr(obj, clause.left.key)
    expected = _clause_value(clause.right)
    if clause.operator in (operators.eq, operators.is_):
        return actual == expected
    raise AssertionError(f"Unsupported operator in fake session: {clause.operator}")


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        assert len(self._rows) <= 1, "scalar_one_or_none matched multiple rows"
        return self._rows[0] if self._rows else None


class _Store:
    def __init__(self) -> None:
        self.rows: dict[type, list[Any]] = {
            Agent: [],
            PromptConfig: [],
            PromptBlock: [],
            PromptLegacyDisposition: [],
        }

    def rows_for(self, entity: type) -> list[Any]:
        return self.rows[entity]


def _attr_snapshot(obj: Any) -> dict[str, Any]:
    return {key: value for key, value in vars(obj).items() if key != "_sa_instance_state"}


class _FakeSession:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.commit_count = 0

    async def __aenter__(self) -> _FakeSession:
        self._snapshot = {
            entity: [(obj, _attr_snapshot(obj)) for obj in rows] for entity, rows in self.store.rows.items()
        }
        self._committed = False
        return self

    async def __aexit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if exc_type is None or self._committed:
            return
        for entity, snapshot_rows in self._snapshot.items():
            self.store.rows[entity] = [obj for obj, _attrs in snapshot_rows]
            for obj, attrs in snapshot_rows:
                for key, value in attrs.items():
                    setattr(obj, key, value)

    async def execute(self, stmt: Any) -> _Result:
        entity = stmt.column_descriptions[0]["entity"]
        return _Result([obj for obj in self.store.rows_for(entity) if _matches(obj, stmt.whereclause)])

    async def get(self, entity: type, primary_key: Any) -> Any:
        return next((obj for obj in self.store.rows_for(entity) if obj.id == primary_key), None)

    def add(self, obj: Any) -> None:
        self.store.rows_for(type(obj)).append(obj)

    async def delete(self, obj: Any) -> None:
        self.store.rows_for(type(obj)).remove(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self._committed = True
        self.commit_count += 1


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake_store = _Store()
    db = SimpleNamespace(async_session_factory=lambda: _FakeSession(fake_store))

    async def fake_get_database() -> SimpleNamespace:
        return db

    monkeypatch.setattr(authority_module, "get_database", fake_get_database)
    monkeypatch.setattr(authority_module, "get_current_tenant", lambda: None)
    return fake_store


def _agent(**overrides: Any) -> Agent:
    values: dict[str, Any] = {
        "id": "agent-1",
        "name": "AuthorityAgent",
        "prompt_authority": "legacy",
        "system_prompt": None,
        "custom_instructions": None,
        "is_system_agent": False,
        "is_active": True,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    values.update(overrides)
    return Agent(**values)


def _tenant_config(**overrides: Any) -> PromptConfig:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "agent_id": "agent-1",
        "user_id": None,
        "block_ids": [],
        "custom_instructions": None,
        "configuration_source": "tenant_custom",
        "revision": 3,
        "created_by_user_id": "admin-old",
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    values.update(overrides)
    return PromptConfig(**values)


def _owned_block(name: str, **overrides: Any) -> PromptBlock:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": name,
        "description": f"{name} description",
        "message": "system",
        "block_type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order_index": 10,
        "ttl": None,
        "agents": [],
        "owner_agent_id": "agent-1",
        "origin_key": None,
        "body": f"{name} body",
        "previous": None,
        "enabled": True,
        "revision": 1,
        "created_by_user_id": "admin-old",
        "created_at": _NOW,
        "updated_at": _NOW,
        "is_active": True,
    }
    values.update(overrides)
    return PromptBlock(**values)


def _blocks_named(store: _Store, name: str) -> list[PromptBlock]:
    return [block for block in store.rows_for(PromptBlock) if block.name == name]


# =============================================================================
# import_legacy / get_status execution
# =============================================================================


@pytest.mark.asyncio
async def test_import_strips_whitespace_and_archives_dispositions(store: _Store) -> None:
    agent = _agent(system_prompt="  You are the legacy agent. \n")
    config = _tenant_config()
    store.rows_for(Agent).append(agent)
    store.rows_for(PromptConfig).append(config)

    result = await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")

    assert agent.prompt_authority == "blocks"
    assert agent.system_prompt is None
    assert agent.custom_instructions is None

    (system_block,) = _blocks_named(store, LEGACY_SYSTEM_BLOCK_NAME)
    assert system_block.body == "You are the legacy agent."
    assert system_block.origin_key == "legacy.system_prompt"
    assert not _blocks_named(store, LEGACY_CUSTOM_BLOCK_NAME)

    (new_config,) = store.rows_for(PromptConfig)
    assert new_config is not config
    assert new_config.revision == 1
    assert LEGACY_SYSTEM_BLOCK_NAME in new_config.block_ids
    assert new_config.custom_instructions is None

    dispositions = {(row.source_kind, row.disposition) for row in store.rows_for(PromptLegacyDisposition)}
    assert dispositions == {
        ("tenant_prompt_config", "archived"),
        ("agent_system_prompt", "materialized"),
        ("agent_custom_instructions", "skipped"),
    }
    archived = next(row for row in store.rows_for(PromptLegacyDisposition) if row.source_kind == "tenant_prompt_config")
    assert archived.payload["block_ids"] == []
    assert archived.payload["revision"] == 3
    assert archived.imported_block_ids == [LEGACY_SYSTEM_BLOCK_NAME]
    materialized = next(
        row for row in store.rows_for(PromptLegacyDisposition) if row.source_kind == "agent_system_prompt"
    )
    assert materialized.payload["value"] == "  You are the legacy agent. \n"

    assert result["imported"] is True
    assert result["prompt_authority"] == "blocks"
    assert result["will_activate_dormant_system_prompt"] is True
    assert result["imported_block_ids"] == [LEGACY_SYSTEM_BLOCK_NAME]


@pytest.mark.asyncio
async def test_second_import_is_idempotent(store: _Store) -> None:
    agent = _agent(system_prompt="Legacy prompt")
    store.rows_for(Agent).append(agent)
    store.rows_for(PromptConfig).append(_tenant_config())

    await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")
    block_count = len(store.rows_for(PromptBlock))
    disposition_count = len(store.rows_for(PromptLegacyDisposition))

    result = await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-2", role="agent")

    assert result["imported"] is True
    assert len(store.rows_for(PromptBlock)) == block_count
    assert len(store.rows_for(PromptLegacyDisposition)) == disposition_count
    assert len(store.rows_for(PromptConfig)) == 1


@pytest.mark.asyncio
async def test_tenant_config_custom_instructions_win_over_null_agent_field(store: _Store) -> None:
    agent = _agent()
    store.rows_for(Agent).append(agent)
    store.rows_for(PromptConfig).append(_tenant_config(custom_instructions="Answer briefly."))

    status = await PromptAuthorityService.get_status("agent-1")
    assert status["legacy_fields"] == {"system_prompt": False, "custom_instructions": True}
    assert status["will_activate_dormant_system_prompt"] is False

    result = await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")

    (custom_block,) = _blocks_named(store, LEGACY_CUSTOM_BLOCK_NAME)
    assert custom_block.body == "Answer briefly."
    assert custom_block.origin_key == "legacy.custom_instructions"
    (new_config,) = store.rows_for(PromptConfig)
    assert new_config.block_ids[-1] == LEGACY_CUSTOM_BLOCK_NAME
    assert result["will_activate_dormant_system_prompt"] is False


@pytest.mark.asyncio
async def test_stale_stored_composition_rolls_back_without_flipping_authority(store: _Store) -> None:
    agent = _agent(system_prompt="Legacy prompt")
    config = _tenant_config(block_ids=["ghost_block"])
    store.rows_for(Agent).append(agent)
    store.rows_for(PromptConfig).append(config)

    with pytest.raises(PromptAuthorityTransitionError, match="ghost_block"):
        await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")

    assert agent.prompt_authority == "legacy"
    assert agent.system_prompt == "Legacy prompt"
    assert store.rows_for(PromptConfig) == [config]
    assert store.rows_for(PromptBlock) == []
    assert store.rows_for(PromptLegacyDisposition) == []


@pytest.mark.asyncio
async def test_name_collision_with_unrelated_owned_block_conflicts(store: _Store) -> None:
    agent = _agent(system_prompt="Legacy prompt")
    store.rows_for(Agent).append(agent)
    store.rows_for(PromptBlock).append(_owned_block(LEGACY_SYSTEM_BLOCK_NAME))

    with pytest.raises(PromptAuthorityTransitionError, match="already exists"):
        await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")

    assert agent.prompt_authority == "legacy"


@pytest.mark.asyncio
async def test_role_targeted_blocks_require_the_agent_role(store: _Store) -> None:
    store.rows_for(Agent).append(_agent())
    snapshot = dict(prompt_block_registry._blocks)
    static_block("authority_role_block", "Role targeted body.", roles=["agent"])
    try:
        with pytest.raises(PromptBlockContractError, match="role is required"):
            await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role=None)
        assert store.rows_for(Agent)[0].prompt_authority == "legacy"

        result = await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")
        assert result["imported"] is True
        (new_config,) = store.rows_for(PromptConfig)
        assert "authority_role_block" in new_config.block_ids
        assert result["will_activate_dormant_system_prompt"] is False
    finally:
        prompt_block_registry._blocks = snapshot


@pytest.mark.asyncio
async def test_import_invalidates_prompt_row_and_config_caches(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    store.rows_for(Agent).append(_agent(system_prompt="Legacy prompt"))
    store.rows_for(PromptConfig).append(_tenant_config())

    calls: list[tuple[str, Any]] = []

    async def fake_invalidate_rows(tenant: str) -> None:
        calls.append(("rows", tenant))

    def fake_invalidate_block(name: str, *, tenant_id: str) -> None:
        calls.append(("block", (name, tenant_id)))

    class _FakeConfigService:
        async def invalidate_prompt_config_cache(self) -> None:
            calls.append(("config_cache", None))

    async def fake_get_config_service() -> _FakeConfigService:
        return _FakeConfigService()

    monkeypatch.setattr(authority_module, "get_current_tenant", lambda: "acme")
    monkeypatch.setattr(authority_module, "invalidate_db_prompt_block_rows_cache", fake_invalidate_rows)
    monkeypatch.setattr(authority_module, "invalidate_prompt_block_cache", fake_invalidate_block)
    monkeypatch.setattr(authority_module, "get_prompt_config_service", fake_get_config_service)

    await PromptAuthorityService.import_legacy("agent-1", actor_user_id="admin-1", role="agent")

    assert ("rows", "acme") in calls
    assert ("block", (LEGACY_SYSTEM_BLOCK_NAME, "acme")) in calls
    assert ("config_cache", None) in calls


# =============================================================================
# Composition selection
# =============================================================================


def _catalog_rows() -> list[dict[str, Any]]:
    def row(name: str, *, block_type: str, message: str, origin_key: str | None = None) -> dict[str, Any]:
        return {
            "id": f"row-{name}",
            "name": name,
            "description": "",
            "message": message,
            "type": block_type,
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "order": 10,
            "ttl": None,
            "agents": [],
            "owner_agent_id": "agent-1" if origin_key is not None else None,
            "origin_key": origin_key,
            "enabled": True,
            "revision": 1,
            "created_by": None,
            "created_at": _NOW.isoformat(),
            "updated_at": _NOW.isoformat(),
            "body": f"{name} body" if block_type == "static" else None,
        }

    return [
        row("s1", block_type="static", message="system"),
        row("s2", block_type="static", message="system"),
        row("d1", block_type="dynamic", message="system"),
        row(LEGACY_SYSTEM_BLOCK_NAME, block_type="static", message="system", origin_key="legacy.system_prompt"),
        row(
            LEGACY_CUSTOM_BLOCK_NAME,
            block_type="static",
            message="system",
            origin_key="legacy.custom_instructions",
        ),
    ]


def _synthetic_catalog() -> list[Any]:
    return build_prompt_block_catalog(
        agent_name="AuthorityAgent",
        role="agent",
        db_prompt_blocks=_catalog_rows(),
        registry=PromptBlockRegistry(),
    )


def test_import_composition_replaces_virtual_custom_id_in_lane_order() -> None:
    composition = _import_composition(
        catalog=_synthetic_catalog(),
        system_prompt="Legacy system",
        custom_instructions="Legacy custom",
        tenant_block_ids=["d1", "s1", "custom_instructions", "s2"],
    )
    assert composition == [LEGACY_SYSTEM_BLOCK_NAME, "s1", LEGACY_CUSTOM_BLOCK_NAME, "s2", "d1"]


def test_import_composition_drops_virtual_custom_id_without_text() -> None:
    composition = _import_composition(
        catalog=_synthetic_catalog(),
        system_prompt=None,
        custom_instructions=None,
        tenant_block_ids=["s1", "custom_instructions", "d1"],
    )
    assert composition == ["s1", "d1"]


def test_import_composition_defaults_replace_static_blocks_for_raw_system_prompt() -> None:
    composition = _import_composition(
        catalog=_synthetic_catalog(),
        system_prompt="Legacy system",
        custom_instructions="Legacy custom",
        tenant_block_ids=None,
    )
    assert composition == [LEGACY_SYSTEM_BLOCK_NAME, LEGACY_CUSTOM_BLOCK_NAME, "d1"]


def test_import_composition_defaults_keep_static_blocks_without_system_prompt() -> None:
    composition = _import_composition(
        catalog=_synthetic_catalog(),
        system_prompt=None,
        custom_instructions="Legacy custom",
        tenant_block_ids=None,
    )
    assert composition == ["s1", "s2", LEGACY_CUSTOM_BLOCK_NAME, "d1"]


# =============================================================================
# Rendering byte contract
# =============================================================================


def test_imported_legacy_blocks_preserve_raw_system_and_custom_wrapper() -> None:
    builder = PromptBuilder(agent_name="LegacyAgent", role=ExecutionType.AGENT)
    builder.add_db_static_blocks(
        {
            LEGACY_SYSTEM_BLOCK_NAME: {
                "type": "static",
                "content": "You are the legacy agent.",
                "body": "You are the legacy agent.",
                "origin_key": "legacy.system_prompt",
                "enabled": True,
            },
            LEGACY_CUSTOM_BLOCK_NAME: {
                "type": "static",
                "content": "Answer in short paragraphs.",
                "body": "Answer in short paragraphs.",
                "origin_key": "legacy.custom_instructions",
                "enabled": True,
            },
        }
    )
    builder.set_enabled_blocks([LEGACY_SYSTEM_BLOCK_NAME, LEGACY_CUSTOM_BLOCK_NAME], load_missing_known_blocks=True)
    result = builder.build()
    assert result.prompt == (
        "You are the legacy agent.\n\n<custom_instructions>\nAnswer in short paragraphs.\n</custom_instructions>"
    )


def test_publish_materialization_preserves_origin_key_of_owned_block() -> None:
    service = PromptConfigService()
    owned = SimpleNamespace(
        name=LEGACY_SYSTEM_BLOCK_NAME,
        owner_agent_id="agent-1",
        type="static",
        message="system",
        mode="cached",
        scope="conversation",
        description="Imported",
        tags=["legacy", "imported"],
        order=0,
        ttl=None,
        body="You are the legacy agent.",
        enabled=True,
        revision=2,
        origin_key="legacy.system_prompt",
    )
    (materialized,) = service._materialize_block_mutations(
        agent_id="agent-1",
        rows=[owned],
        block_mutations=[
            {"action": "update", "block_id": LEGACY_SYSTEM_BLOCK_NAME, "expected_revision": 2, "body": "New body."}
        ],
    )
    assert materialized["origin_key"] == "legacy.system_prompt"


# =============================================================================
# Endpoint contracts
# =============================================================================


@pytest.mark.asyncio
async def test_legacy_prompt_builder_conflict_contains_actionable_import_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeConfigService:
        async def get_tenant_prompt_config(self, *, agent_id: str) -> Any:
            return SimpleNamespace(custom_instructions="Config custom instructions")

    async def fake_get_config_service() -> _FakeConfigService:
        return _FakeConfigService()

    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", fake_get_config_service)
    agent = SimpleNamespace(
        config=SimpleNamespace(
            prompt_authority="legacy",
            system_prompt="Legacy prompt",
            custom_instructions=None,
        )
    )
    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._require_blocks_prompt_authority(agent, "agent-1")
    detail = exc_info.value.detail
    assert exc_info.value.status_code == 409
    assert detail["code"] == "prompt_builder_legacy_authority"
    # Tenant-config custom instructions count as legacy state even when the
    # agent field is null — status/import/guard agree on effective precedence.
    assert detail["legacy_fields"] == {"system_prompt": True, "custom_instructions": True}
    assert detail["import"]["method"] == "POST"
    assert detail["import"]["path"] == "/api/v1/agent/{id}/prompts/import-legacy"

    with pytest.raises(HTTPException) as sub_exc_info:
        await prompts_endpoint._require_blocks_prompt_authority(agent, "agent-1", subagent=True)
    assert (
        sub_exc_info.value.detail["import"]["path"]
        == "/api/v1/agent/{id}/subagents/{subagent_id}/prompts/import-legacy"
    )


def test_prompt_router_exposes_root_and_subagent_import_operations() -> None:
    paths = {
        (method, route.path)
        for route in prompts_endpoint.router.routes
        for method in getattr(route, "methods", set())
        if "import-legacy" in route.path
    }
    assert ("GET", "/agent/{id}/prompts/import-legacy/status") in paths
    assert ("POST", "/agent/{id}/prompts/import-legacy") in paths
    assert ("GET", "/agent/{id}/subagents/{subagent_id}/prompts/import-legacy/status") in paths
    assert ("POST", "/agent/{id}/subagents/{subagent_id}/prompts/import-legacy") in paths


@pytest.mark.asyncio
async def test_import_endpoint_maps_conflicts_and_audits_the_flip(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit_events: list[dict[str, Any]] = []
    invalidations: list[tuple[str, ...]] = []

    async def fake_record_audit_event(**kwargs: Any) -> None:
        audit_events.append(kwargs)

    async def fake_invalidate(*agent_ids: str, **_kwargs: Any) -> None:
        invalidations.append(agent_ids)

    monkeypatch.setattr(prompts_endpoint, "record_audit_event", fake_record_audit_event)
    monkeypatch.setattr(prompts_endpoint, "invalidate_runtime_caches_after_commit", fake_invalidate)

    agent_double = SimpleNamespace(role=ExecutionType.AGENT)
    current_user = SimpleNamespace(user_id="admin-1", tenant_name="acme", principal_type="user")

    store.rows_for(Agent).append(_agent(system_prompt="Legacy prompt", custom_instructions="Be kind."))
    result = await prompts_endpoint._import_legacy_prompt(agent_double, "agent-1", current_user)
    assert result["imported"] is True
    assert invalidations == [("agent-1",)]
    assert len(audit_events) == 1
    assert audit_events[0]["action"] == "agent.prompt_authority.import_legacy"
    assert audit_events[0]["before"]["prompt_authority"] == "legacy"
    assert audit_events[0]["after"]["prompt_authority"] == "blocks"

    # Second import: no flip, no extra audit event or registry invalidation.
    result = await prompts_endpoint._import_legacy_prompt(agent_double, "agent-1", current_user)
    assert result["imported"] is True
    assert len(audit_events) == 1
    assert len(invalidations) == 1

    # Conflicts surface as structured 409s, never 500s.
    collision_agent = _agent(id="agent-2", name="CollisionAgent", system_prompt="Legacy prompt")
    store.rows_for(Agent).append(collision_agent)
    store.rows_for(PromptBlock).append(_owned_block(LEGACY_SYSTEM_BLOCK_NAME, owner_agent_id="agent-2"))
    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._import_legacy_prompt(agent_double, "agent-2", current_user)
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "prompt_legacy_import_conflict"

    # A concurrent import that only loses at commit surfaces the constraint
    # violation as the same structured 409, never an unhandled 500.
    store.rows_for(Agent).append(_agent(id="agent-3", name="RaceAgent", system_prompt="Legacy prompt"))

    async def raise_integrity_error(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(PromptAuthorityService, "import_legacy", raise_integrity_error)
    with pytest.raises(HTTPException) as race_exc_info:
        await prompts_endpoint._import_legacy_prompt(agent_double, "agent-3", current_user)
    assert race_exc_info.value.status_code == 409
    assert race_exc_info.value.detail["code"] == "prompt_legacy_import_conflict"


def test_new_subagents_reject_legacy_prompt_fields_at_wire_boundary() -> None:
    with pytest.raises(ValidationError, match="blocks-authority"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            system_prompt="Legacy prompt",
        )
    with pytest.raises(ValidationError, match="blocks-authority"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            custom_instructions="Legacy instructions",
        )
    # Updates are authority-dependent and stay valid at the wire boundary; the
    # service rejects them only for blocks-authority sub-agents.
    request = subagents.SubAgentUpdateRequest(custom_instructions="Legacy instructions")
    assert request.custom_instructions == "Legacy instructions"
