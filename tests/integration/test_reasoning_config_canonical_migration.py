"""Migration 0342 stores every live reasoning choice as ``reasoning``, on a real migrated tenant database.

Each test owns a migrated tenant database, steps it back to 0341, seeds legacy ``reasoning_effort`` records the way
earlier releases stored them, and runs the real Alembic upgrade. Agent configs, Agent Lab candidates, seeds,
evaluation sources, message responses and recommendation evidence come out holding the exact ``reasoning`` payload
``ReasoningConfig.from_effort`` produces; proposals and history keep their bytes; a second upgrade changes nothing;
and the rewritten records load through the agent and Agent Lab routes and the recommendation validator. A record
holding both keys or an unsupported effort stops the upgrade with its table, row id and path, and nothing changes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from pathlib import Path
from typing import Any
import uuid

from alembic import command
from alembic.config import Config
from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints import agent_lab, agents, shared as shared_endpoint
from app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent
from framework.database.tenant_provisioning import TenantProvisioner
from framework.llm.model_registry import REASONING_EFFORT_VALUES
from framework.llm.reasoning import ReasoningConfig
from framework.models.agent_lab_recommendations import (
    AgentLabEffectiveConfig,
    AgentLabEvidenceSnapshot,
    AgentLabFeedback,
)
from framework.services.agent_lab_recommendations import build_evidence_snapshot, validate_recommendation_configuration
from framework.services.conversation_service import ConversationService
from scripts import reasoning_effort_inventory
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REVISION = "0342_reasoning_config_canonical"
_BEFORE = "0341_guardrail_execution_controls"
_ROOT = Path(__file__).resolve().parents[2]
MODEL = "openai/gpt-5.4"


def _reasoning(effort: str) -> dict[str, Any]:
    return ReasoningConfig.from_effort(effort).model_dump(mode="json", exclude_none=True)


def _alembic(tenant: str) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "migrations"))
    config.attributes["database_url"] = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    return config


async def _upgrade(tenant: str) -> None:
    await asyncio.to_thread(command.upgrade, _alembic(tenant), _REVISION)


async def _rerun_upgrade(tenant: str) -> None:
    config = _alembic(tenant)
    await asyncio.to_thread(command.downgrade, config, _BEFORE)
    await asyncio.to_thread(command.upgrade, config, _REVISION)


async def _sql(statement: str, params: dict[str, Any] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


async def _revision() -> str:
    return (await _sql("SELECT version_num FROM alembic_version"))[0].version_num


async def _llm_config(agent_id: str) -> dict[str, Any]:
    return json.loads((await _sql("SELECT llm_config::text AS v FROM agents WHERE id = :id", {"id": agent_id}))[0].v)


async def _lab(session_id: str) -> dict[str, Any]:
    rows = await _sql("SELECT extra_metadata->'agent_lab' AS v FROM conversations WHERE id = :id", {"id": session_id})
    return rows[0].v


async def _part(part_id: str) -> sa.Row:
    return (await _sql("SELECT content, extra_metadata FROM conversation_parts WHERE id = :id", {"id": part_id}))[0]


async def _snapshot() -> dict[str, list[tuple[Any, ...]]]:
    """Every row of each table the migration reads, as stored text."""
    return {
        "agents": [tuple(row) for row in await _sql("SELECT id, llm_config::text FROM agents ORDER BY id")],
        "conversations": [
            tuple(row) for row in await _sql("SELECT id, extra_metadata::text FROM conversations ORDER BY id")
        ],
        "conversation_parts": [
            tuple(row)
            for row in await _sql("SELECT id, content, extra_metadata::text FROM conversation_parts ORDER BY id")
        ],
        "evaluation_runs": [
            tuple(row) for row in await _sql("SELECT id, agent_configuration::text FROM evaluation_runs ORDER BY id")
        ],
        "execution_metrics": [
            tuple(row) for row in await _sql("SELECT id, custom_metrics::text FROM execution_metrics ORDER BY id")
        ],
    }


async def _insert_agent(llm_config: dict[str, Any]) -> str:
    db = await get_database()
    agent_id = str(uuid.uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=f"Reasoning{uuid.uuid4().hex[:10]}",
                description="Reasoning migration fixture",
                is_system_agent=False,
                llm_config={},
            )
        )
    await _store_llm_config(agent_id, llm_config)
    return agent_id


async def _store_llm_config(agent_id: str, llm_config: dict[str, Any]) -> None:
    """Store ``llm_config`` as raw JSON: pre-0342 rows hold shapes the current llm_config model rejects."""
    await _sql(
        "UPDATE agents SET llm_config = CAST(:config AS json) WHERE id = :id",
        {"config": json.dumps(llm_config), "id": agent_id},
    )


async def _write_lab(session_id: str, lab: dict[str, Any]) -> None:
    await _sql(
        "UPDATE conversations SET extra_metadata = jsonb_set(extra_metadata, '{agent_lab}', CAST(:lab AS jsonb)) "
        "WHERE id = :id",
        {"lab": json.dumps(lab), "id": session_id},
    )


def _inventory(tenant: str) -> dict[str, Any]:
    with reasoning_effort_inventory.connect_read_only(tenant) as connection:
        return reasoning_effort_inventory.inventory(connection)


def _app(principal: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.dependency_overrides[agents.get_current_user] = lambda: principal
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    return app


@pytest_asyncio.fixture
async def lab_client(processing_tenant: str, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    db = await get_database()
    await bootstrap_tenant(db)
    registry = DatabaseBackedRegistry()
    # The tenant is bootstrapped while its schema is at head. The tests then walk it back to 0341/0342, a schema
    # the current bootstrap cannot write, so the registry must not bootstrap again on its first request.
    await registry.ensure_tenant_ready()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    try:
        previous = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous = None
    shared_endpoint.set_agent_registry(registry)
    principal = authenticated_principal_fixture(
        user_id=f"reasoning-migration-{uuid.uuid4().hex[:8]}",
        tenant_name=processing_tenant,
        token_scopes=(MACHINE_TENANT_ADMIN_SCOPE,),
    )
    try:
        transport = httpx.ASGITransport(app=_app(principal))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver/api/v1") as client:
            yield client
    finally:
        shared_endpoint.set_agent_registry(previous)


def _evaluation_source(runtime_overrides: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": f"run_{uuid.uuid4().hex[:12]}",
        "attempt_id": f"attempt_{uuid.uuid4().hex[:12]}",
        "question_id": f"question_{uuid.uuid4().hex[:12]}",
        "turns": [{"question": "What is 2 + 2?", "expected_answer": "4"}],
        "eval_environment": None,
        "tool_mocks": [],
        "judge_model_id": MODEL,
        "judge_reasoning": {"mode": "effort", "effort": "low"},
        "judge_max_tokens": 2048,
        "runtime_overrides": runtime_overrides,
        "request_overrides": {},
        "verdict": None,
        "source_config_fingerprint": None,
        "baseline_configuration_verified": False,
    }


async def test_upgrade_rewrites_live_reasoning_effort_and_leaves_history(lab_client, processing_tenant):
    client = lab_client
    await asyncio.to_thread(command.downgrade, _alembic(processing_tenant), _BEFORE)
    assert await _revision() == _BEFORE

    # An Agent Lab session, created through its route while every agent row still validates, then stored in the
    # legacy shape of earlier releases.
    source_agent = await _insert_agent(
        {"model": MODEL, "temperature": 0.3, "reasoning": {"mode": "effort", "effort": "high"}}
    )
    created = await client.post("/agent-lab/sessions", json={"candidate_ids": [source_agent]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    # Agent configs: one per legal effort, a null legacy key beside canonical reasoning, and a canonical config.
    await _store_llm_config(source_agent, {"model": MODEL, "temperature": 0.3, "reasoning_effort": "high"})
    legacy_agents = {
        effort: source_agent
        if effort == "high"
        else await _insert_agent({"model": MODEL, "temperature": 0.3, "reasoning_effort": effort})
        for effort in sorted(REASONING_EFFORT_VALUES)
    }
    null_legacy_agent = await _insert_agent(
        {"model": MODEL, "reasoning": {"mode": "effort", "effort": "high"}, "reasoning_effort": None}
    )
    canonical_agent = await _insert_agent({"model": MODEL, "reasoning": {"mode": "disabled"}})

    lab = await _lab(session_id)
    [candidate] = lab["candidates"]
    candidate["runtime_defaults"] = {
        **{key: value for key, value in candidate["runtime_defaults"].items() if key != "reasoning"},
        "reasoning_effort": "high",
    }
    candidate["runtime_overrides"] = {"reasoning_effort": "none", "temperature": 0.5}
    evaluation_source = _evaluation_source({"model": MODEL, "reasoning_effort": "medium"})
    proposal = {
        "id": "proposal-1",
        "title": "Think harder",
        "hypothesis": "The answer skipped a decomposition step.",
        "changes": [{"path": "reasoning_effort", "operation": "set", "rationale": "More reasoning.", "value": "xhigh"}],
        "effective_config": {"runtime_overrides": {"reasoning_effort": "xhigh"}},
        "expected_tradeoffs": "Slower and costlier.",
    }
    lab.update(
        {
            "source_seed": {
                "source_conversation_id": f"conv_{uuid.uuid4().hex[:12]}",
                "source_assistant_part_id": f"part_{uuid.uuid4().hex[:12]}",
                "source_user_part_id": f"part_{uuid.uuid4().hex[:12]}",
                "source_agent_id": source_agent,
                "source_runtime_defaults": {"model": MODEL, "reasoning_effort": "low"},
            },
            "evaluation_source": evaluation_source,
            "auto": {"mode": "auto", "proposals": [{"proposal": proposal, "status": "recommended"}]},
        }
    )
    await _write_lab(session_id, lab)

    message_part_id = f"lab_message_{uuid.uuid4().hex[:12]}"
    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content="Explain the plan.",
        part_id=message_part_id,
        extra_metadata={
            "agent_lab_event": "message",
            "message_id": message_part_id,
            "responses": [
                {
                    "candidate_id": candidate["id"],
                    "message_id": f"{message_part_id}_0",
                    "content": "The plan.",
                    "observed": True,
                    "runtime_overrides": {"reasoning_effort": "xhigh"},
                    "effective_config": {"runtime_overrides": {"reasoning_effort": "none", "temperature": 0.2}},
                },
                {
                    "candidate_id": candidate["id"],
                    "message_id": f"{message_part_id}_1",
                    "content": "Another plan.",
                    "observed": True,
                    "runtime_overrides": {"reasoning": {"mode": "effort", "effort": "low"}},
                },
            ],
        },
    )
    evidence = build_evidence_snapshot(
        session_id=session_id,
        source_conversation_id=lab["source_seed"]["source_conversation_id"],
        source_agent_id=source_agent,
        source_agent_name="Source",
        source_user_part_id=lab["source_seed"]["source_user_part_id"],
        source_assistant_part_id=lab["source_seed"]["source_assistant_part_id"],
        source_assistant_call_id=None,
        current_agent_config={"id": source_agent, "llm_config": {"model": MODEL, "reasoning_effort": "high"}},
        evaluation_context=evaluation_source,
        source_trace={"calls": []},
        observed_request_snapshot={"params": {"model": MODEL, "reasoning_effort": "high"}},
        feedback=AgentLabFeedback(text="Be more thorough."),
        messages=[{"role": "user", "content": "What is 2 + 2?", "part_id": "part_user"}],
        available_options={"models": [MODEL], "tools": [], "skills": [], "artifacts": [], "prompt_blocks": []},
    )
    evidence_part_id = f"lab_evidence_{uuid.uuid4().hex[:12]}"
    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content=evidence.model_dump_json(),
        part_id=evidence_part_id,
        extra_metadata={"agent_lab_event": "recommendation_evidence", "attempt_id": "attempt-1"},
    )

    # History that keeps its legacy names.
    history_conversation = await ConversationService.create_conversation(
        owner_user_id="reasoning-history", title="History", agent_id=source_agent
    )
    await ConversationService.add_system_event_part(
        conversation_id=history_conversation.id,
        content='<system_event from_reasoning_effort="low" to_reasoning_effort="high"/>',
        part_id=f"chat_change_{uuid.uuid4().hex[:12]}",
        extra_metadata={"chat_change_reasoning_effort_from": "low", "chat_change_reasoning_effort_to": "high"},
    )
    await _sql(
        "INSERT INTO evaluation_runs (id, owner_user_id, question_set_ids, judge_model_id, judge_reasoning, "
        "agent_configuration, created_at, updated_at) VALUES (:id, 'reasoning-history', '[]'::jsonb, :model, "
        "CAST(:judge AS jsonb), CAST(:configuration AS jsonb), now(), now())",
        {
            "id": f"run_{uuid.uuid4().hex[:12]}",
            "model": MODEL,
            "judge": json.dumps({"mode": "effort", "effort": "low"}),
            "configuration": json.dumps(
                {"definition": {"agents": [{"llm_config": {"reasoning_effort": "high"}}]}, "fingerprint": "f" * 64}
            ),
        },
    )
    await _sql(
        "INSERT INTO execution_metrics (id, call_id, execution_type, custom_metrics, timestamp) "
        "VALUES (:id, :call_id, 'agent', CAST(:metrics AS json), now())",
        {
            "id": str(uuid.uuid4()),
            "call_id": f"call_{uuid.uuid4().hex[:12]}",
            "metrics": json.dumps({"primary_reasoning_effort": "high"}),
        },
    )

    before = await _snapshot()
    proposals_before = (await _lab(session_id))["auto"]
    pending = await asyncio.to_thread(_inventory, processing_tenant)
    assert pending["alembic_revisions"] == [_BEFORE]
    assert pending["blocking"] == []
    assert pending["rewrite"] == {
        "agent_llm_config": len(REASONING_EFFORT_VALUES) + 1,
        "agent_lab_candidates": 1,
        "agent_lab_source_seed": 1,
        "agent_lab_evaluation_source": 1,
        "agent_lab_message_responses": 1,
        "agent_lab_recommendation_evidence": 1,
    }
    assert pending["left_unchanged"] == {
        "agent_lab_recommendation_proposals": 1,
        "evaluation_run_configurations": 1,
        "chat_configuration_events": 1,
        "execution_metrics": 1,
    }

    await _upgrade(processing_tenant)
    assert await _revision() == _REVISION

    for effort, agent_id in legacy_agents.items():
        assert await _llm_config(agent_id) == {"model": MODEL, "temperature": 0.3, "reasoning": _reasoning(effort)}
    assert _reasoning("none") == {"mode": "disabled"}
    assert _reasoning("high") == {"mode": "effort", "effort": "high"}
    assert await _llm_config(null_legacy_agent) == {"model": MODEL, "reasoning": {"mode": "effort", "effort": "high"}}

    migrated_lab = await _lab(session_id)
    [migrated_candidate] = migrated_lab["candidates"]
    assert migrated_candidate["runtime_defaults"] == {
        **{key: value for key, value in candidate["runtime_defaults"].items() if key != "reasoning_effort"},
        "reasoning": {"mode": "effort", "effort": "high"},
    }
    assert migrated_candidate["runtime_overrides"] == {"temperature": 0.5, "reasoning": {"mode": "disabled"}}
    assert migrated_lab["source_seed"]["source_runtime_defaults"] == {
        "model": MODEL,
        "reasoning": {"mode": "effort", "effort": "low"},
    }
    assert migrated_lab["evaluation_source"] == {
        **evaluation_source,
        "runtime_overrides": {"model": MODEL, "reasoning": {"mode": "effort", "effort": "medium"}},
    }
    assert migrated_lab["auto"] == proposals_before

    message = (await _part(message_part_id)).extra_metadata
    assert [(response["runtime_overrides"], response.get("effective_config")) for response in message["responses"]] == [
        (
            {"reasoning": {"mode": "effort", "effort": "xhigh"}},
            {"runtime_overrides": {"temperature": 0.2, "reasoning": {"mode": "disabled"}}},
        ),
        ({"reasoning": {"mode": "effort", "effort": "low"}}, None),
    ]

    evidence_row = await _part(evidence_part_id)
    migrated_evidence = json.loads(evidence_row.content)
    expected_evidence = evidence.model_dump(mode="json")
    expected_evidence["current_agent_config"]["llm_config"] = {
        "model": MODEL,
        "reasoning": {"mode": "effort", "effort": "high"},
    }
    expected_evidence["evaluation_context"]["runtime_overrides"] = {
        "model": MODEL,
        "reasoning": {"mode": "effort", "effort": "medium"},
    }
    assert migrated_evidence == expected_evidence
    assert migrated_evidence["observed_request_snapshot"] == {"params": {"model": MODEL, "reasoning_effort": "high"}}
    assert evidence_row.content == AgentLabEvidenceSnapshot.model_validate(expected_evidence).model_dump_json()

    after = await _snapshot()
    rewritten_agents = {*legacy_agents.values(), null_legacy_agent}
    assert [row for row in after["agents"] if row[0] not in rewritten_agents] == [
        row for row in before["agents"] if row[0] not in rewritten_agents
    ]
    assert [row for row in after["conversations"] if row[0] != session_id] == [
        row for row in before["conversations"] if row[0] != session_id
    ]
    rewritten_parts = {message_part_id, evidence_part_id}
    assert [row for row in after["conversation_parts"] if row[0] not in rewritten_parts] == [
        row for row in before["conversation_parts"] if row[0] not in rewritten_parts
    ]
    assert after["evaluation_runs"] == before["evaluation_runs"]
    assert after["execution_metrics"] == before["execution_metrics"]

    migrated = await asyncio.to_thread(_inventory, processing_tenant)
    assert migrated["alembic_revisions"] == [_REVISION]
    assert migrated["blocking"] == []
    assert set(migrated["rewrite"].values()) == {0}
    assert migrated["agent_llm_config_values"] == []
    assert migrated["left_unchanged"] == pending["left_unchanged"]

    await _rerun_upgrade(processing_tenant)
    assert await _snapshot() == after

    # The rewritten records load through the routes and services that re-validate them, once the later revisions
    # that the current code reads (0364 rewrites the proposals 0342 keeps) are applied.
    await asyncio.to_thread(command.upgrade, _alembic(processing_tenant), "head")
    for agent_id in (*legacy_agents.values(), null_legacy_agent, canonical_agent):
        response = await client.get(f"/agents/{agent_id}")
        assert response.status_code == 200, response.text
        assert response.json()["llm_config"] == await _llm_config(agent_id)
    loaded = await client.get(f"/agent-lab/sessions/{session_id}")
    assert loaded.status_code == 200, loaded.text
    session = loaded.json()
    assert session["candidates"][0]["runtime_overrides"]["reasoning"]["mode"] == "disabled"
    assert "reasoning_effort" not in session["candidates"][0]["runtime_overrides"]
    assert session["source_seed"]["source_runtime_defaults"]["reasoning"]["effort"] == "low"
    assert session["evaluation_source"]["runtime_overrides"]["reasoning"] == {"mode": "effort", "effort": "medium"}
    assert session["messages"][0]["responses"][0]["runtime_overrides"]["reasoning"]["effort"] == "xhigh"
    assert session["auto"]["proposals"][0]["proposal"]["changes"][0] == {
        "path": "reasoning",
        "operation": "set",
        "rationale": "More reasoning.",
        "value": {"mode": "effort", "effort": "xhigh"},
    }
    stored_evidence = await ConversationService.get_conversation_part(evidence_part_id, conversation_id=session_id)
    assert stored_evidence is not None
    validate_recommendation_configuration(
        AgentLabEffectiveConfig(runtime_overrides={}),
        AgentLabEvidenceSnapshot.model_validate_json(stored_evidence.content),
    )


@pytest.mark.parametrize(
    ("bad", "error"),
    [
        ("agent_both_keys", r"agents row '[^']+' at llm_config holds both reasoning and reasoning_effort"),
        (
            "candidate_both_keys",
            r"conversations row '[^']+' at extra_metadata\.agent_lab\.candidates\[0\]\.runtime_overrides "
            r"holds both reasoning and reasoning_effort",
        ),
        (
            "response_unsupported_effort",
            r"conversation_parts row '[^']+' at extra_metadata\.responses\[0\]\.effective_config\.runtime_overrides "
            r"holds unsupported reasoning_effort 'extreme'",
        ),
        (
            "evidence_unsupported_effort",
            r"conversation_parts row '[^']+' at content\.current_agent_config\.llm_config "
            r"holds unsupported reasoning_effort 5",
        ),
    ],
)
async def test_upgrade_stops_on_conflicting_or_unsupported_reasoning_effort(lab_client, processing_tenant, bad, error):
    await asyncio.to_thread(command.downgrade, _alembic(processing_tenant), _BEFORE)
    migratable = await _insert_agent({"model": MODEL, "reasoning": {"mode": "effort", "effort": "low"}})
    bad_id: str
    if bad == "agent_both_keys":
        bad_id = await _insert_agent({"model": MODEL, "reasoning": {"mode": "disabled"}, "reasoning_effort": "high"})
    else:
        created = await lab_client.post("/agent-lab/sessions", json={"candidate_ids": [migratable]})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        bad_id = session_id
        if bad == "candidate_both_keys":
            lab = await _lab(session_id)
            lab["candidates"][0]["runtime_overrides"] = {
                "reasoning": {"mode": "disabled"},
                "reasoning_effort": "high",
            }
            await _write_lab(session_id, lab)
        elif bad == "response_unsupported_effort":
            bad_id = f"lab_message_{uuid.uuid4().hex[:12]}"
            await ConversationService.add_system_event_part(
                conversation_id=session_id,
                content="Explain.",
                part_id=bad_id,
                extra_metadata={
                    "agent_lab_event": "message",
                    "message_id": bad_id,
                    "responses": [
                        {
                            "candidate_id": "candidate",
                            "message_id": f"{bad_id}_0",
                            "effective_config": {"runtime_overrides": {"reasoning_effort": "extreme"}},
                        }
                    ],
                },
            )
        else:
            bad_id = f"lab_evidence_{uuid.uuid4().hex[:12]}"
            await ConversationService.add_system_event_part(
                conversation_id=session_id,
                content=json.dumps({"current_agent_config": {"llm_config": {"model": MODEL, "reasoning_effort": 5}}}),
                part_id=bad_id,
                extra_metadata={"agent_lab_event": "recommendation_evidence"},
            )
    # A migratable legacy row stays unchanged when another row stops the upgrade.
    await _store_llm_config(migratable, {"model": MODEL, "reasoning_effort": "low"})
    before = await _snapshot()

    with pytest.raises(RuntimeError, match=error) as raised:
        await _upgrade(processing_tenant)

    assert repr(bad_id) in str(raised.value)
    assert await _revision() == _BEFORE
    assert await _snapshot() == before
    inventory = await asyncio.to_thread(_inventory, processing_tenant)
    assert [message for message in inventory["blocking"] if repr(bad_id) in message] == [str(raised.value)]
    assert await _llm_config(migratable) == {"model": MODEL, "reasoning_effort": "low"}
