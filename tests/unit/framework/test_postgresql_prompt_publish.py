from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from framework.database.base import PromptBlockReferenced, PromptRevisionConflict
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.postgresql import PostgreSQLDatabase
import framework.services.prompt_config_service as prompt_config_service_module
from framework.services.prompt_config_service import PromptConfigRevisionConflict, PromptConfigService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def tenant_context():
    previous_tenant = get_current_tenant()
    set_current_tenant("tenant-a")
    try:
        yield
    finally:
        set_current_tenant(previous_tenant)


class _ScalarResult:
    def __init__(self, value: object | None) -> None:
        self.value = value

    def scalar_one_or_none(self) -> object | None:
        return self.value

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> list[object]:
        if isinstance(self.value, list):
            return self.value
        return [] if self.value is None else [self.value]


class _Session:
    def __init__(self, results: list[object | None], tracked: list[object]) -> None:
        self.results = list(results)
        self.tracked = tracked
        self.snapshots: list[dict[str, Any]] = []
        self.statements: list[object] = []
        self.commit_count = 0
        self.added: list[object] = []

    async def __aenter__(self) -> _Session:
        self.snapshots = [deepcopy(item.__dict__) for item in self.tracked]
        return self

    async def __aexit__(self, exc_type, _exc, _tb) -> None:
        if exc_type is not None:
            for item, snapshot in zip(self.tracked, self.snapshots, strict=True):
                item.__dict__.clear()
                item.__dict__.update(snapshot)

    async def execute(self, statement: object) -> _ScalarResult:
        self.statements.append(statement)
        return _ScalarResult(self.results.pop(0))

    async def commit(self) -> None:
        self.commit_count += 1

    def add(self, item: object) -> None:
        self.added.append(item)


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __call__(self) -> _Session:
        return self.session


def _config(*, revision: int = 4, block_ids: list[str] | None = None) -> SimpleNamespace:
    now = datetime(2026, 7, 13, 12, 0)
    return SimpleNamespace(
        id="config-1",
        agent_id="agent-a",
        user_id=None,
        block_ids=block_ids or ["role", "context"],
        custom_instructions=None,
        configuration_source="tenant_custom",
        revision=revision,
        created_by_user_id="admin-old",
        created_at=now,
        updated_at=now,
    )


def _block(name: str, *, revision: int, body: str) -> SimpleNamespace:
    now = datetime(2026, 7, 13, 12, 0)
    return SimpleNamespace(
        id=f"agent-a:{name}",
        name=name,
        owner_agent_id="agent-a",
        owner_scope=None,
        description=f"{name} description",
        message="system",
        block_type="static",
        mode="cached",
        scope="conversation",
        tags=["core"],
        order_index=10,
        ttl=300,
        agents=[],
        body=body,
        previous=None,
        enabled=True,
        revision=revision,
        created_by_user_id="admin-old",
        created_at=now,
        updated_at=now,
        is_active=True,
    )


def _snapshot(name: str, *, body: str) -> dict[str, object]:
    return {
        "block_id": name,
        "body": body,
        "description": f"{name} description",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": ["core"],
        "order": 10,
        "ttl": 300,
        "enabled": True,
    }


def _upsert(name: str, *, expected_revision: int, body: str) -> dict[str, object]:
    return {
        **_snapshot(name, body=body),
        "action": "upsert",
        "expected_revision": expected_revision,
    }


def _db(session: _Session) -> PostgreSQLDatabase:
    db = PostgreSQLDatabase.__new__(PostgreSQLDatabase)
    db._async_session_factory = _SessionFactory(session)
    return db


@pytest.mark.asyncio
async def test_prompt_snapshot_seed_creates_system_config_and_owned_blocks_in_session() -> None:
    session = _Session(["agent-a", None, []], [])

    changed = await _db(session).seed_agent_prompt_snapshot_in_session(
        session,
        agent_id="agent-a",
        block_ids=["role"],
        snapshot_blocks=[_snapshot("role", body="Creation-time role")],
        actor_user_id="creator-1",
    )

    assert changed == 2
    config, block = session.added
    assert config.block_ids == ["role"]
    assert config.configuration_source == "system_default"
    assert block.name == "role"
    assert block.body == "Creation-time role"
    assert block.owner_agent_id == "agent-a"
    assert block.agents == []
    assert session.commit_count == 0


@pytest.mark.asyncio
async def test_prompt_snapshot_seed_converges_existing_system_default_composition() -> None:
    config = _config(block_ids=["role"])
    config.configuration_source = "system_default"
    owned = _block("role", revision=2, body="Old central role")
    session = _Session(["agent-a", config, [owned]], [config, owned])

    changed = await _db(session).seed_agent_prompt_snapshot_in_session(
        session,
        agent_id="agent-a",
        block_ids=["new-default"],
        snapshot_blocks=[_snapshot("role", body="Central edit")],
        actor_user_id=None,
    )

    assert changed == 2
    assert config.block_ids == ["new-default"]
    assert config.configuration_source == "system_default"
    assert config.revision == 5
    assert config.updated_at > datetime(2026, 7, 13, 12, 0)
    assert owned.body == "Central edit"
    assert owned.revision == 3
    assert session.added == []


