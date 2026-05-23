"""
Service for persisted per-agent prompt assembly config.
"""

from __future__ import annotations

import asyncio
from typing import Any

from framework.database.base import PromptConfigData
from framework.database.connection import get_database
from framework.prompts.configuration import (
    normalize_prompt_block_ids,
    normalize_prompt_custom_instructions,
    static_block_ids_with_custom_instructions,
)


class PromptConfigService:
    """Owns prompt config persistence and runtime precedence resolution."""

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        db = await get_database()

        user_config = await db.get_prompt_config(agent_id, user_id)
        if user_config is not None:
            return self._to_runtime_config(user_config)

        tenant_default = await db.get_prompt_config(agent_id, None)
        if tenant_default is not None:
            return self._to_runtime_config(tenant_default)

        return None

    async def list_effective_prompt_configs(self, *, user_id: str) -> dict[str, dict[str, Any]]:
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
        return await db.upsert_prompt_config(
            agent_id=agent_id,
            user_id=user_id,
            static_block_ids=static_block_ids_with_custom_instructions(
                static_block_ids, normalized_custom_instructions
            ),
            dynamic_block_ids=normalize_prompt_block_ids(dynamic_block_ids),
            custom_instructions=normalized_custom_instructions,
            created_by_user_id=user_id,
        )

    async def delete_user_prompt_config(self, *, agent_id: str, user_id: str) -> bool:
        db = await get_database()
        return await db.delete_prompt_config(agent_id, user_id)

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
