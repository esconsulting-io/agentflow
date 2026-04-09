"""
Tenant bootstrap — idempotent convergence of code-defined system data into a tenant DB.

Follows the Kubernetes reconciliation loop pattern (level-triggered, idempotent):
- Read desired state from code (decorators, registries, specs)
- Read actual state from DB
- Converge actual → desired via idempotent upserts

Called on every startup for the pre-warmed tenant and lazily on first request
for all other tenants. Safe to call repeatedly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from framework.agents.agent_factory import AgentFactory
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class BootstrapResult:
    agents_upserted: int = 0
    relationships_synced: int = 0
    kbs_synced: int = 0
    counts_updated: int = 0
    errors: list[str] = field(default_factory=list)


def _build_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    llm_config = config.get("llm_config") or {}
    if config.get("reasoning_effort"):
        llm_config["reasoning_effort"] = config["reasoning_effort"]
    if config.get("max_tokens"):
        llm_config["max_tokens"] = config["max_tokens"]
    if config.get("top_p") is not None:
        llm_config["top_p"] = config["top_p"]
    if config.get("frequency_penalty") is not None:
        llm_config["frequency_penalty"] = config["frequency_penalty"]
    if config.get("presence_penalty") is not None:
        llm_config["presence_penalty"] = config["presence_penalty"]
    return llm_config


def _build_agent_data(cls: type, config: dict[str, Any]) -> dict[str, Any]:
    """Build agent data dict from a decorated class and its dumped config."""
    agent_name = config.get("name") or cls.__name__

    agent_data: dict[str, Any] = {
        "name": agent_name,
        "description": config.get("description", f"System agent: {agent_name}"),
        "icon": config.get("icon") or "cog",
        "icon_type": config.get("icon_type", "heroicon"),
        "system_prompt": config.get("system_prompt"),
        "custom_instructions": config.get("custom_instructions"),
        "implementation_type": "system",
        "is_active": True,
        "enable_planning": config.get("enable_planning", False),
        "enable_reflection": config.get("enable_reflection", False),
        "enable_retrieval": config.get("enable_retrieval", False),
        "knowledge_bases": config.get("knowledge_bases"),
        "llm_config": _build_llm_config(config),
        "max_turns": config.get("max_turns", 10),
        "max_reflection_attempts": config.get("max_reflection_attempts", 3),
    }
    agent_id = config.get("agent_id")
    if agent_id:
        agent_data["agent_id"] = agent_id
    return agent_data


async def _upsert_system_agents(db: Any) -> int:
    """Upsert all registered system agent implementations into the DB."""
    implementations = AgentFactory.list_implementations()
    upserted = 0

    for _agent_name, cls in implementations.items():
        agent_config = getattr(cls, "_agent_config", None)
        if agent_config is None:
            continue
        config = agent_config.model_dump() if hasattr(agent_config, "model_dump") else agent_config

        agent_data = _build_agent_data(cls, config)
        name = agent_data["name"]

        existing = await db.get_agent_by_name(name)
        if existing and getattr(existing, "implementation_type", "user") != "system":
            continue

        await db.upsert_agent(agent_data)
        upserted += 1

    return upserted


async def _sync_relationships(db: Any) -> int:
    """Sync agent_subagents from _master_agent_names on decorated classes."""
    from sqlalchemy import text

    from framework.agents.sub_agent import SubAgent as SubAgentBase

    implementations = AgentFactory.list_implementations()

    parent_children: dict[str, list[str]] = {}
    for _name, cls in implementations.items():
        if not issubclass(cls, SubAgentBase):
            continue
        master_names = getattr(cls, "_master_agent_names", [])
        agent_config = getattr(cls, "_agent_config", None)
        child_name = (agent_config.name if agent_config else None) or cls.__name__
        for parent_name in master_names:
            parent_children.setdefault(parent_name, []).append(child_name)

    # SubAgent mirrors MainAgent's children so it can delegate to specialists
    main_children = parent_children.get("MainAgent", [])
    if main_children:
        parent_children["SubAgent"] = [n for n in main_children if n != "SubAgent"]

    if not parent_children:
        return 0

    created = 0
    async with db.async_session_factory() as session:
        for parent_name, child_names in parent_children.items():
            parent_id = await session.scalar(
                text(
                    "SELECT agent_id FROM agents "
                    "WHERE name = :name AND implementation_type = 'system' AND is_active = true "
                    "LIMIT 1"
                ),
                {"name": parent_name},
            )
            if not parent_id:
                continue

            for child_name in child_names:
                child_id = await session.scalar(
                    text(
                        "SELECT agent_id FROM agents "
                        "WHERE name = :name AND implementation_type = 'system' AND is_active = true "
                        "LIMIT 1"
                    ),
                    {"name": child_name},
                )
                if not child_id:
                    continue
                result = await session.execute(
                    text(
                        "INSERT INTO agent_subagents (parent_id, child_id) "
                        "VALUES (:parent_id, :child_id) "
                        "ON CONFLICT (parent_id, child_id) DO NOTHING"
                    ),
                    {"parent_id": parent_id, "child_id": child_id},
                )
                created += result.rowcount or 0

        await session.commit()
    return created


async def _sync_counts(db: Any) -> int:
    """Recompute denormalized tool_count and sub_agent_count on system agents."""
    from sqlalchemy import text

    updated = 0
    async with db.async_session_factory() as session:
        tool_rows = await session.execute(
            text("SELECT agent_id, COUNT(*) as count FROM agent_tools WHERE is_active = true GROUP BY agent_id")
        )
        tool_counts = {str(r.agent_id): r.count for r in tool_rows}

        sub_rows = await session.execute(
            text("SELECT parent_id, COUNT(*) as count FROM agent_subagents GROUP BY parent_id")
        )
        sub_counts = {str(r.parent_id): r.count for r in sub_rows}

        agents_result = await session.execute(text("SELECT agent_id FROM agents WHERE implementation_type = 'system'"))
        for row in agents_result:
            aid = str(row.agent_id)
            await session.execute(
                text("UPDATE agents SET tool_count = :tc, sub_agent_count = :sc WHERE agent_id = :aid"),
                {"tc": tool_counts.get(aid, 0), "sc": sub_counts.get(aid, 0), "aid": aid},
            )
            updated += 1

        await session.commit()
    return updated


async def bootstrap_tenant(db: Any) -> BootstrapResult:
    """Ensure a tenant DB contains current system agents, tools, KBs, and relationships.

    Idempotent. Level-triggered (compares desired vs actual, not events).
    Safe to call on every startup and first-request-per-tenant.
    """
    result = BootstrapResult()

    try:
        result.agents_upserted = await _upsert_system_agents(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"Agent upsert failed: {e}")
        logger.warning(f"Tenant bootstrap: agent upsert failed: {e}")

    try:
        result.relationships_synced = await _sync_relationships(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"Relationship sync failed: {e}")
        logger.warning(f"Tenant bootstrap: relationship sync failed: {e}")

    try:
        from framework.knowledge.system_kbs import sync_system_kbs

        kb_stats = await sync_system_kbs(db)
        result.kbs_synced = kb_stats.get("kbs_upserted", 0)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"KB sync failed: {e}")
        logger.warning(f"Tenant bootstrap: KB sync failed: {e}")

    try:
        result.counts_updated = await _sync_counts(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"Count sync failed: {e}")
        logger.warning(f"Tenant bootstrap: count sync failed: {e}")

    logger.info(
        f"Tenant bootstrap: {result.agents_upserted} agents, "
        f"{result.relationships_synced} relationships, {result.kbs_synced} KBs"
    )

    return result