@pytest.mark.asyncio
async def test_prompt_snapshot_seed_leaves_authored_rows_unchanged_when_snapshot_matches() -> None:
    config = _config(block_ids=["role"])
    owned = _block("role", revision=2, body="Authored role")
    unselected = _block("custom", revision=7, body="Authored library block")
    session = _Session(["agent-a", config, [owned, unselected]], [config, owned, unselected])

    changed = await _db(session).seed_agent_prompt_snapshot_in_session(
        session,
        agent_id="agent-a",
        block_ids=["different-default"],
        snapshot_blocks=[_snapshot("role", body="Authored role")],
        actor_user_id=None,
        configuration_source="tenant_custom",
    )

    assert changed == 0
    assert config.block_ids == ["role"]
    assert owned.revision == 2
    assert unselected.body == "Authored library block"
    assert unselected.revision == 7


@pytest.mark.asyncio
async def test_atomic_publish_rolls_back_earlier_shadow_change_when_later_cas_fails() -> None:
    config = _config()
    first = _block("role", revision=2, body="Old role")
    second = _block("context", revision=9, body="Old context")
    session = _Session([config, first, second], [config, first, second])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            block_ids=["role", "context"],
            custom_instructions=None,
            actor_user_id="admin-new",
            expected_revision=4,
            block_mutations=[
                _upsert("role", expected_revision=2, body="New role"),
                {"action": "reset", "block_id": "context", "expected_revision": 8},
            ],
            db_backed_block_ids=[],
        )

    assert (exc_info.value.resource_id, exc_info.value.current_revision) == ("context", 9)
    assert first.body == "Old role"
    assert first.revision == 2
    assert first.previous is None
    assert config.revision == 4
    assert session.commit_count == 0

    config_select = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE OF agents, prompt_configs" in config_select

    block_selects = session.statements[1:]
    assert len(block_selects) == 2
    for statement in block_selects:
        compiled = statement.compile()
        assert "prompt_blocks.owner_agent_id" in str(compiled)
        assert "agent-a" in compiled.params.values()


@pytest.mark.asyncio
async def test_atomic_publish_commits_config_and_shadow_once_and_bumps_both_revisions() -> None:
    config = _config()
    role = _block("role", revision=2, body="Old role")
    session = _Session([config, role], [config, role])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="UserCreatedAgent",
        block_ids=["role"],
        custom_instructions=None,
        actor_user_id="admin-new",
        expected_revision=4,
        block_mutations=[_upsert("role", expected_revision=2, body="New role")],
        db_backed_block_ids=[],
    )

    assert session.commit_count == 1
    assert role.body == "New role"
    assert role.revision == 3
    assert role.previous is not None
    assert config.block_ids == ["role"]
    assert config.revision == 5
    assert persisted.revision == 5


@pytest.mark.asyncio
async def test_atomic_publish_is_a_noop_when_config_and_shadow_are_materially_identical() -> None:
    config = _config(block_ids=["role"])
    role = _block("role", revision=2, body="Old role")
    session = _Session([config, role], [config, role])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="UserCreatedAgent",
        block_ids=["role"],
        custom_instructions=None,
        actor_user_id="admin-new",
        expected_revision=4,
        block_mutations=[_upsert("role", expected_revision=2, body="Old role")],
        db_backed_block_ids=[],
    )

    assert session.commit_count == 0
    assert role.revision == 2
    assert config.revision == 4
    assert persisted.revision == 4


@pytest.mark.asyncio
async def test_atomic_publish_verifies_db_backed_composition_ids_inside_the_transaction() -> None:
    config = _config()
    # Composition references a registry-less block whose row no longer
    # resolves (concurrently deleted): the resolution query returns nothing.
    session = _Session([config, []], [config])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            block_ids=["role", "tenant_playbook"],
            custom_instructions=None,
            actor_user_id="admin-new",
            expected_revision=4,
            block_mutations=[],
            db_backed_block_ids=["tenant_playbook"],
        )

    assert (exc_info.value.resource_id, exc_info.value.current_revision) == ("tenant_playbook", None)
    assert session.commit_count == 0
    assert config.revision == 4
    resolution_select = str(session.statements[1].compile(dialect=postgresql.dialect()))
    assert "prompt_blocks.enabled IS true" in resolution_select
    assert "FOR UPDATE" in resolution_select


@pytest.mark.asyncio
async def test_first_time_shadow_creation_accepts_the_shared_rows_revision() -> None:
    config = _config()
    # Owned-row select misses, shared-row revision lookup returns 7 — the
    # revision the catalog shows to clients.
    session = _Session([config, None, 7], [config])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="UserCreatedAgent",
        block_ids=["role"],
        custom_instructions=None,
        actor_user_id="admin-new",
        expected_revision=4,
        block_mutations=[_upsert("role", expected_revision=7, body="Shadow body")],
        db_backed_block_ids=[],
    )

    assert session.commit_count == 1
    assert persisted.revision == 5
    (created,) = session.added
    assert created.name == "role"
    assert created.owner_agent_id == "agent-a"
    assert created.revision == 1


