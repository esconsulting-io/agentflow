from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from framework.database.base import PromptBlockData, PromptConfigData, PromptRevisionConflict
from framework.services.prompt_config_service import (
    PromptConfigReadTimeout,
    PromptConfigRevisionConflict,
    PromptConfigService,
)
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.prompt_blocks import prompt_block_row

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _config(
    *,
    agent_id: str,
    block_ids: list[str],
    user_id: str | None = None,
    custom_instructions: str | None = None,
    configuration_source: str = "system_default",
    revision: int = 1,
) -> PromptConfigData:
    now = datetime(2026, 6, 29, 12, 0, tzinfo=timezone.utc)
    return PromptConfigData(
        id=f"{user_id or 'tenant-default'}:{agent_id}",
        agent_id=agent_id,
        user_id=user_id,
        block_ids=block_ids,
        custom_instructions=custom_instructions,
        configuration_source=configuration_source,
        revision=revision,
        created_by_user_id=None,
        created_at=now,
        updated_at=now,
    )


def _block(
    name: str,
    *,
    owner_agent_id: str | None,
    body: str,
    block_type: str = "static",
    revision: int = 1,
) -> PromptBlockData:
    now = datetime(2026, 6, 29, 12, 0, tzinfo=timezone.utc)
    return prompt_block_row(
        name,
        type=block_type,
        id=f"{owner_agent_id or 'shared'}:{name}",
        description=f"{name} description",
        message="system",
        mode="cached",
        scope="conversation",
        tags=["core"],
        order=10,
        ttl=300,
        agents=[] if owner_agent_id is not None else ["SameName"],
        owner_agent_id=owner_agent_id,
        body=body,
        available=True,
        revision=revision,
        created_at=now,
        updated_at=now,
    )


def _create_mutation(block_id: str, body: str) -> dict[str, Any]:
    return {
        "action": "create",
        "block_id": block_id,
        "block_type": "static",
        "body": body,
        "description": "",
        "message": "system",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": None,
        "available": True,
    }


class _FakePromptConfigDB:
    def __init__(self) -> None:
        self.default_configs = {"default-agent": _config(agent_id="default-agent", block_ids=["role", "crm_context"])}
        self.user_configs: dict[str, dict[str, PromptConfigData]] = {}
        self.prompt_blocks: list[PromptBlockData] = []
        self.prompt_block_queries: list[dict[str, object]] = []
        self.effective_list_calls: list[str | None] = []
        self.publish_calls: list[dict[str, Any]] = []
        self.publish_conflict: PromptRevisionConflict | None = None

    async def list_prompt_configs_with_defaults(self, user_id: str | None) -> list[PromptConfigData]:
        self.effective_list_calls.append(user_id)
        return [
            *self.user_configs.get(user_id or "", {}).values(),
            *self.default_configs.values(),
        ]

    async def list_prompt_blocks(self, **kwargs: object) -> list[PromptBlockData]:
        self.prompt_block_queries.append(kwargs)
        return list(self.prompt_blocks)

    async def get_prompt_config(self, agent_id: str, user_id: str | None) -> PromptConfigData | None:
        assert user_id is None
        return self.default_configs.get(agent_id)

    async def publish_tenant_prompt_config(self, **kwargs: Any) -> PromptConfigData:
        self.publish_calls.append(kwargs)
        if self.publish_conflict is not None:
            raise self.publish_conflict
        persisted = _config(
            agent_id=kwargs["agent_id"],
            block_ids=list(kwargs["block_ids"]),
            custom_instructions=kwargs["custom_instructions"],
            configuration_source=kwargs["configuration_source"],
            revision=(kwargs["expected_revision"] or 0) + 1,
        )
        self.default_configs[persisted.agent_id] = persisted
        return persisted


@pytest.fixture
def fake_prompt_config_db(monkeypatch: pytest.MonkeyPatch) -> _FakePromptConfigDB:
    import framework.services.prompt_config_service as prompt_config_service

    db = _FakePromptConfigDB()

    async def get_fake_database() -> _FakePromptConfigDB:
        return db

    monkeypatch.setattr(prompt_config_service, "get_database", get_fake_database)
    monkeypatch.setattr(prompt_config_service, "get_current_tenant", lambda: "tenant-a")
    return db


