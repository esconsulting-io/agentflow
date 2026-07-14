from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from framework.database.base import PromptBlockReferenced, PromptRevisionConflict
from framework.database.postgresql import PostgreSQLDatabase
import framework.services.prompt_config_service as prompt_config_service_module
from framework.services.prompt_config_service import PromptConfigRevisionConflict, PromptConfigService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
        origin_key=None,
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


def _upsert(name: str, *, expected_revision: int, body: str) -> dict[str, object]:
    return {
        "action": "upsert",
        "block_id": name,
        "expected_revision": expected_revision,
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


def _db(session: _Session) -> PostgreSQLDatabase:
    db = PostgreSQLDatabase.__new__(PostgreSQLDatabase)
    db._async_session_factory = _SessionFactory(session)
    return db


@pytest.mark.asyncio
async def test_atomic_publish_rolls_back_earlier_shadow_change_when_later_cas_fails() -> None:
    config = _config()
    agent = SimpleNamespace(id="agent-a")
    first = _block("role", revision=2, body="Old role")
    second = _block("context", revision=9, body="Old context")
    session = _Session([agent, config, first, second], [agent, config, first, second])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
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

    block_selects = session.statements[2:]
    assert len(block_selects) == 2
    for statement in block_selects:
        compiled = statement.compile()
        assert "prompt_blocks.owner_agent_id" in str(compiled)
        assert "agent-a" in compiled.params.values()


@pytest.mark.asyncio
async def test_atomic_publish_commits_config_and_shadow_once_and_bumps_both_revisions() -> None:
    config = _config()
    agent = SimpleNamespace(id="agent-a")
    role = _block("role", revision=2, body="Old role")
    session = _Session([agent, config, role], [agent, config, role])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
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
    agent = SimpleNamespace(id="agent-a")
    role = _block("role", revision=2, body="Old role")
    session = _Session([agent, config, role], [agent, config, role])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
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
    agent = SimpleNamespace(id="agent-a")
    # Composition references a registry-less block whose row no longer
    # resolves (concurrently deleted): the resolution query returns nothing.
    session = _Session([agent, config, []], [agent, config])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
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


@pytest.mark.asyncio
async def test_first_time_shadow_creation_accepts_the_shared_rows_revision() -> None:
    config = _config()
    agent = SimpleNamespace(id="agent-a")
    # Owned-row select misses, shared-row revision lookup returns 7 — the
    # revision the catalog shows to clients.
    session = _Session([agent, config, None, 7], [agent, config])

    persisted = await _db(session).publish_tenant_prompt_config(
        agent_id="agent-a",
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
    agent = SimpleNamespace(id="agent-a")
    session = _Session([agent, config, None, 9], [agent, config])

    with pytest.raises(PromptRevisionConflict) as exc_info:
        await _db(session).publish_tenant_prompt_config(
            agent_id="agent-a",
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
async def test_service_publish_cas_round_trip_conflicts_on_stale_revision(monkeypatch) -> None:
    """Two publishes with the same expected revision: production code, not a mock, produces the conflict."""
    config = _config(revision=4)
    agent = SimpleNamespace(id="agent-a")
    session = _Session(
        [
            # First publish: before-config read, block-row listing, then the
            # transactional agent lock + config CAS.
            config,
            [],
            agent,
            config,
            # Second publish, same result sequence, now at revision 5.
            config,
            [],
            agent,
            config,
        ],
        [agent, config],
    )
    db = _db(session)

    async def _get_database():
        return db

    monkeypatch.setattr(prompt_config_service_module, "get_database", _get_database)
    service = PromptConfigService()

    persisted = await service.publish_tenant_prompt_config(
        agent_id="agent-a",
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
async def test_service_reset_deactivates_owned_shadows_and_publishes_defaults(monkeypatch) -> None:
    config = _config(revision=4)
    agent = SimpleNamespace(id="agent-a")
    owned = _block("role", revision=2, body="Shadow body")
    session = _Session(
        [
            # reset: block-row listing, then agent lock + config CAS + the
            # owned-row select for the reset mutation.
            [owned],
            agent,
            config,
            owned,
        ],
        [agent, config, owned],
    )
    db = _db(session)

    async def _get_database():
        return db

    monkeypatch.setattr(prompt_config_service_module, "get_database", _get_database)
    service = PromptConfigService()

    persisted = await service.reset_tenant_prompt_config(
        agent_id="agent-a",
        default_block_ids=["role"],
        actor_user_id="admin-new",
        expected_revision=4,
    )

    assert session.commit_count == 1
    assert owned.is_active is False
    assert owned.enabled is False
    assert owned.revision == 3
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
