from __future__ import annotations

from datetime import datetime, timezone

import pytest

from framework.database.base import PromptConfigData
from framework.services.prompt_config_service import PromptConfigService
from framework.utils.shared_cache import SharedCache

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _config(
    *,
    agent_id: str,
    user_id: str | None,
    static_block_ids: list[str],
    dynamic_block_ids: list[str],
    custom_instructions: str | None = None,
) -> PromptConfigData:
    now = datetime(2026, 6, 29, 12, 0, tzinfo=timezone.utc)
    owner = user_id or "tenant-default"
    return PromptConfigData(
        id=f"{owner}:{agent_id}",
        agent_id=agent_id,
        user_id=user_id,
        static_block_ids=static_block_ids,
        dynamic_block_ids=dynamic_block_ids,
        custom_instructions=custom_instructions,
        created_by_user_id=user_id,
        created_at=now,
        updated_at=now,
    )


class _FakePromptConfigDB:
    def __init__(self) -> None:
        self.default_configs = {
            "default-agent": _config(
                agent_id="default-agent",
                user_id=None,
                static_block_ids=["role"],
                dynamic_block_ids=["crm_context"],
            )
        }
        self.user_configs: dict[str, dict[str, PromptConfigData]] = {}
        self.default_list_calls = 0
        self.user_list_calls = 0
        self.upsert_calls = 0
        self.delete_calls = 0

    async def list_prompt_default_configs(self) -> list[PromptConfigData]:
        self.default_list_calls += 1
        return list(self.default_configs.values())

    async def list_prompt_configs_for_user(self, user_id: str) -> list[PromptConfigData]:
        self.user_list_calls += 1
        return list(self.user_configs.get(user_id, {}).values())

    async def upsert_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str,
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
        custom_instructions: str | None,
        created_by_user_id: str | None,
    ) -> PromptConfigData:
        self.upsert_calls += 1
        persisted = _config(
            agent_id=agent_id,
            user_id=user_id,
            static_block_ids=static_block_ids,
            dynamic_block_ids=dynamic_block_ids,
            custom_instructions=custom_instructions,
        )
        persisted.created_by_user_id = created_by_user_id
        self.user_configs.setdefault(user_id, {})[agent_id] = persisted
        return persisted

    async def delete_prompt_config(self, agent_id: str, user_id: str) -> bool:
        self.delete_calls += 1
        user_configs = self.user_configs.setdefault(user_id, {})
        return user_configs.pop(agent_id, None) is not None


@pytest.fixture
def fake_prompt_config_db(monkeypatch: pytest.MonkeyPatch) -> _FakePromptConfigDB:
    import framework.services.prompt_config_service as prompt_config_service

    db = _FakePromptConfigDB()

    async def get_fake_database() -> _FakePromptConfigDB:
        return db

    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(prompt_config_service, "get_database", get_fake_database)
    monkeypatch.setattr(prompt_config_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        prompt_config_service,
        "_prompt_config_cache",
        SharedCache(cache_name="prompt_config_service_test", ttl_sec=60),
    )
    return db


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_uses_shared_cache(fake_prompt_config_db: _FakePromptConfigDB) -> None:
    service = PromptConfigService()

    first = await service.list_effective_prompt_configs(user_id="user-a")
    first["default-agent"]["static_block_ids"].append("mutated")
    second = await service.list_effective_prompt_configs(user_id="user-a")

    assert second == {
        "default-agent": {
            "static_block_ids": ["role"],
            "dynamic_block_ids": ["crm_context"],
            "custom_instructions": None,
            "last_updated": "2026-06-29T12:00:00+00:00",
        }
    }
    assert fake_prompt_config_db.default_list_calls == 1
    assert fake_prompt_config_db.user_list_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_payload",
    [
        {"default-agent": {"static_block_ids": []}},
        {
            "default-agent": {
                "static_block_ids": ["role"],
                "dynamic_block_ids": ["crm_context"],
                "custom_instructions": None,
                "last_updated": "2026-06-29T12:00:00+00:00",
                "unexpected_extra": True,
            }
        },
        {
            "default-agent": {
                "static_block_ids": ["role", " role"],
                "dynamic_block_ids": ["crm_context"],
                "custom_instructions": None,
                "last_updated": "2026-06-29T12:00:00+00:00",
            }
        },
        {
            "default-agent": {
                "static_block_ids": ["role"],
                "dynamic_block_ids": ["crm_context"],
                "custom_instructions": " trim me ",
                "last_updated": "2026-06-29T12:00:00+00:00",
            }
        },
    ],
)
async def test_list_effective_prompt_configs_treats_malformed_cache_payload_as_miss(
    fake_prompt_config_db: _FakePromptConfigDB,
    malformed_payload: dict[str, object],
) -> None:
    import framework.services.prompt_config_service as prompt_config_service

    service = PromptConfigService()

    await prompt_config_service._prompt_config_cache.set("tenant-a:user-a", malformed_payload)
    configs = await service.list_effective_prompt_configs(user_id="user-a")

    assert configs["default-agent"]["static_block_ids"] == ["role"]
    assert fake_prompt_config_db.default_list_calls == 1
    assert fake_prompt_config_db.user_list_calls == 1


@pytest.mark.asyncio
async def test_list_effective_prompt_configs_rejects_malformed_persisted_dynamic_ids(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()
    fake_prompt_config_db.default_configs["default-agent"] = _config(
        agent_id="default-agent",
        user_id=None,
        static_block_ids=["role"],
        dynamic_block_ids=["crm_context", "crm_context"],
    )

    with pytest.raises(ValueError, match="duplicate dynamic_block_ids value 'crm_context'"):
        await service.list_effective_prompt_configs(user_id="user-a")


@pytest.mark.asyncio
async def test_prompt_config_writes_invalidate_effective_config_cache(
    fake_prompt_config_db: _FakePromptConfigDB,
) -> None:
    service = PromptConfigService()

    assert await service.get_effective_prompt_config(agent_id="agent-a", user_id="user-a") is None
    await service.upsert_user_prompt_config(
        agent_id="agent-a",
        user_id="user-a",
        static_block_ids=["role"],
        dynamic_block_ids=["tasks_overview"],
        custom_instructions="Prefer concise answers.",
    )
    saved = await service.get_effective_prompt_config(agent_id="agent-a", user_id="user-a")
    await service.delete_user_prompt_config(agent_id="agent-a", user_id="user-a")
    deleted = await service.get_effective_prompt_config(agent_id="agent-a", user_id="user-a")

    assert saved == {
        "static_block_ids": ["role", "custom_instructions"],
        "dynamic_block_ids": ["tasks_overview"],
        "custom_instructions": "Prefer concise answers.",
        "last_updated": "2026-06-29T12:00:00+00:00",
    }
    assert deleted is None
    assert fake_prompt_config_db.upsert_calls == 1
    assert fake_prompt_config_db.delete_calls == 1
    assert fake_prompt_config_db.default_list_calls == 3
    assert fake_prompt_config_db.user_list_calls == 3