@pytest.mark.asyncio
async def test_publish_requires_tenant_context_before_database_mutation(
    monkeypatch: pytest.MonkeyPatch,
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    import framework.services.prompt_config_service as prompt_config_service

    monkeypatch.setattr(prompt_config_service, "get_current_tenant", lambda: None)

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        await PromptConfigService().publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="sub_agent",
            block_ids=["role"],
            custom_instructions=None,
            actor_user_id="admin-1",
            expected_revision=1,
            block_mutations=[],
        )

    assert fake_prompt_config_db.prompt_block_queries == []
    assert fake_prompt_config_db.publish_calls == []


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_reads_current_database_state_each_time(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()

    first = await service.list_effective_prompt_configs()
    fake_prompt_config_db.default_configs["default-agent"] = _config(
        agent_id="default-agent",
        block_ids=["role", "current"],
        revision=2,
    )
    second = await service.list_effective_prompt_configs()

    assert first["default-agent"]["block_ids"] == ["role", "crm_context"]
    assert first["default-agent"]["revision"] == 1
    assert second["default-agent"]["block_ids"] == ["role", "current"]
    assert second["default-agent"]["revision"] == 2
    assert fake_prompt_config_db.effective_list_calls == [None, None]


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_resolves_user_override_independent_of_row_order(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    user_id = canonical_test_user_id("auth0|prompt-config-override")
    fake_prompt_config_db.user_configs[user_id] = {
        "default-agent": _config(
            agent_id="default-agent",
            user_id=user_id,
            block_ids=["role"],
            custom_instructions="Use the user's preferred tone.",
            configuration_source="user_override",
            revision=2,
        )
    }

    configs = await service.list_effective_prompt_configs(user_id=user_id)

    assert configs["default-agent"] == {
        "block_ids": ["role"],
        "custom_instructions": "Use the user's preferred tone.",
        "last_updated": "2026-06-29T12:00:00+00:00",
        "configuration_source": "user",
        "revision": 2,
    }


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_times_out_authoritative_database_read(
    monkeypatch: pytest.MonkeyPatch,
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    import asyncio

    import framework.services.prompt_config_service as prompt_config_service

    async def stalled_database_read(_user_id: str | None) -> list[PromptConfigData]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(fake_prompt_config_db, "list_prompt_configs_with_defaults", stalled_database_read)
    monkeypatch.setattr(prompt_config_service, "_PROMPT_CONFIG_READ_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(PromptConfigReadTimeout):
        await PromptConfigService().list_effective_prompt_configs()


@pytest.mark.parametrize(
    ("stored_source", "runtime_source"),
    [
        ("system_default", "system"),
        ("tenant_custom", "user"),
        ("user_override", "user"),
    ],
)
def test_runtime_configuration_source_contract(stored_source: str, runtime_source: str) -> None:
    config = _config(agent_id="agent-a", block_ids=["role"], configuration_source=stored_source)

    assert PromptConfigService().to_runtime_config(config)["configuration_source"] == runtime_source


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_fails_loudly_on_corrupt_present_config(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.default_configs["default-agent"] = _config(
        agent_id="default-agent",
        block_ids=["crm_context", "crm_context"],
    )

    with pytest.raises(ValueError, match="duplicate block_ids 'crm_context'"):
        await service.list_effective_prompt_configs()


@pytest.mark.asyncio
async def test_publish_delegates_composition_and_shadow_mutations_as_one_database_call(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.prompt_blocks = [
        _block("role", owner_agent_id=None, body="Shared role"),
        _block("role", owner_agent_id="agent-a", body="Old agent A role", revision=3),
    ]

    persisted = await service.publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="UserCreatedAgent",
        role="sub_agent",
        block_ids=["role"],
        custom_instructions=None,
        actor_user_id="admin-1",
        expected_revision=4,
        block_mutations=[
            {
                "action": "update",
                "block_id": "role",
                "expected_revision": 3,
                "body": "New agent A role",
                "description": None,
                "message": None,
                "mode": None,
                "scope": None,
                "tags": None,
                "order": None,
                "available": None,
            }
        ],
    )

    assert persisted.revision == 5
    assert fake_prompt_config_db.prompt_block_queries == [
        {"agent_name": "UserCreatedAgent", "owner_agent_id": "agent-a"}
    ]
    assert len(fake_prompt_config_db.publish_calls) == 1
    published = fake_prompt_config_db.publish_calls[0]
    assert published["block_ids"] == ["role"]
    assert published["expected_revision"] == 4
    assert published["configuration_source"] == "tenant_custom"
    # ``role`` is an all-agents registered static block now, so it is not
    # DB-backed even for a user-created agent.
    assert published["db_backed_block_ids"] == []
    assert published["block_mutations"] == [
        {
            "action": "upsert",
            "owner_scope": None,
            "block_id": "role",
            "expected_revision": 3,
            "body": "New agent A role",
            "description": "role description",
            "message": "system",
            "type": "static",
            "mode": "cached",
            "scope": "conversation",
            "tags": ["core"],
            "order": 10,
            "ttl": 300,
            "available": True,
        }
    ]


@pytest.mark.asyncio
async def test_reset_block_copies_shared_baseline_into_the_agent_snapshot(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.prompt_blocks = [
        _block("role", owner_agent_id=None, body="Current shared role", revision=8),
        _block("role", owner_agent_id="agent-a", body="Custom role", revision=3),
    ]

    await service.publish_tenant_prompt_config(
        agent_id="agent-a",
        agent_name="SameName",
        role="sub_agent",
        block_ids=["role"],
        custom_instructions=None,
        actor_user_id="admin-1",
        expected_revision=4,
        block_mutations=[
            {
                "action": "reset",
                "block_id": "role",
                "expected_revision": 3,
            }
        ],
    )

    mutation = fake_prompt_config_db.publish_calls[0]["block_mutations"][0]
    assert mutation["action"] == "upsert"
    assert mutation["body"] == "Current shared role"
    assert mutation["expected_revision"] == 3


@pytest.mark.asyncio
async def test_publish_maps_database_revision_conflicts_without_retry(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.publish_conflict = PromptRevisionConflict(resource_id="role", current_revision=7)

    with pytest.raises(PromptConfigRevisionConflict) as exc_info:
        await service.publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="MainAgent",
            role="agent",
            block_ids=["role"],
            custom_instructions=None,
            actor_user_id="admin-1",
            expected_revision=2,
            block_mutations=[],
        )

    assert exc_info.value.resource_id == "role"
    assert exc_info.value.current_revision == 7
    assert len(fake_prompt_config_db.publish_calls) == 1
    assert fake_prompt_config_db.publish_calls[0]["db_backed_block_ids"] == []


@pytest.mark.asyncio
async def test_preview_applies_reset_without_writing(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.prompt_blocks = [
        _block("role", owner_agent_id=None, body="Shared role"),
        _block("role", owner_agent_id="agent-a", body="Agent A role", revision=3),
    ]

    config, projected = await service.preview_tenant_prompt_state(
        agent_id="agent-a",
        agent_name="SameName",
        role="sub_agent",
        block_ids=["role"],
        custom_instructions=None,
        block_mutations=[
            {
                "action": "reset",
                "block_id": "role",
                "expected_revision": 3,
            }
        ],
    )

    assert config == {"block_ids": ["role"], "custom_instructions": None}
    assert {(row.owner_agent_id, row.body) for row in projected} == {
        (None, "Shared role"),
        ("agent-a", "Shared role"),
    }
    assert fake_prompt_config_db.publish_calls == []


@pytest.mark.asyncio
async def test_blocks_authority_rejects_legacy_custom_instructions(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()

    with pytest.raises(ValueError, match="legacy prompt import"):
        await service.publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="sub_agent",
            block_ids=[],
            custom_instructions="Do the old thing",
            actor_user_id="admin-1",
            expected_revision=1,
            block_mutations=[],
        )

    assert fake_prompt_config_db.publish_calls == []


@pytest.mark.asyncio
async def test_create_mutation_rejects_existing_shared_block(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.prompt_blocks = [_block("existing", owner_agent_id=None, body="Shared")]

    with pytest.raises(ValueError, match="already exists"):
        await service.publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="SameName",
            role="sub_agent",
            block_ids=[],
            custom_instructions=None,
            actor_user_id="admin-1",
            expected_revision=1,
            block_mutations=[_create_mutation("existing", "Duplicate")],
        )

    assert fake_prompt_config_db.publish_calls == []


@pytest.mark.asyncio
async def test_create_mutation_rejects_id_in_target_agent_catalog(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    agent_id = "agent-a"

    with pytest.raises(ValueError, match="already exists"):
        await PromptConfigService().preview_tenant_prompt_state(
            agent_id=agent_id,
            agent_name="MainAgent",
            role="agent",
            block_ids=[],
            custom_instructions=None,
            block_mutations=[_create_mutation("role", "Duplicate role")],
        )


@pytest.mark.asyncio
async def test_update_mutation_rejects_unknown_block(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()

    with pytest.raises(ValueError, match="does not exist"):
        await service.publish_tenant_prompt_config(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="sub_agent",
            block_ids=[],
            custom_instructions=None,
            actor_user_id="admin-1",
            expected_revision=1,
            block_mutations=[
                {
                    "action": "update",
                    "block_id": "unknown",
                    "expected_revision": None,
                    "body": "Body",
                }
            ],
        )

    assert fake_prompt_config_db.publish_calls == []


async def test_scoped_reset_preview_preserves_the_owned_visibility_ceiling(fake_prompt_config_db):
    from types import SimpleNamespace

    from framework.context.tool_context import current_auth_principal

    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    fake_prompt_config_db.prompt_blocks = [
        _block("role", owner_agent_id=None, body="Shared baseline").model_copy(update={"owner_scope": owner}),
        _block("role", owner_agent_id="agent-a", body="Authored version", revision=3).model_copy(
            update={"owner_scope": owner}
        ),
    ]
    token = current_auth_principal.set(
        SimpleNamespace(
            runtime_provider="test",
            runtime_scope_path=(
                {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
            ),
        )
    )
    try:
        service = PromptConfigService()
        _, projected = await service.preview_tenant_prompt_state(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="agent",
            custom_instructions=None,
            block_ids=["role"],
            block_mutations=[{"action": "reset", "block_id": "role", "expected_revision": 3}],
        )
        owned = next(row for row in projected if row.owner_agent_id == "agent-a")
        assert owned.owner_scope == owner
        assert owned.body == "Shared baseline"
    finally:
        current_auth_principal.reset(token)


async def test_scoped_draft_projection_excludes_sibling_shared_and_agent_rows(fake_prompt_config_db):
    from types import SimpleNamespace

    from framework.context.tool_context import current_auth_principal

    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    fake_prompt_config_db.prompt_blocks = [
        _block("visible", owner_agent_id=None, body="Tenant baseline"),
        _block("hidden_shared", owner_agent_id=None, body="HQ instructions").model_copy(update={"owner_scope": owner}),
        _block("hidden_owned", owner_agent_id="agent-a", body="Scoped authored version").model_copy(
            update={"owner_scope": owner}
        ),
    ]
    token = current_auth_principal.set(
        SimpleNamespace(
            runtime_provider="test",
            runtime_scope_path=(
                {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                {"provider": "test", "scopeType": "hq", "scopeId": "hq-b"},
            ),
        )
    )
    try:
        _, projected = await PromptConfigService().preview_tenant_prompt_state(
            agent_id="agent-a",
            agent_name="UserCreatedAgent",
            role="agent",
            custom_instructions=None,
            block_ids=["visible"],
            block_mutations=[],
        )
        assert [(row.name, row.body) for row in projected] == [("visible", "Tenant baseline")]
    finally:
        current_auth_principal.reset(token)
