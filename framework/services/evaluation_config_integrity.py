"""Detect authored agent/resource drift; live data and deployed code are not frozen."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import PromptBlockDefinition
from framework.database.connection import get_async_session
from framework.llm.reasoning import (
    ReasoningConfig,
    configured_llm_reasoning,
)
from framework.models.enums import ExecutionType
from framework.models.evaluation_configuration import EvaluationAgentConfiguration, EvaluationConfigurationCounts
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.catalog import (
    build_agent_prompt_block_catalog,
    default_prompt_block_ids,
    project_prompt_block_ids,
)
from framework.security.redaction import is_sensitive_key, redact_text
from framework.utils.json_types import JsonObject


class EvaluationConfigurationConflict(ValueError):
    """A saved evaluation configuration can no longer execute unchanged."""


# SQL identifiers and projections are code-owned, never supplied by callers.
# Every resource is read in the same statement, regardless of descendant count.
_PROJECTIONS = {
    "agents": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at','created_by_user_id','extra_metadata',"
    "'icon','icon_type','prompt_chips','sub_agent_count'] || jsonb_build_object("
    "'behavior_metadata',jsonb_build_object('require_approval',a.extra_metadata->'require_approval')) AS value "
    "FROM agents a JOIN reachable r ON r.id=a.id",
    # archived_at is the link's lifecycle (always NULL here), not authored state; leaving it out keeps fingerprints
    # captured before CQ-093's expand comparable.
    "relationships": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at','archived_at'] AS value "
    "FROM agent_subagents a JOIN reachable r ON r.id=a.parent_id WHERE a.archived_at IS NULL",
    # archived_at is the link's lifecycle (always NULL here), not authored state; leaving it out keeps fingerprints
    # captured before CQ-093's expand comparable.
    "tool_assignments": "SELECT to_jsonb(a) - ARRAY['created_at','updated_at','assignment_source','archived_at'] "
    "AS value FROM agent_tools a JOIN reachable r ON r.id=a.agent_id WHERE a.archived_at IS NULL",
    "tools": "SELECT jsonb_build_object('id',t.id,'name',t.name,'description',t.description,"
    "'function_code',t.function_code,'configuration',t.configuration,'source',t.source,"
    "'available',t.available,'archived_at',t.archived_at) AS value "
    "FROM tools t WHERE t.id IN (SELECT a.tool_id FROM agent_tools a JOIN reachable r ON r.id=a.agent_id "
    "WHERE a.archived_at IS NULL)",
    # archived_at is left out so saved fingerprints stay valid through the CQ-093 expand; the trigger-derived
    # is_active still carries the same liveness until the contract revision.
    "skills": "SELECT to_jsonb(s) - ARRAY['created_at','updated_at','created_by_user_id','archived_at'] AS value "
    "FROM skills s "
    "WHERE s.id IN (SELECT a.skill_id FROM agent_skills a JOIN reachable r ON r.id=a.agent_id "
    "WHERE a.archived_at IS NULL)",
    "skill_files": "SELECT jsonb_build_array(s.skill_id,s.path,s.content) AS value FROM skill_files s "
    "WHERE s.skill_id IN (SELECT a.skill_id FROM agent_skills a JOIN reachable r ON r.id=a.agent_id "
    "WHERE a.archived_at IS NULL)",
    # archived_at is left out and the legacy is_active key is derived from it, keeping saved fingerprints stable
    # across the CQ-093 expand/contract (a linked type that was archived still projects is_active false).
    "artifacts": "SELECT to_jsonb(s) - ARRAY['created_at','updated_at','created_by_user_id','archived_at','is_active'] "
    "|| jsonb_build_object('is_active',s.archived_at IS NULL) AS value FROM artifacts s "
    "WHERE s.id IN (SELECT a.artifact_id FROM agent_artifacts a JOIN reachable r ON r.id=a.agent_id "
    "WHERE a.archived_at IS NULL)",
    # The key keeps its pre-CQ-093 name and value (usable = published and not retired), so saved fingerprints stay
    # comparable across the expand/contract; published_at and archived_at timestamps are lifecycle, not authored state.
    "knowledge_bases": "SELECT jsonb_build_object('id',k.id,'name',k.name,'description',k.description,"
    "'config',k.config,'is_public',k.is_public,'available',k.available,"
    "'is_active',(k.published_at IS NOT NULL AND k.archived_at IS NULL),"
    "'owner_provider',k.owner_provider,'owner_scope_type',k.owner_scope_type,'owner_scope_id',"
    "k.owner_scope_id) AS value "
    "FROM knowledge_bases k WHERE k.id IN (SELECT a.knowledge_base_id FROM agent_knowledge_bases a "
    "JOIN reachable r ON r.id=a.agent_id WHERE a.archived_at IS NULL)",
    # A guardrail instance holds its authored settings; the catalog row contributes its slug and whether it is
    # available, which decides whether the instance runs. Code-owned fields (stage, mode, evaluator) are deployed code.
    # archived_at is the instance's lifecycle (always NULL here); leaving it out keeps earlier fingerprints comparable.
    "guardrails": "SELECT to_jsonb(g) - ARRAY['created_at','updated_at','created_by_user_id','updated_by_user_id',"
    "'assignment_source','archived_at'] || jsonb_build_object('slug',c.slug,'available',c.available) AS value "
    "FROM agent_guardrails g JOIN reachable r ON r.id=g.agent_id "
    "JOIN guardrails c ON c.id=g.guardrail_id AND c.archived_at IS NULL WHERE g.archived_at IS NULL",
    "prompt_configs": "SELECT to_jsonb(p) - ARRAY['created_at','updated_at','created_by_user_id','id',"
    "'configuration_source'] AS value FROM (SELECT DISTINCT ON (c.agent_id) c.* FROM prompt_configs c "
    "JOIN reachable r ON r.id=c.agent_id WHERE c.user_id IS NULL OR c.user_id=:user_id "
    "ORDER BY c.agent_id,(c.user_id IS NOT NULL) DESC) p",
    # Only live rows are read, so the lifecycle columns carry no authored state: archived_at is left out and the
    # legacy is_active key is pinned to true, keeping saved fingerprints stable across the CQ-093 expand/contract.
    "prompt_blocks": "SELECT to_jsonb(p) - ARRAY['created_at','updated_at','created_by_user_id','previous','id',"
    "'archived_at','is_active'] || jsonb_build_object('is_active',true) AS value "
    "FROM prompt_blocks p WHERE p.archived_at IS NULL AND (p.owner_agent_id IN (SELECT id FROM reachable) "
    "OR (p.owner_agent_id IS NULL AND (p.agents='[]'::jsonb OR EXISTS "
    "(SELECT 1 FROM agents a JOIN reachable r ON r.id=a.id WHERE p.agents ? a.name))))",
    "agent_skills": "SELECT jsonb_build_array(a.agent_id,a.skill_id) AS value FROM agent_skills a "
    "JOIN reachable r ON r.id=a.agent_id WHERE a.archived_at IS NULL",
    "agent_artifacts": "SELECT jsonb_build_array(a.agent_id,a.artifact_id) AS value FROM agent_artifacts a "
    "JOIN reachable r ON r.id=a.agent_id WHERE a.archived_at IS NULL",
    "agent_knowledge_bases": "SELECT jsonb_build_array(a.agent_id,a.knowledge_base_id) AS value "
    "FROM agent_knowledge_bases a JOIN reachable r ON r.id=a.agent_id WHERE a.archived_at IS NULL",
}
_CONFIGURATION_QUERY = text(
    "WITH RECURSIVE reachable(id) AS (SELECT id FROM agents WHERE id=:agent_id UNION "  # noqa: S608  # QRY-5[module-constant]: joins only the literal _PROJECTIONS entries above
    "SELECT s.child_id FROM agent_subagents s JOIN reachable r ON r.id=s.parent_id "
    "JOIN agents a ON a.id=s.child_id AND a.archived_at IS NULL WHERE s.archived_at IS NULL) SELECT jsonb_build_object("
    + ",".join(
        f"'{name}',(SELECT jsonb_agg(value ORDER BY value::text) FROM ({query}) rows)"  # noqa: S608  # QRY-5[module-constant]: name/query are the literal _PROJECTIONS entries
        for name, query in _PROJECTIONS.items()
    )
    + ")"
)


def without_secrets(value: Any, *, redact_strings: bool = True) -> Any:
    if isinstance(value, dict):
        return {
            key: without_secrets(item, redact_strings=redact_strings)
            for key, item in value.items()
            if not is_sensitive_key(key)
        }
    if isinstance(value, list):
        return [without_secrets(item, redact_strings=redact_strings) for item in value]
    if isinstance(value, str) and redact_strings:
        return redact_text(value, max_chars=max(len(value) * len("[REDACTED]"), 1))
    return value


async def capture_configuration(
    agent_id: str, user_id: str, *, session: AsyncSession | None = None
) -> EvaluationAgentConfiguration:
    """Capture sanitized authored definitions and a stable hash in one consistent read."""
    return (await _capture_configuration(agent_id, user_id, session=session))[0]


async def _capture_configuration(
    agent_id: str, user_id: str, *, session: AsyncSession | None = None
) -> tuple[EvaluationAgentConfiguration, str]:
    if session is None:
        async with get_async_session() as owned_session:
            configuration = await _read_configuration(agent_id, user_id, owned_session)
    else:
        configuration = await _read_configuration(agent_id, user_id, session)
    # The snapshot owns plain JSON values, not ORM state. Release our lease before
    # redacting large authored definitions; caller-owned transactions stay theirs.
    return await asyncio.to_thread(_project_configuration, agent_id, configuration)


async def _read_configuration(agent_id: str, user_id: str, session: AsyncSession) -> dict[str, Any]:
    configuration = (
        await session.execute(_CONFIGURATION_QUERY, {"agent_id": agent_id, "user_id": user_id})
    ).scalar_one()
    if not configuration["agents"]:
        raise EvaluationConfigurationConflict("The source agent no longer exists; start a new comparison")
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
                "tags": list(block.tags),
                "order": block.order,
                "ttl": block.ttl,
                "default_enabled": block.default_enabled,
                "roles": list(block.roles),
                "direct_only": block.direct_only,
                "supports_evaluation": block.supports_evaluation,
                "agents": list(block.agents),
            }
            for block in prompt_block_registry.get_all_blocks()
            if not block.agents or names.intersection(block.agents)
        ],
        key=lambda block: block["name"],
    )
    return configuration


def _project_configuration(agent_id: str, configuration: dict[str, Any]) -> tuple[EvaluationAgentConfiguration, str]:
    legacy_encoded = json.dumps(
        without_secrets(configuration, redact_strings=False), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    legacy_fingerprint = hashlib.sha256(legacy_encoded.encode()).hexdigest()
    for tool in configuration["tools"] or []:
        schema = (tool["configuration"] or {}).get("args_schema")
        if schema is not None:
            # Schema property names can look like credentials; retain their contract without storing secret defaults.
            tool["args_schema_fingerprint"] = hashlib.sha256(
                json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            ).hexdigest()
    definition = without_secrets(configuration)
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    agent = next(row for row in definition["agents"] if row["id"] == agent_id)
    prompt_rows = [
        PromptBlockDefinition(
            name=row["name"],
            description=row["description"],
            message=row["message"],
            type=row["block_type"],
            mode=row["mode"],
            scope=row["scope"],
            tags=row["tags"],
            order=row["order_index"],
            ttl=row["ttl"],
            agents=row["agents"],
            owner_agent_id=row["owner_agent_id"],
            owner_scope=row["owner_scope"],
            body=row["body"],
            available=row["available"],
            revision=row["revision"],
        )
        for row in definition["prompt_blocks"] or []
    ]
    catalog = build_agent_prompt_block_catalog(
        agent_name=agent["name"],
        owner_agent_id=agent_id,
        role=ExecutionType.AGENT,
        db_prompt_blocks=prompt_rows,
    )
    prompt_config = next((row for row in definition["prompt_configs"] or [] if row["agent_id"] == agent_id), None)
    block_ids = (
        project_prompt_block_ids(catalog, prompt_config["block_ids"])
        if prompt_config is not None
        else default_prompt_block_ids(catalog, agent_name=agent["name"])
    )
    counts = EvaluationConfigurationCounts(
        tools=sum(row["agent_id"] == agent_id for row in definition["tool_assignments"] or []),
        prompt_blocks=len(block_ids),
        skills=sum(row[0] == agent_id for row in definition["agent_skills"] or []),
        artifacts=sum(row[0] == agent_id for row in definition["agent_artifacts"] or []),
        knowledge_bases=sum(row[0] == agent_id for row in definition["agent_knowledge_bases"] or []),
        sub_agents=sum(row["parent_id"] == agent_id for row in definition["relationships"] or []),
        guardrails=sum(row["agent_id"] == agent_id for row in definition["guardrails"] or []),
    )
    return EvaluationAgentConfiguration(
        agent_id=agent_id,
        name=agent["name"],
        captured_at=datetime.now(timezone.utc),
        fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
        definition=definition,
        counts=counts,
        model_id=agent["llm_config"].get("model"),
        reasoning=configured_llm_reasoning(agent["llm_config"]) or ReasoningConfig(),
    ), legacy_fingerprint


async def configuration_fingerprint(agent_id: str, user_id: str, *, session: AsyncSession | None = None) -> str:
    return (await _capture_configuration(agent_id, user_id, session=session))[1]


async def require_configuration_fingerprint(
    agent_id: str, user_id: str, expected: str | None, *, session: AsyncSession | None = None, snapshot: bool = False
) -> None:
    if expected is None:
        raise EvaluationConfigurationConflict(
            "This comparison has no preserved agent configuration; start a new comparison"
        )
    actual = (
        (await capture_configuration(agent_id, user_id, session=session)).fingerprint
        if snapshot
        else await configuration_fingerprint(agent_id, user_id, session=session)
    )
    if actual != expected:
        raise EvaluationConfigurationConflict(
            "The agent or its assigned resources changed; start a new comparison before continuing"
        )


# The saved-configuration fields an evaluation request's idempotency fingerprint covers.
_FINGERPRINTED_CONFIGURATION_FIELDS = frozenset(
    {
        "agent_id",
        "fingerprint",
        "baseline_run_id",
        "purpose",
        "source_run_id",
        "source_candidate_position",
        "promotion_session_id",
        "promotion_receipt_id",
        "promotion_request_id",
        "promotion_judge_contract_sha256",
        "skill_preview",
    }
)


def fingerprinted_configuration_fields(agent_configuration: JsonObject) -> JsonObject:
    return {key: value for key, value in agent_configuration.items() if key in _FINGERPRINTED_CONFIGURATION_FIELDS}


async def resolve_run_agent_configuration(
    agent_id: str,
    user_id: str,
    *,
    agent_configuration: JsonObject | None,
    record_agent_configuration: bool,
    source_evaluation: JsonObject | None,
) -> JsonObject | None:
    """Verify a supplied saved configuration or capture the current one, then require the source run's fingerprint."""
    if agent_configuration is not None:
        saved = EvaluationAgentConfiguration.model_validate(agent_configuration)
        if saved.agent_id != agent_id:
            raise ValueError("The saved configuration belongs to a different agent")
        await require_configuration_fingerprint(agent_id, user_id, saved.fingerprint, snapshot=True)
        agent_configuration = saved.model_dump(mode="json")
    elif record_agent_configuration:
        saved = await capture_configuration(agent_id, user_id)
        if source_evaluation is not None:
            saved = saved.model_copy(
                update={
                    "purpose": "validation" if source_evaluation.get("validation_question_set_ids") else "comparison",
                    "source_run_id": source_evaluation["run_id"],
                }
            )
        agent_configuration = saved.model_dump(mode="json")
    if source_evaluation is not None and (record_agent_configuration or agent_configuration is not None):
        await require_configuration_fingerprint(agent_id, user_id, source_evaluation.get("source_config_fingerprint"))
    return agent_configuration
