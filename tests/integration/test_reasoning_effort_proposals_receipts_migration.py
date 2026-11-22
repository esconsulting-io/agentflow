"""Migration 0364 stores Agent Lab proposals and accepted-turn receipts with ``reasoning``, on a real tenant database.

Each test owns a migrated tenant database, steps it back to 0363, seeds legacy ``reasoning_effort`` records as raw
JSON the way earlier releases stored them, and runs the real Alembic upgrade. Proposals come out with a ``reasoning``
change and effective config, receipts hold the exact request a retry sends today, other rows keep their bytes, a
second upgrade changes nothing, and the session loads through the Agent Lab route. A record holding both keys or a
legacy change that disagrees with its effective config stops the upgrade with its table, row id and path.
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

from app.endpoints import agent_lab, shared as shared_endpoint
from app.endpoints.failed_turn_retry import accepted_chat_request
from app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from app.endpoints.shared import BaseAgentRequest
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services.conversation_service import ConversationService
from framework.services.failed_turn_retry import changed_accepted_fields
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REVISION = "0364_reasoning_effort_proposals_and_receipts"
_BEFORE = "0363_pgvector_iterative_index_scan"
_ROOT = Path(__file__).resolve().parents[2]
MODEL = "openai/gpt-5.4"
MINI = "openai/gpt-5.4-mini"
OWNER = "reasoning-receipts"


def _alembic(tenant: str) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "migrations"))
    config.attributes["database_url"] = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    return config


async def _migrate(tenant: str, action: str, revision: str) -> None:
    await asyncio.to_thread(getattr(command, action), _alembic(tenant), revision)


async def _sql(statement: str, params: dict[str, Any] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


async def _revision() -> str:
    return (await _sql("SELECT version_num FROM alembic_version"))[0].version_num


async def _snapshot() -> dict[str, list[tuple[Any, ...]]]:
    """Every row of each table the migration reads, as stored text."""
    return {
        table: [tuple(row) for row in await _sql(f"SELECT id, extra_metadata::text FROM {table} ORDER BY id")]
        for table in ("conversations", "conversation_runs")
    }


async def _lab(session_id: str) -> dict[str, Any]:
    rows = await _sql("SELECT extra_metadata->'agent_lab' AS v FROM conversations WHERE id = :id", {"id": session_id})
    return rows[0].v


async def _write_lab(session_id: str, lab: dict[str, Any]) -> None:
    await _sql(
        "UPDATE conversations SET extra_metadata = jsonb_set(extra_metadata, '{agent_lab}', CAST(:lab AS jsonb)) "
        "WHERE id = :id",
        {"lab": json.dumps(lab), "id": session_id},
    )


async def _receipt(run_id: str) -> dict[str, Any]:
    rows = await _sql("SELECT extra_metadata FROM conversation_runs WHERE id = :id", {"id": run_id})
    return rows[0].extra_metadata["accepted_request"]


async def _insert_run(conversation_id: str, request: dict[str, Any]) -> str:
    """Store one failed turn whose receipt holds ``request`` as raw JSON."""
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    receipt = {
        "request": request,
        "configuration_fingerprint": "c" * 64,
        "prompt_fingerprint": "p" * 64,
        "prompt_agents": [],
        "principal_id": OWNER,
        "accepted_at": "2026-11-10T12:00:00",
        "user_started_at": "2026-11-10T12:00:00",
        "prior_user_seq": None,
    }
    await _sql(
        "INSERT INTO conversation_runs (id, conversation_id, message_id, user_id, status, started_at, updated_at, "
        "extra_metadata) VALUES (:id, :conversation_id, :message_id, :user_id, 'failed', now(), now(), "
        "CAST(:metadata AS jsonb))",
        {
            "id": run_id,
            "conversation_id": conversation_id,
            "message_id": f"up_{uuid.uuid4().hex[:12]}",
            "user_id": OWNER,
            "metadata": json.dumps({"agent_id": "agent", "accepted_request": receipt}),
        },
    )
    return run_id


def _current_request(message_id: str, **fields: Any) -> dict[str, Any]:
    """The receipt request a chat turn records today for ``fields``."""
    return accepted_chat_request(BaseAgentRequest(message="Plan the rollout.", message_id=message_id, **fields))


def _model_change(from_effort: str, to_effort: str) -> dict[str, Any]:
    return {
        "kind": "model",
        "from_id": MODEL,
        "to_id": MINI,
        "from_reasoning": {"mode": "effort", "effort": from_effort},
        "to_reasoning": {"mode": "effort", "effort": to_effort},
    }


def _proposal(proposal_id: str, changes: list[dict[str, Any]], runtime_overrides: dict[str, Any]) -> dict[str, Any]:
    return {
        "proposal": {
            "id": proposal_id,
            "title": "Think harder",
            "hypothesis": "The answer skipped a decomposition step.",
            "changes": [{"operation": "set", "rationale": "Evidence.", **change} for change in changes],
            "effective_config": {"runtime_overrides": runtime_overrides},
            "expected_tradeoffs": "Slower and costlier.",
        },
        "status": "recommended",
        "revision": 0,
    }


@pytest_asyncio.fixture
async def lab_client(processing_tenant: str) -> AsyncIterator[httpx.AsyncClient]:
    db = await get_database()
    await bootstrap_tenant(db)
    registry = DatabaseBackedRegistry()
    # The tenant is bootstrapped at head; the tests walk it back to 0363, so the registry must not bootstrap again.
    await registry.ensure_tenant_ready()
    try:
        previous = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous = None
    shared_endpoint.set_agent_registry(registry)
    principal = authenticated_principal_fixture(
        user_id=f"reasoning-proposals-{uuid.uuid4().hex[:8]}",
        tenant_name=processing_tenant,
        token_scopes=(MACHINE_TENANT_ADMIN_SCOPE,),
    )
    app = FastAPI()
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver/api/v1") as client:
            yield client
    finally:
        shared_endpoint.set_agent_registry(previous)


async def _lab_session(client: httpx.AsyncClient) -> str:
    db = await get_database()
    agent_id = str(uuid.uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=f"Reasoning{uuid.uuid4().hex[:10]}",
                description="Reasoning migration fixture",
                is_system_agent=False,
                llm_config={"model": MODEL, "reasoning": {"mode": "effort", "effort": "high"}},
            )
        )
    created = await client.post("/agent-lab/sessions", json={"candidate_ids": [agent_id]})
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_upgrade_rewrites_proposals_and_receipts(lab_client, processing_tenant):
    session_id = await _lab_session(lab_client)
    await _migrate(processing_tenant, "downgrade", _BEFORE)
    assert await _revision() == _BEFORE

    lab = await _lab(session_id)
    lab["auto"] = {
        "mode": "auto",
        "proposals": [
            _proposal(
                "proposal-1",
                [{"path": "reasoning_effort", "value": "xhigh"}, {"path": "temperature", "value": 0.2}],
                {"reasoning_effort": "xhigh", "temperature": 0.2},
            ),
            _proposal("proposal-2", [{"path": "model", "value": MINI}], {"model": MINI, "reasoning_effort": None}),
        ],
    }
    await _write_lab(session_id, lab)

    conversation = await ConversationService.create_conversation(owner_user_id=OWNER, title="Receipts")
    # A receipt accepted before the request model converted the legacy fields: the flat effort beside a null
    # ``reasoning``, and the flat pair in its model configuration change.
    early_id = f"up_{uuid.uuid4().hex[:12]}"
    early = _current_request(early_id, conversation_id=conversation.id)
    early["reasoning_effort"] = "none"
    early["chat_configuration_changes"] = [
        {
            "kind": "model",
            "from_id": MODEL,
            "to_id": MINI,
            "from_reasoning": None,
            "to_reasoning": None,
            "from_reasoning_effort": "low",
            "to_reasoning_effort": "high",
        }
    ]
    early_run = await _insert_run(conversation.id, early)
    # A receipt accepted while the request model converted them: canonical values beside null legacy keys.
    late_id = f"up_{uuid.uuid4().hex[:12]}"
    late_fields = {
        "conversation_id": conversation.id,
        "reasoning": {"mode": "effort", "effort": "medium"},
        "chat_configuration_changes": [_model_change("minimal", "max")],
    }
    late = _current_request(late_id, **late_fields)
    late["reasoning_effort"] = None
    late["chat_configuration_changes"][0] |= {"from_reasoning_effort": None, "to_reasoning_effort": None}
    late_run = await _insert_run(conversation.id, late)
    current_id = f"up_{uuid.uuid4().hex[:12]}"
    current_run = await _insert_run(
        conversation.id, _current_request(current_id, conversation_id=conversation.id, reasoning={"mode": "enabled"})
    )

    before = await _snapshot()
    await _migrate(processing_tenant, "upgrade", _REVISION)
    assert await _revision() == _REVISION

    proposals = (await _lab(session_id))["auto"]["proposals"]
    assert [stored["proposal"]["changes"] for stored in proposals] == [
        [
            {
                "operation": "set",
                "rationale": "Evidence.",
                "path": "reasoning",
                "value": {"mode": "effort", "effort": "xhigh"},
            },
            {"operation": "set", "rationale": "Evidence.", "path": "temperature", "value": 0.2},
        ],
        [{"operation": "set", "rationale": "Evidence.", "path": "model", "value": MINI}],
    ]
    assert [stored["proposal"]["effective_config"]["runtime_overrides"] for stored in proposals] == [
        {"temperature": 0.2, "reasoning": {"mode": "effort", "effort": "xhigh"}},
        {"model": MINI},
    ]

    # Each migrated receipt is the request a retry with the equivalent reasoning records today.
    early_retry = _current_request(
        early_id,
        conversation_id=conversation.id,
        reasoning={"mode": "disabled"},
        chat_configuration_changes=[_model_change("low", "high")],
    )
    late_retry = _current_request(late_id, **late_fields)
    for run_id, retry in ((early_run, early_retry), (late_run, late_retry)):
        receipt = await _receipt(run_id)
        assert receipt["request"] == retry
        assert changed_accepted_fields(receipt, {**receipt, "request": retry}) == []

    after = await _snapshot()
    assert [row for row in after["conversations"] if row[0] != session_id] == [
        row for row in before["conversations"] if row[0] != session_id
    ]
    assert [row for row in after["conversation_runs"] if row[0] == current_run] == [
        row for row in before["conversation_runs"] if row[0] == current_run
    ]

    await _migrate(processing_tenant, "downgrade", _BEFORE)
    await _migrate(processing_tenant, "upgrade", _REVISION)
    assert await _snapshot() == after

    await _migrate(processing_tenant, "upgrade", "head")
    loaded = await lab_client.get(f"/agent-lab/sessions/{session_id}")
    assert loaded.status_code == 200, loaded.text
    [first, second] = loaded.json()["auto"]["proposals"]
    assert first["proposal"]["title"] == "Update reasoning; Update temperature"
    assert first["proposal"]["changes"][0]["value"] == {"mode": "effort", "effort": "xhigh"}
    assert second["proposal"]["effective_config"]["runtime_overrides"] == {"model": MINI}


@pytest.mark.parametrize(
    ("bad", "error"),
    [
        (
            "receipt_both_keys",
            r"conversation_runs row '[^']+' at extra_metadata\.accepted_request\.request "
            r"holds both reasoning and reasoning_effort",
        ),
        (
            "proposal_mismatch",
            r"conversations row '[^']+' at extra_metadata\.agent_lab\.auto\.proposals\[0\]\.proposal\.changes\[0\] "
            r"reasoning_effort value does not match its effective config",
        ),
        (
            "proposal_unsupported_effort",
            r"conversations row '[^']+' at extra_metadata\.agent_lab\.auto\.proposals\[0\]\.proposal"
            r"\.effective_config\.runtime_overrides\.reasoning_effort holds unsupported reasoning_effort 'extreme'",
        ),
    ],
)
async def test_upgrade_stops_on_conflicting_or_unsupported_reasoning_effort(lab_client, processing_tenant, bad, error):
    session_id = await _lab_session(lab_client)
    await _migrate(processing_tenant, "downgrade", _BEFORE)
    conversation = await ConversationService.create_conversation(owner_user_id=OWNER, title="Receipts")
    # A migratable legacy receipt stays unchanged when another row stops the upgrade.
    migratable = _current_request(f"up_{uuid.uuid4().hex[:12]}", conversation_id=conversation.id)
    migratable["reasoning_effort"] = "low"
    await _insert_run(conversation.id, migratable)
    if bad == "receipt_both_keys":
        conflicting = _current_request(
            f"up_{uuid.uuid4().hex[:12]}", conversation_id=conversation.id, reasoning={"mode": "disabled"}
        )
        conflicting["reasoning_effort"] = "high"
        bad_id = await _insert_run(conversation.id, conflicting)
    else:
        bad_id = session_id
        lab = await _lab(session_id)
        effort = "extreme" if bad == "proposal_unsupported_effort" else "high"
        lab["auto"] = {
            "mode": "auto",
            "proposals": [
                _proposal("proposal-1", [{"path": "reasoning_effort", "value": "medium"}], {"reasoning_effort": effort})
            ],
        }
        await _write_lab(session_id, lab)
    before = await _snapshot()

    with pytest.raises(RuntimeError, match=error) as raised:
        await _migrate(processing_tenant, "upgrade", _REVISION)

    assert repr(bad_id) in str(raised.value)
    assert await _revision() == _BEFORE
    assert await _snapshot() == before
