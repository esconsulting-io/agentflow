"""One-way transition from legacy agent prompt fields to Prompt Builder blocks."""

from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from sqlalchemy import select

from framework.database.base import PromptBlockData
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Agent, PromptBlock, PromptConfig, PromptLegacyDisposition
from framework.prompts.block_registry import invalidate_prompt_block_cache
from framework.prompts.catalog import PromptBlockCatalogItem, build_prompt_block_catalog, project_prompt_block_ids
from framework.prompts.configuration import (
    CUSTOM_INSTRUCTIONS_BLOCK_ID,
    LEGACY_CUSTOM_INSTRUCTIONS_ORIGIN_KEY,
    LEGACY_SYSTEM_PROMPT_ORIGIN_KEY,
    validate_prompt_block_ids,
)
from framework.prompts.db_blocks import (
    filter_db_prompt_blocks_for_agent,
    invalidate_db_prompt_block_rows_cache,
    prompt_block_data_to_dict,
    registered_prompt_block_overrides,
)
from framework.prompts.errors import PromptBlockContractError
from framework.services.prompt_config_service import get_prompt_config_service
from framework.utils.datetime_utils import utc_now_naive

LEGACY_SYSTEM_BLOCK_NAME = "legacy_system_prompt"
LEGACY_CUSTOM_BLOCK_NAME = "legacy_custom_instructions"
_LEGACY_BLOCK_NAMES = (LEGACY_SYSTEM_BLOCK_NAME, LEGACY_CUSTOM_BLOCK_NAME)


class PromptAuthorityTransitionError(ValueError):
    """Raised when a legacy prompt cannot be imported without losing state."""


def effective_legacy_custom_instructions(
    *,
    agent_custom_instructions: str | None,
    tenant_config_custom_instructions: str | None,
) -> str | None:
    """The custom instructions legacy runtime actually rendered.

    A tenant prompt config's custom instructions win over the agent field;
    the agent field only applies when the config carries none. Import,
    status, and the Prompt Builder 409 payload all share this rule so they
    always agree with what users saw.
    """
    if tenant_config_custom_instructions is not None:
        return tenant_config_custom_instructions
    return agent_custom_instructions


def _payload_for_agent(agent: Agent) -> dict[str, Any]:
    return {
        "id": agent.id,
        "name": agent.name,
        "system_prompt": agent.system_prompt,
        "custom_instructions": agent.custom_instructions,
        "prompt_authority": agent.prompt_authority,
    }


def _prompt_config_payload(row: PromptConfig) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "agent_id": row.agent_id,
        "user_id": row.user_id,
        "block_ids": list(row.block_ids or []),
        "custom_instructions": row.custom_instructions,
        "configuration_source": row.configuration_source,
        "revision": row.revision,
        "created_by_user_id": row.created_by_user_id,
        "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime) else row.created_at,
        "updated_at": row.updated_at.isoformat() if isinstance(row.updated_at, datetime) else row.updated_at,
    }


def _prompt_block_row_dict(block: PromptBlock) -> dict[str, Any]:
    """Project an ORM block row (including uncommitted rows) onto the row contract."""
    return prompt_block_data_to_dict(
        PromptBlockData(
            id=str(block.id),
            name=block.name,
            description=block.description or "",
            message=block.message,
            type=block.block_type,
            mode=block.mode,
            scope=block.scope,
            tags=list(block.tags or []),
            order=block.order_index,
            ttl=block.ttl,
            agents=list(block.agents or []),
            owner_agent_id=block.owner_agent_id,
            origin_key=block.origin_key,
            body=block.body,
            previous=dict(block.previous) if isinstance(block.previous, dict) else None,
            enabled=bool(block.enabled),
            revision=block.revision,
            created_by_user_id=block.created_by_user_id,
            created_at=block.created_at,
            updated_at=block.updated_at,
        )
    )


def _validated_import_body(value: Any, field_name: str) -> str:
    """Trim a legacy field for import; legacy rendering already stripped bodies."""
    if not isinstance(value, str):
        raise PromptAuthorityTransitionError(f"Legacy {field_name} must be a string")
    body = value.strip()
    if not body:
        raise PromptAuthorityTransitionError(f"Legacy {field_name} cannot be blank")
    return body