@pytest.mark.asyncio
async def test_first_time_shadow_creation_conflicts_on_a_stale_shared_revision() -> None:
    config = _config()
    session = _Session([config, None, 9], [config])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            block_ids=["role"],
            custom_instructions=None,
            actor_user_id="admin-new",
            expected_revision=4,
            block_mutations=[_upsert("role", expected_revision=7, body="Shadow body")],
            db_backed_block_ids=[],
        )

    assert (exc_info.value.resource_id, exc_info.value.current_revision) == ("role", 9)
    assert session.commit_count == 0


@pytest.mark.asyncio
async def test_service_publish_cas_round_trip_conflicts_on_stale_revision(monkeypatch, tenant_context) -> None:
    """Two publishes with the same expected revision: production code, not a mock, produces the conflict."""
    config = _config(revision=4)
    session = _Session(
        [
            # First publish: block-row listing, then the transactional config CAS.
            [],
            config,
            # Second publish, same result sequence, now at revision 5.
            [],
            config,
        ],
        [config],
    )
    db = _db(session)

    async def _get_database():
        return db

    monkeypatch.setattr(prompt_config_service_module, "get_database", _get_database)
    service = PromptConfigService()

    persisted = await service.publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="UserCreatedAgent",
        role="sub_agent",
        block_ids=[],
        custom_instructions=None,
        actor_user_id="admin-new",
        expected_revision=4,
        block_mutations=[],
    )
    assert persisted.revision == 5
    assert config.revision == 5

    with pytest.raises(PromptConfigRevisionConflict) as exc_info:
        await service.publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="sub_agent",
            block_ids=["role"],
            custom_instructions=None,
            actor_user_id="admin-new",
            expected_revision=4,
            block_mutations=[],
        )

    assert exc_info.value.current_revision == 5
    assert exc_info.value.resource_id == "agent-a"
    assert exc_info.value.last_updated == config.updated_at
    assert exc_info.value.updated_by == "admin-new"


@pytest.mark.asyncio
async def test_service_reset_updates_defaults_and_keeps_authored_blocks_unselected(monkeypatch, tenant_context) -> None:
    config = _config(revision=4)
    owned = _block("role", revision=2, body="Shadow body")
    removed = _block("custom", revision=5, body="Custom body")
    session = _Session(
        [
            [owned, removed],
            config,
            owned,
        ],
        [config, owned, removed],
    )
    db = _db(session)

    async def _get_database():
        return db

    monkeypatch.setattr(prompt_config_service_module, "get_database", _get_database)
    service = PromptConfigService()

    persisted = await service.reset_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="MainAgent",
        role="agent",
        default_block_ids=["role"],
        snapshot_blocks=[_snapshot("role", body="Shared default")],
        actor_user_id="admin-new",
        expected_revision=4,
    )

    assert session.commit_count == 1
    assert owned.is_active is True
    assert owned.body == "Shared default"
    assert owned.revision == 3
    assert removed.is_active is True
    assert removed.enabled is True
    assert removed.revision == 5
    assert removed.body == "Custom body"
    assert session.added == []
    assert config.configuration_source == "system_default"
    assert config.block_ids == ["role"]
    assert persisted.revision == 5


@pytest.mark.asyncio
async def test_update_prompt_block_raises_conflict_with_current_revision() -> None:
    row = _block("role", revision=6, body="Body")
    session = _Session([row], [row])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).update_prompt_block(
            "role",
            {"body": "New body"},
            owner_agent_id="agent-a",
            expected_revision=5,
            require_revision_on_update=True,
        )

    assert (exc_info.value.resource_id, exc_info.value.current_revision) == ("role", 6)
    assert exc_info.value.last_updated == row.updated_at
    assert row.body == "Body"
    assert session.commit_count == 0


@pytest.mark.asyncio
async def test_delete_prompt_block_rechecks_config_references_inside_the_transaction() -> None:
    row = _block("role", revision=6, body="Body")
    session = _Session([row, ["agent-a", "agent-b"]], [row])

    with pytest.raises(PromptBlockReferenced) as exc_info:
        await _db(session).delete_prompt_block("role", owner_agent_id="agent-a", expected_revision=6)

    assert exc_info.value.agent_ids == ["agent-a", "agent-b"]
    assert row.is_active is True
    assert session.commit_count == 0


@pytest.mark.asyncio
async def test_delete_prompt_block_raises_conflict_instead_of_returning_false() -> None:
    row = _block("role", revision=6, body="Body")
    session = _Session([row], [row])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).delete_prompt_block("role", owner_agent_id="agent-a", expected_revision=5)

    assert (exc_info.value.resource_id, exc_info.value.current_revision) == ("role", 6)
    assert row.is_active is True
    assert session.commit_count == 0
