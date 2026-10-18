"""Detect authored agent/resource drift; live data and deployed code are not frozen."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session
from framework.prompts.block_registry import prompt_block_registry
from framework.security.redaction import is_sensitive_key

# SQL identifiers and projections are code-owned, never supplied by callers.
# Every resource is read in the same statement, regardless of descendant count.
_PROJECTIONS = {
    "agents": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at','created_by_user_id','extra_metadata',"
    "'icon','icon_type','prompt_chips','sub_agent_count'] || jsonb_build_object("
    "'behavior_metadata',jsonb_build_object('require_approval',a.extra_metadata->'require_approval')) AS value "
    "FROM agents a JOIN reachable r ON r.id=a.id",
    "relationships": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at'] AS value "
    "FROM agent_subagents a JOIN reachable r ON r.id=a.parent_id WHERE a.is_active",
    "tool_assignments": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at','assignment_source'] AS value "
    "FROM agent_tools a JOIN reachable r ON r.id=a.agent_id WHERE a.is_active",
    "tools": "SELECT jsonb_build_object('id',t.id,'name',t.name,'description',t.description,"
    "'function_code',t.function_code,'configuration',t.configuration,'source',t.source,"
    "'is_active',t.is_active) AS value "
    "FROM tools t WHERE t.id IN (SELECT a.tool_id FROM agent_tools a JOIN reachable r ON r.id=a.agent_id "
    "WHERE a.is_active)",
    "skills": "SELECT to_jsonb(s) - ARRAY['created_at','updated_at','created_by_user_id'] AS value FROM skills s "
    "WHERE s.id IN (SELECT a.skill_id FROM agent_skills a JOIN reachable r ON r.id=a.agent_id WHERE a.is_active)",
    "skill_files": "SELECT jsonb_build_array(s.skill_id,s.path,s.content) AS value FROM skill_files s "
    "WHERE s.skill_id IN (SELECT a.skill_id FROM agent_skills a JOIN reachable r ON r.id=a.agent_id WHERE a.is_active)",
    "artifacts": "SELECT to_jsonb(s) - ARRAY['created_at','updated_at','created_by_user_id'] AS value FROM artifacts s "
    "WHERE s.id IN (SELECT a.artifact_id FROM agent_artifacts a JOIN reachable r ON r.id=a.agent_id WHERE a.is_active)",
    "knowledge_bases": "SELECT jsonb_build_object('id',k.id,'name',k.name,'description',k.description,"
    "'config',k.config,'is_public',k.is_public,'available',k.available,'is_active',k.is_active,"
    "'owner_provider',k.owner_provider,'owner_scope_type',k.owner_scope_type,'owner_scope_id',"
    "k.owner_scope_id) AS value "
    "FROM knowledge_bases k WHERE k.id IN (SELECT a.knowledge_base_id FROM agent_knowledge_bases a "
    "JOIN reachable r ON r.id=a.agent_id WHERE a.is_active)",
    # Guardrail assignments contain the runtime instance; the catalog is not consulted at execution.
    "guardrails": "SELECT to_jsonb(g) - ARRAY['created_at','updated_at','created_by_user_id','updated_by_user_id',"
    "'assignment_source'] AS value FROM agent_guardrails g JOIN reachable r ON r.id=g.agent_id WHERE g.is_active",
    "prompt_configs": "SELECT to_jsonb(p) - ARRAY['created_at','updated_at','created_by_user_id','id',"
    "'configuration_source'] AS value FROM (SELECT DISTINCT ON (c.agent_id) c.* FROM prompt_configs c "
    "JOIN reachable r ON r.id=c.agent_id WHERE c.user_id IS NULL OR c.user_id=:user_id "
    "ORDER BY c.agent_id,(c.user_id IS NOT NULL) DESC) p",
    "prompt_blocks": "SELECT to_jsonb(p) - ARRAY['created_at','updated_at','created_by_user_id','previous','id'] "
    "AS value "
    "FROM prompt_blocks p WHERE p.is_active AND (p.owner_agent_id IN (SELECT id FROM reachable) "
    "OR (p.owner_agent_id IS NULL AND (p.agents='[]'::jsonb OR EXISTS "
    "(SELECT 1 FROM agents a JOIN reachable r ON r.id=a.id WHERE p.agents ? a.name))))",
}
for _table, _column in (
    ("agent_skills", "skill_id"),
    ("agent_artifacts", "artifact_id"),
    ("agent_knowledge_bases", "knowledge_base_id"),
):
    _PROJECTIONS[_table] = (
        f"SELECT jsonb_build_array(a.agent_id,a.{_column}) AS value FROM {_table} a "
        "JOIN reachable r ON r.id=a.agent_id WHERE a.is_active"
    )
_CONFIGURATION_QUERY = text(
    "WITH RECURSIVE reachable(id) AS (SELECT id FROM agents WHERE id=:agent_id UNION "
    "SELECT s.child_id FROM agent_subagents s JOIN reachable r ON r.id=s.parent_id "
    "JOIN agents a ON a.id=s.child_id AND a.is_active WHERE s.is_active) SELECT jsonb_build_object("
    + ",".join(
        f"'{name}',(SELECT jsonb_agg(value ORDER BY value::text) FROM ({query}) rows)"
        for name, query in _PROJECTIONS.items()
    )
    + ")"
)


def _without_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_secrets(item) for key, item in value.items() if not is_sensitive_key(key)}
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    return value


async def configuration_fingerprint(agent_id: str, user_id: str, *, session: AsyncSession | None = None) -> str:
    """Hash authored definitions in one consistent read; do not retain the payload."""
    if session is None:
        async with get_async_session() as owned_session:
            return await configuration_fingerprint(agent_id, user_id, session=owned_session)
    configuration = (
        await session.execute(_CONFIGURATION_QUERY, {"agent_id": agent_id, "user_id": user_id})
    ).scalar_one()
    if not configuration["agents"]:
        raise ValueError("The source agent no longer exists; start a new comparison")
    names = {agent["name"] for agent in configuration["agents"]}
    # Static defaults matter too. Dynamic builders are never executed for this guard.
    configuration["registered_prompts"] = sorted(
        [
            {
                "name": block.name,
                "content": block.content,
                "message": block.message,
                "scope": block.scope,
                "mode": block.mode,
                "tags": block.tags,
                "order": block.order,
                "ttl": block.ttl,
                "enabled": block.enabled,
                "default_enabled": block.default_enabled,
                "roles": block.roles,
                "direct_only": block.direct_only,
                "supports_evaluation": block.supports_evaluation,
                "agents": block.agents,
            }
            for block in prompt_block_registry.get_all_blocks()
            if not block.agents or names.intersection(block.agents)
        ],
        key=lambda block: block["name"],
    )
    encoded = json.dumps(_without_secrets(configuration), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


async def require_configuration_fingerprint(
    agent_id: str, user_id: str, expected: str | None, *, session: AsyncSession | None = None
) -> None:
    if expected is None:
        raise ValueError("This comparison has no preserved agent configuration; start a new comparison")
    if await configuration_fingerprint(agent_id, user_id, session=session) != expected:
        raise ValueError("The agent or its assigned resources changed; start a new comparison before continuing")