def _import_composition(
    *,
    catalog: list[PromptBlockCatalogItem],
    system_prompt: str | None,
    custom_instructions: str | None,
    tenant_block_ids: list[str] | None,
) -> list[str]:
    """Choose the post-import composition for every legacy field/config shape.

    The result is normalized to the catalog's slot order (stable within a
    slot), matching how legacy runtime actually assembled messages: static
    blocks render in the system prompt, dynamic blocks route per lane, and
    cross-lane order in stored ids never affected output bytes.
    """
    catalog_by_id = {item.id: item for item in catalog}
    if tenant_block_ids is None:
        composition = [
            item.id
            for item in catalog
            if item.enabled and item.capabilities.can_remove and item.id not in _LEGACY_BLOCK_NAMES
        ]
        if system_prompt is not None:
            # A raw legacy system prompt replaced every static default block.
            composition = [block_id for block_id in composition if catalog_by_id[block_id].block_type != "static"]
    else:
        composition = validate_prompt_block_ids(tenant_block_ids, field_name="block_ids")
        # The virtual custom-instructions id becomes the real imported block
        # (keeping its static-lane position) or disappears with the text.
        if custom_instructions is not None:
            composition = [
                LEGACY_CUSTOM_BLOCK_NAME if block_id == CUSTOM_INSTRUCTIONS_BLOCK_ID else block_id
                for block_id in composition
            ]
        else:
            composition = [block_id for block_id in composition if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID]
    if system_prompt is not None and LEGACY_SYSTEM_BLOCK_NAME not in composition:
        composition.insert(0, LEGACY_SYSTEM_BLOCK_NAME)
    if custom_instructions is not None and LEGACY_CUSTOM_BLOCK_NAME not in composition:
        composition.append(LEGACY_CUSTOM_BLOCK_NAME)
    slot_rank: dict[str, int] = {}
    for item in catalog:
        slot_rank.setdefault(item.slot_id, len(slot_rank))
    unknown_rank = len(slot_rank)
    composition.sort(
        key=lambda block_id: slot_rank[catalog_by_id[block_id].slot_id] if block_id in catalog_by_id else unknown_rank
    )
    return composition


def _status_payload(
    agent: Agent,
    configs: list[PromptConfig],
    dispositions: list[PromptLegacyDisposition],
) -> dict[str, Any]:
    tenant_config = next((row for row in configs if row.user_id is None), None)
    effective_custom = effective_legacy_custom_instructions(
        agent_custom_instructions=agent.custom_instructions,
        tenant_config_custom_instructions=tenant_config.custom_instructions if tenant_config is not None else None,
    )
    return {
        "agent_id": agent.id,
        "prompt_authority": agent.prompt_authority,
        "imported": agent.prompt_authority == "blocks",
        "legacy_fields": {
            "system_prompt": agent.system_prompt is not None,
            "custom_instructions": effective_custom is not None,
        },
        "prompt_config_count": len(configs),
        "user_prompt_config_count": sum(row.user_id is not None for row in configs),
        "tenant_prompt_config_present": tenant_config is not None,
        # A tenant config made agent.system_prompt dormant at legacy runtime;
        # import materializes it at the front of that composition, so the text
        # becomes live. Disclose instead of silently activating.
        "will_activate_dormant_system_prompt": agent.system_prompt is not None and tenant_config is not None,
        "disposition_count": len(dispositions),
        "imported_block_ids": sorted(
            {
                block_id
                for row in dispositions
                for block_id in (row.imported_block_ids or [])
                if isinstance(block_id, str)
            }
        ),
    }


