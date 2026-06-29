"""
Service for persisted per-agent prompt assembly config.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from framework.database.base import PromptConfigData
from framework.database.connection import get_current_tenant, get_database
from framework.prompts.configuration import (
    normalize_prompt_block_ids,
    normalize_prompt_custom_instructions,
    static_block_ids_with_custom_instructions,
)
from framework.utils.shared_cache import SharedCache

_PROMPT_CONFIG_CACHE_TTL_SEC = 120
_PROMPT_CONFIG_CACHE_MAX_ENTRIES = 500
_prompt_config_cache = SharedCache(
    cache_name="prompt_config",
    ttl_sec=_PROMPT_CONFIG_CACHE_TTL_SEC,
    max_local_entries=_PROMPT_CONFIG_CACHE_MAX_ENTRIES,
)
_PROMPT_CONFIG_CACHE_KEYS = {
    "static_block_ids",
    "dynamic_block_ids",
    "custom_instructions",
    "last_updated",
}


def _cache_block_ids_valid(block_ids: Any) -> bool:
    if not isinstance(block_ids, list):
        return False
    seen: set[str] = set()
    for block_id in block_ids:
        if not isinstance(block_id, str) or not block_id or block_id.strip() != block_id:
            return False
        if block_id in seen:
            return False
        seen.add(block_id)
    return True


def _prompt_config_cache_key(user_id: str) -> str | None:
    tenant = get_current_tenant()
    if not isinstance(tenant, str) or not tenant:
        return None
    return f"{tenant}:{user_id}"


def _prompt_configs_from_cache(payload: Any) -> dict[str, dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None

    configs: dict[str, dict[str, Any]] = {}
    for agent_id, config in payload.items():
        if not isinstance(agent_id, str) or not agent_id or agent_id.strip() != agent_id:
            return None
        if not isinstance(config, dict):
            return None
        if set(config) != _PROMPT_CONFIG_CACHE_KEYS:
            return None
        static_block_ids = config.get("static_block_ids")
        if not _cache_block_ids_valid(static_block_ids):
            return None
        dynamic_block_ids = config.get("dynamic_block_ids")
        if not _cache_block_ids_valid(dynamic_block_ids):
            return None
        custom_instructions = config.get("custom_instructions")
        if custom_instructions is not None and (
            not isinstance(custom_instructions, str)
            or not custom_instructions
            or custom_instructions.strip() != custom_instructions
        ):
            return None
        last_updated = config.get("last_updated")
        if not isinstance(last_updated, str) or not last_updated:
            return None
        configs[agent_id] = deepcopy(config)
    return configs


class PromptConfigService:
    """Owns prompt config persistence and runtime precedence resolution."""

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        configs = await self.list_effective_prompt_configs(user_id=user_id)
        config = configs.get(agent_id)
        return deepcopy(config) if isinstance(config, dict) else None

    async def list_effective_prompt_configs(self, *, user_id: str) -> dict[str, dict[str, Any]]:
        cache_key = _prompt_config_cache_key(user_id)
        if cache_key is not None:
            cached = await _prompt_config_cache.get(cache_key)
            cached_configs = _prompt_configs_from_cache(cached)
            if cached_configs is not None:
                return cached_configs

        db = await get_database()

        # Tenant defaults and the user's overrides are independent reads — fetch
        # them in parallel so the pre-LLM gather sees one DB round-trip, not two.
        defaults, user_overrides = await asyncio.gather(
            db.list_prompt_default_configs(),
            db.list_prompt_configs_for_user(user_id),
        )

        resolved: dict[str, dict[str, Any]] = {config.agent_id: self._to_runtime_config(config) for config in defaults}
        for config in user_overrides:
            resolved[config.agent_id] = self._to_runtime_config(config)

        if cache_key is not None:
            await _prompt_config_cache.set(cache_key, deepcopy(resolved))
        return resolved

    async def upsert_user_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str,
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
        custom_instructions: str | None,
    ) -> PromptConfigData:
        db = await get_database()
        normalized_custom_instructions = normalize_prompt_custom_instructions(custom_instructions)
        persisted = await db.upsert_prompt_config(
            agent_id=agent_id,
            user_id=user_id,
            static_block_ids=static_block_ids_with_custom_instructions(
                static_block_ids, normalized_custom_instructions
            ),
            dynamic_block_ids=normalize_prompt_block_ids(dynamic_block_ids),
            custom_instructions=normalized_custom_instructions,
            created_by_user_id=user_id,
        )
        await self._invalidate_user_cache(user_id)
        return persisted

    async def delete_user_prompt_config(self, *, agent_id: str, user_id: str) -> bool:
        db = await get_database()
        deleted = await db.delete_prompt_config(agent_id, user_id)
        await self._invalidate_user_cache(user_id)
        return deleted

    async def _invalidate_user_cache(self, user_id: str) -> None:
        cache_key = _prompt_config_cache_key(user_id)
        if cache_key is not None:
            await _prompt_config_cache.delete(cache_key)

    def _to_runtime_config(self, config: PromptConfigData) -> dict[str, Any]:
        return {
            "static_block_ids": static_block_ids_with_custom_instructions(
                config.static_block_ids,
                config.custom_instructions,
            ),
            "dynamic_block_ids": list(config.dynamic_block_ids),
            "custom_instructions": config.custom_instructions,
            "last_updated": config.updated_at.isoformat(),
        }


_prompt_config_service: PromptConfigService | None = None


async def get_prompt_config_service() -> PromptConfigService:
    global _prompt_config_service
    if _prompt_config_service is None:
        _prompt_config_service = PromptConfigService()
    return _prompt_config_service
