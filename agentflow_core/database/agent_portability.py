"""An agent's assigned resources, read for the portable agent export.

Each function runs inside the caller's session, so the export reads every assignment from one snapshot.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import JsonObjectBag
from agentflow_core.database.migration_models import Agent

_RESOURCE_QUERY = text("""
SELECT jsonb_build_object(
  'tool_ids', (SELECT COALESCE(jsonb_agg(tool_id::text ORDER BY tool_id), '[]')
               FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL),
  'skill_ids', (SELECT COALESCE(jsonb_agg(skill_id::text ORDER BY skill_id), '[]')
               FROM agent_skills WHERE agent_id=:id AND archived_at IS NULL),
  'artifact_type_ids', (SELECT COALESCE(jsonb_agg(artifact_id::text ORDER BY artifact_id), '[]')
               FROM agent_artifacts WHERE agent_id=:id AND archived_at IS NULL),
  'knowledge_base_ids', (SELECT COALESCE(jsonb_agg(knowledge_base_id::text ORDER BY knowledge_base_id), '[]')
               FROM agent_knowledge_bases WHERE agent_id=:id AND archived_at IS NULL),
  'parent_ids', (SELECT COALESCE(jsonb_agg(parent_id ORDER BY parent_id), '[]')
               FROM agent_subagents WHERE child_id=:id AND archived_at IS NULL),
  'sub_agent_assignment_overrides', (SELECT COALESCE(jsonb_object_agg(child_id, config), '{}')
               FROM agent_subagents WHERE parent_id=:id AND archived_at IS NULL AND config <> '{}'::jsonb),
  'sub_agent_ids', (SELECT COALESCE(jsonb_agg(child_id ORDER BY child_id), '[]')
               FROM agent_subagents WHERE parent_id=:id AND archived_at IS NULL),
  'guardrails', EXISTS(SELECT 1 FROM agent_guardrails WHERE agent_id=:id AND archived_at IS NULL),
  'prompt_block_ids', (SELECT block_ids FROM prompt_configs WHERE agent_id=:id AND user_id IS NULL),
  'required_tool_ids', (SELECT COALESCE(jsonb_agg(tool_id::text ORDER BY tool_id), '[]')
               FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL AND assignment_source='system_default'
                AND (config->>'_managed_by_tool_requirement'='true' OR config->>'_managed_by_kb_capability'='true')),
  'tool_configs', (SELECT COALESCE(jsonb_object_agg(tool_id::text, config), '{}')
               FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL))
""")

_REFERENCE_QUERY = text("""
SELECT COALESCE(jsonb_agg(jsonb_build_object('kind',kind,'id',id,'name',name) ORDER BY kind,id),'[]')
FROM (
  SELECT CASE WHEN a.assignment_source='system_default' AND
    (a.config->>'_managed_by_tool_requirement'='true' OR a.config->>'_managed_by_kb_capability'='true')
    THEN 'required_tool_ids' ELSE 'tool_ids' END AS kind, t.id::text AS id, t.name
    FROM agent_tools a JOIN tools t ON t.id=a.tool_id WHERE a.agent_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'skill_ids', s.id::text, s.name FROM agent_skills a JOIN skills s ON s.id=a.skill_id
    WHERE a.agent_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'artifact_type_ids', s.id::text, s.name FROM agent_artifacts a JOIN artifacts s ON s.id=a.artifact_id
    WHERE a.agent_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'knowledge_base_ids', s.id::text, s.name FROM agent_knowledge_bases a
    JOIN knowledge_bases s ON s.id=a.knowledge_base_id WHERE a.agent_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'parent_ids', s.id, s.name FROM agent_subagents a JOIN agents s ON s.id=a.parent_id
    WHERE a.child_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'sub_agent_ids', s.id, s.name FROM agent_subagents a JOIN agents s ON s.id=a.child_id
    WHERE a.parent_id=:id AND a.archived_at IS NULL
  UNION ALL SELECT 'prompt_block_ids', b.value, b.value FROM prompt_configs c,
    LATERAL jsonb_array_elements_text(c.block_ids) b(value) WHERE c.agent_id=:id AND c.user_id IS NULL
) reference_rows
""")


async def load_agent(session: AsyncSession, agent_id: str) -> Agent | None:
    """The agent row, or None when it does not exist."""
    return await session.get(Agent, agent_id)


async def read_portable_resources(session: AsyncSession, agent_id: str) -> JsonObjectBag:
    """The agent's active resource assignments, guardrail presence, prompt composition and tool configs."""
    return (await session.execute(_RESOURCE_QUERY, {"id": agent_id})).scalar_one()


async def read_resource_references(session: AsyncSession, agent_id: str) -> Any:
    """``kind``, ``id`` and ``name`` of every resource the agent references, ordered by kind then id."""
    return (await session.execute(_REFERENCE_QUERY, {"id": agent_id})).scalar_one()