class PromptAuthorityService:
    """Own the transactional legacy-to-blocks authority transition."""

    @staticmethod
    async def get_status(agent_id: str) -> dict[str, Any]:
        db = await get_database()
        async with db.async_session_factory() as session:
            agent = await session.get(Agent, agent_id)
            if agent is None:
                raise LookupError(f"Agent '{agent_id}' not found")
            configs = (
                (
                    await session.execute(
                        select(PromptConfig)
                        .where(PromptConfig.agent_id == agent_id)
                        .order_by(PromptConfig.user_id.asc().nulls_first())
                    )
                )
                .scalars()
                .all()
            )
            dispositions = (
                (
                    await session.execute(
                        select(PromptLegacyDisposition)
                        .where(PromptLegacyDisposition.agent_id == agent_id)
                        .order_by(PromptLegacyDisposition.created_at.asc(), PromptLegacyDisposition.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            return _status_payload(agent, list(configs), list(dispositions))

    @staticmethod
    async def import_legacy(
        agent_id: str,
        *,
        actor_user_id: str,
        role: Any = None,
    ) -> dict[str, Any]:
        """Materialize legacy state and flip authority in one transaction.

        Every old prompt-config row is copied into the disposition table before
        deletion. The agent row is locked first, so concurrent imports and
        publishes serialize. The imported composition is validated against the
        real catalog inside the transaction, so a failed validation rolls back
        everything — blocks, dispositions, deleted config rows, and the
        authority flag.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise ValueError("actor_user_id is required")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(select(Agent).where(Agent.id == agent_id).with_for_update())
            agent = result.scalar_one_or_none()
            if agent is None:
                raise LookupError(f"Agent '{agent_id}' not found")
            if agent.prompt_authority == "blocks":
                await session.commit()
                return await PromptAuthorityService.get_status(agent_id)
            if agent.prompt_authority != "legacy":
                raise PromptAuthorityTransitionError(
                    f"Agent '{agent_id}' has unsupported prompt authority {agent.prompt_authority!r}"
                )

            config_rows = (
                (await session.execute(select(PromptConfig).where(PromptConfig.agent_id == agent_id).with_for_update()))
                .scalars()
                .all()
            )
            owned_blocks = (
                (
                    await session.execute(
                        select(PromptBlock)
                        .where(
                            PromptBlock.owner_agent_id == agent_id,
                            PromptBlock.is_active.is_(True),
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            owned_by_origin = {
                block.origin_key: block
                for block in owned_blocks
                if isinstance(block.origin_key, str) and block.origin_key
            }
            owned_by_name = {block.name: block for block in owned_blocks}

            tenant_config = next((row for row in config_rows if row.user_id is None), None)
            will_activate_dormant_system_prompt = agent.system_prompt is not None and tenant_config is not None
            legacy_custom_value = effective_legacy_custom_instructions(
                agent_custom_instructions=agent.custom_instructions,
                tenant_config_custom_instructions=(
                    tenant_config.custom_instructions if tenant_config is not None else None
                ),
            )

            now = utc_now_naive()
            imported_ids: list[str] = []
            specs = (
                (LEGACY_SYSTEM_PROMPT_ORIGIN_KEY, LEGACY_SYSTEM_BLOCK_NAME, agent.system_prompt, "system_prompt"),
                (
                    LEGACY_CUSTOM_INSTRUCTIONS_ORIGIN_KEY,
                    LEGACY_CUSTOM_BLOCK_NAME,
                    legacy_custom_value,
                    "custom_instructions",
                ),
            )
            for origin_key, name, raw_value, field_name in specs:
                if raw_value is None:
                    continue
                body = _validated_import_body(raw_value, field_name)
                block = owned_by_origin.get(origin_key)
                if block is not None:
                    if block.body != body or block.name != name:
                        raise PromptAuthorityTransitionError(
                            f"Existing imported block for {origin_key!r} does not match the legacy source"
                        )
                else:
                    collision = owned_by_name.get(name)
                    if collision is not None:
                        raise PromptAuthorityTransitionError(
                            f"An agent-owned prompt block named {name!r} already exists; "
                            "rename or remove it before importing the legacy prompt"
                        )
                    block = PromptBlock(
                        id=uuid.uuid4(),
                        name=name,
                        description=f"Imported from legacy agent {field_name.replace('_', ' ')}.",
                        message="system",
                        block_type="static",
                        mode="cached",
                        scope="conversation",
                        tags=["legacy", "imported"],
                        order_index=0 if origin_key == LEGACY_SYSTEM_PROMPT_ORIGIN_KEY else 1,
                        ttl=None,
                        agents=[],
                        owner_agent_id=agent_id,
                        origin_key=origin_key,
                        body=body,
                        previous=None,
                        enabled=True,
                        revision=1,
                        created_by_user_id=actor_user_id,
                        created_at=now,
                        updated_at=now,
                        is_active=True,
                    )
                    session.add(block)
                    owned_by_origin[origin_key] = block
                    owned_by_name[name] = block
                imported_ids.append(name)

            # Validate the imported composition against the real catalog —
            # including the legacy blocks just staged — before flipping
            # authority. Any stale, managed, or disabled selection fails the
            # import here instead of failing every post-import turn.
            await session.flush()
            all_rows = (
                (await session.execute(select(PromptBlock).where(PromptBlock.is_active.is_(True)))).scalars().all()
            )
            row_dicts = [_prompt_block_row_dict(block) for block in all_rows]
            shared_block_names = frozenset(row["name"] for row in row_dicts if row["owner_agent_id"] is None)
            agent_rows = filter_db_prompt_blocks_for_agent(
                row_dicts,
                agent.name,
                owner_agent_id=agent_id,
                include_disabled=True,
            )
            catalog = build_prompt_block_catalog(
                agent_name=agent.name,
                role=role,
                prompt_block_overrides=registered_prompt_block_overrides(agent_rows),
                db_prompt_blocks=agent_rows,
                shared_block_names=shared_block_names,
            )
            composition = _import_composition(
                catalog=catalog,
                system_prompt=agent.system_prompt,
                custom_instructions=legacy_custom_value,
                tenant_block_ids=list(tenant_config.block_ids or []) if tenant_config is not None else None,
            )
            try:
                project_prompt_block_ids(catalog, composition)
            except PromptBlockContractError as exc:
                raise PromptAuthorityTransitionError(
                    f"The stored prompt configuration cannot be imported as-is: {exc}. "
                    "Reset or repair the agent's prompt configuration, then retry the import."
                ) from exc

            for row in config_rows:
                source_kind = "tenant_prompt_config" if row.user_id is None else "user_prompt_config"
                existing_disposition = (
                    await session.execute(
                        select(PromptLegacyDisposition).where(
                            PromptLegacyDisposition.agent_id == agent_id,
                            PromptLegacyDisposition.source_kind == source_kind,
                            PromptLegacyDisposition.source_user_id == row.user_id,
                        )
                    )
                ).scalar_one_or_none()
                if existing_disposition is None:
                    session.add(
                        PromptLegacyDisposition(
                            agent_id=agent_id,
                            source_kind=source_kind,
                            source_user_id=row.user_id,
                            payload=_prompt_config_payload(row),
                            disposition="archived",
                            imported_block_ids=list(imported_ids),
                            created_by_user_id=actor_user_id,
                            created_at=now,
                        )
                    )
                await session.delete(row)

            # Force old unique ``(agent_id, user_id IS NULL)`` rows out before
            # inserting the blocks-authority replacement row below.
            await session.flush()

            # Archive source fields even when one/both are absent so the
            # deterministic neither/one/both result is observable in audit.
            for source_kind, value in (
                ("agent_system_prompt", agent.system_prompt),
                ("agent_custom_instructions", legacy_custom_value),
            ):
                existing_disposition = (
                    await session.execute(
                        select(PromptLegacyDisposition).where(
                            PromptLegacyDisposition.agent_id == agent_id,
                            PromptLegacyDisposition.source_kind == source_kind,
                            PromptLegacyDisposition.source_user_id.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if existing_disposition is None:
                    payload = _payload_for_agent(agent)
                    payload["value"] = value
                    session.add(
                        PromptLegacyDisposition(
                            agent_id=agent_id,
                            source_kind=source_kind,
                            source_user_id=None,
                            payload=payload,
                            disposition="materialized" if value is not None else "skipped",
                            imported_block_ids=[
                                block_id
                                for block_id in imported_ids
                                if (source_kind == "agent_system_prompt" and block_id == LEGACY_SYSTEM_BLOCK_NAME)
                                or (source_kind == "agent_custom_instructions" and block_id == LEGACY_CUSTOM_BLOCK_NAME)
                            ],
                            created_by_user_id=actor_user_id,
                            created_at=now,
                        )
                    )

            # Blocks-authority runtime reads this tenant composition only;
            # every archived per-user override is intentionally retired.
            session.add(
                PromptConfig(
                    agent_id=agent_id,
                    user_id=None,
                    block_ids=composition,
                    custom_instructions=None,
                    configuration_source="tenant_custom",
                    revision=1,
                    created_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            agent.prompt_authority = "blocks"
            agent.system_prompt = None
            agent.custom_instructions = None
            agent.updated_at = now
            await session.commit()

        # Chat preparation serves both the tenant block rows and the resolved
        # prompt configs from shared caches; without this invalidation every
        # worker keeps pairing the new config with stale rows for a full TTL.
        tenant = get_current_tenant()
        if isinstance(tenant, str) and tenant:
            await invalidate_db_prompt_block_rows_cache(tenant)
            for block_name in imported_ids:
                invalidate_prompt_block_cache(block_name, tenant_id=tenant)
        prompt_config_service = await get_prompt_config_service()
        await prompt_config_service.invalidate_prompt_config_cache()

        status = await PromptAuthorityService.get_status(agent_id)
        status["will_activate_dormant_system_prompt"] = will_activate_dormant_system_prompt
        return status


__all__ = [
    "LEGACY_CUSTOM_BLOCK_NAME",
    "LEGACY_SYSTEM_BLOCK_NAME",
    "PromptAuthorityService",
    "PromptAuthorityTransitionError",
    "effective_legacy_custom_instructions",
]
