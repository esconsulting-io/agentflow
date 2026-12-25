"""Retained effective settings outlive diagnostic snapshots without retaining request content."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.app.endpoints import agent_lab_evaluations, agent_lab_evidence
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationRun,
)
from agentflow_core.llm.llm_parameter_receipts import get_parameters
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.workers.scheduled_job_handlers import (
    handle_agent_lab_trace_phase_reaper,
    handle_llm_request_snapshot_reaper,
)
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("retry_first", [False, True])
async def test_improve_saved_evaluation_after_snapshot_reaper_preserves_actual_candidate_and_judge_settings(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
    retry_first,
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        agent_lab_evidence,
        "tenant_model_payloads",
        AsyncMock(return_value=[{"id": "openai/gpt-5.4", "available": True}]),
    )
    from litellm.exceptions import RateLimitError

    original_provider = litellm_transport.litellm.aresponses
    attempts = 0

    async def provider(**kwargs):
        nonlocal attempts
        attempts += 1
        if retry_first and attempts == 1:
            raise RateLimitError("Fixture transient open refusal", model="openai/gpt-5.4", llm_provider="openai")
        return await original_provider(**kwargs)

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    client, agent_id, candidate_conversation_id = chat
    tenant = get_current_tenant()
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant, token_scopes=("agentflow:admin",))
    judge_conversation = await ConversationService.create_conversation(
        owner_user_id=OWNER, agent_id=agent_id, title="Judge fixture"
    )
    for conversation_id, max_tokens in ((candidate_conversation_id, 1234), (judge_conversation.id, 4321)):
        response = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Find the source.",
                "message_id": str(uuid4()),
                "conversation_id": conversation_id,
                "max_tokens": max_tokens,
                "stream": False,
                "debug": True,
            },
        )
        assert response.status_code == 200, response.text
    assert len(fake_lab_provider) == 2
    assert attempts == (3 if retry_first else 2)
    await drain_outbox(limit=100)
    candidate_parts = await ConversationService.get_conversation_parts(candidate_conversation_id)
    assistant = next(
        part
        for part in candidate_parts
        if part.part_type == "agent_text" and part.status == "completed" and part.content
    )

    candidate_parameters = await get_parameters(candidate_conversation_id, assistant.call_id)
    judge_parameters = await get_parameters(judge_conversation.id)
    assert all(item is not None for item in candidate_parameters), "Actual candidate call parameters must be retained"
    assert [item.max_tokens for item in candidate_parameters] == [1234]
    assert [item.max_tokens for item in judge_parameters] == [4321]
    # Upgrade tooling preserves existing exact evidence before diagnostics expire; it never invents missing rows.
    from agentflow_core.llm.llm_parameter_receipts import backfill_parameter_page

    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM llm_parameter_receipts"))
    inspected = await backfill_parameter_page(after=None, page_size=1)
    # The first key can be the failed dispatch; pagination must not infer its outcome.
    assert inspected["scanned"] == 1
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM llm_parameter_receipts")) == 0
    after, scanned, skipped = None, 0, 0
    for _ in range(5):
        page = await backfill_parameter_page(after=after, page_size=1, apply=True)
        assert db.engine.pool.checkedout() == 0, "A backfill page must release its transaction before the next page"
        scanned += page["scanned"]
        skipped += page["skipped"]
        after = page["next_after"]
        if page["complete"]:
            break
    assert scanned == 2 + int(retry_first)
    assert skipped == int(retry_first)  # The failed dispatch has no matching finalized usage key; do not infer one.
    assert page["complete"] is True
    assert await get_parameters(candidate_conversation_id, assistant.call_id) == candidate_parameters
    assert await get_parameters(judge_conversation.id) == judge_parameters
    assert attempts == (3 if retry_first else 2), "Backfill cannot invoke a provider"
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as wrong_model:
        await agent_lab_evaluations._snapshot_parameters(
            candidate_conversation_id, assistant.call_id, expected_model="openai/gpt-5.4-mini"
        )
    assert wrong_model.value.status_code == 409
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE llm_request_snapshots SET params=jsonb_set(params,'{max_tokens}','9999') "
                "WHERE usage_event_key IN (SELECT usage_event_key FROM llm_usage_events "
                "WHERE conversation_id=:id AND success)"
            ),
            {"id": candidate_conversation_id},
        )
    for apply in (False, True):
        with pytest.raises(ValueError, match="differ from their historical snapshot"):
            await backfill_parameter_page(after=None, page_size=100, apply=apply)
    assert await get_parameters(candidate_conversation_id, assistant.call_id) == candidate_parameters
    configuration = await capture_configuration(agent_id, OWNER)
    run_id, question_id, attempt_id, judge_id = [str(uuid4()) for _ in range(4)]
    reasoning = {"mode": "effort", "effort": "low"}
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            EvaluationRun(
                id=run_id,
                owner_user_id=OWNER,
                status="completed",
                judge_model_id="openai/gpt-5.4",
                judge_reasoning=reasoning,
                agent_configuration=configuration.model_dump(mode="json"),
            )
        )
        await session.flush()
        session.add(
            EvaluationQuestion(
                id=question_id,
                run_id=run_id,
                position=0,
                turns=[
                    {"turn_id": "source", "question": "Find the source.", "expected_answer": "Include the citation."}
                ],
            )
        )
        await session.flush()
        session.add(
            EvaluationCandidateAttempt(
                id=attempt_id,
                question_id=question_id,
                agent_id=agent_id,
                model_id="openai/gpt-5.4",
                reasoning=reasoning,
                candidate_position=0,
                status="completed",
                conversation_id=candidate_conversation_id,
                candidate_answer=assistant.content,
                request_overrides={},
            )
        )
        await session.flush()
        session.add(
            EvaluationJudgeAttempt(
                id=judge_id,
                candidate_attempt_id=attempt_id,
                judge_agent_id=agent_id,
                model_id="openai/gpt-5.4",
                reasoning=reasoning,
                status="completed",
                conversation_id=judge_conversation.id,
                verdict={"verdict": "fail", "reason": "Missing citation"},
            )
        )
        await session.execute(text("UPDATE llm_request_snapshots SET created_at=now()-interval '40 days'"))
        await session.execute(
            text(
                "UPDATE conversation_parts SET started_at=now()-interval '40 days' "
                "WHERE part_type IN ('phase_request','phase_response')"
            )
        )
    reaped = await handle_llm_request_snapshot_reaper(tenant, {"retention_days": 30})
    assert reaped["deleted_snapshots"] == 2 + int(retry_first)
    phases = await handle_agent_lab_trace_phase_reaper(tenant, {"retention_days": 21})
    assert phases["deleted_parts"] > 0
    saved = await agent_lab_evaluations.improve_evaluation_in_lab(run_id, attempt_id, principal)
    assert saved.evaluation_source.runtime_overrides["max_tokens"] == 1234
    assert saved.evaluation_source.judge_max_tokens == 4321
    assert saved.evaluation_source.baseline_configuration_verified is True
    parent = await ConversationService.get_conversation(saved.id)
    evidence = await agent_lab_evidence._build_agent_lab_recommendation_evidence(
        conversation=parent, feedback=agent_lab_evidence.AgentLabFeedback(), current_user=principal
    )
    assert evidence.observed_request_snapshot is None
    assert evidence.observed_request_snapshot_status == "unavailable_or_ambiguous"
    assert evidence.source_assistant_part_id == assistant.id
    assert any(
        message.part_id == assistant.id and message.content == assistant.content for message in evidence.messages
    )
    # The durable record has a closed scalar schema, not a provider request or message-content payload.
    async with db.async_session_factory() as session:
        rows = (await session.execute(text("SELECT row_to_json(p) FROM llm_parameter_receipts p"))).scalars().all()
    assert all(
        set(row)
        == {
            "usage_event_key",
            "conversation_id",
            "call_id",
            "model_id",
            "saved_agent_id",
            "saved_agent_revision",
            "created_at",
            "temperature",
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
            "response_format_type",
            "response_format_sha256",
        }
        for row in rows
    )
    assert "Find the source" not in str(rows)
    assert len(rows) == 2


async def test_parameter_receipts_exclude_content_are_immutable_and_refuse_unconfirmed_or_missing_history(
    processing_tenant, monkeypatch
):
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException
    from sqlalchemy.exc import DBAPIError

    from agentflow_core import request_capture as snapshots
    from agentflow_core.model_requests.parameters import record_parameters, response_format_digest

    principal = authenticated_principal_fixture(user_id="receipt-owner", tenant_name=processing_tenant)
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    context = SimpleNamespace(conversation_id=conversation.id, call_id=f"call_{uuid4().hex}")
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "result",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"value": {"type": "string", "description": "PRIVATE_SCHEMA_TEXT"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    }
    params = {
        "model": "openai/gpt-5.4",
        "max_tokens": 4096,
        "response_format": response_format,
        "api_key": "PRIVATE_CREDENTIAL",
    }
    disabled_key = f"disabled_{uuid4().hex}"
    monkeypatch.setattr(snapshots, "LLM_REQUEST_SNAPSHOT_ENABLED", False)
    assert (
        await snapshots.record_llm_request_snapshot(
            tenant_id=processing_tenant,
            context=context,
            usage_event_key=disabled_key,
            messages=[{"role": "user", "content": "PRIVATE_MESSAGE_TEXT"}],
            tools=None,
            params=params,
            provider_request={"messages": ["PRIVATE_MESSAGE_TEXT"]},
        )
        is False
    )
    race_key = f"race_{uuid4().hex}"
    variants = [{**params, "temperature": value} for value in (0.1, 0.9)]
    outcomes = await asyncio.gather(
        *(
            record_parameters(tenant_id=processing_tenant, context=context, usage_event_key=race_key, params=value)
            for value in variants
        ),
        return_exceptions=True,
    )
    assert sum(outcome is None for outcome in outcomes) == 1
    assert sum(isinstance(outcome, ValueError) for outcome in outcomes) == 1
    winner = next(index for index, outcome in enumerate(outcomes) if outcome is None)
    await record_parameters(
        tenant_id=processing_tenant, context=context, usage_event_key=race_key, params=variants[winner]
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            (await session.execute(text("SELECT * FROM llm_parameter_receipts ORDER BY usage_event_key")))
            .mappings()
            .all()
        )
    assert len(rows) == 2
    raced = next(row for row in rows if row["usage_event_key"] == race_key)
    assert raced["temperature"] == variants[winner]["temperature"]
    assert raced["response_format_type"] == "json_schema"
    assert raced["response_format_sha256"] == response_format_digest(response_format)
    for private in ("PRIVATE_SCHEMA_TEXT", "PRIVATE_CREDENTIAL", "PRIVATE_MESSAGE_TEXT"):
        assert private not in str(rows)
    with pytest.raises(DBAPIError, match="receipts are immutable"):
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE llm_parameter_receipts SET max_tokens=7 WHERE usage_event_key=:key"), {"key": race_key}
            )
    assert await get_parameters(conversation.id) == []  # A prepared request is not a successful provider call.
    with pytest.raises(HTTPException) as missing:
        await agent_lab_evaluations._snapshot_parameters(conversation.id)
    assert missing.value.status_code == 409
    assert missing.value.detail == "The original request parameters were not retained; run a new baseline"


async def test_parameter_receipt_migration_preserves_populated_conversations_and_cascades_with_retention(
    processing_tenant,
):
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    with migration_imports():
        script = ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parents[2] / "alembic.ini")))
        migration = script.get_revision("0402_llm_parameter_receipts").module
    schema = "parameter_receipt_upgrade_" + uuid4().hex

    def exercise(connection):
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text("SELECT set_config('search_path',:path,true)"), {"path": f"{schema},public"})
        connection.execute(text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY,title text)"))
        connection.execute(text("INSERT INTO conversations VALUES('retained','Existing saved conversation')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert connection.execute(text("SELECT * FROM conversations")).all() == [
            ("retained", "Existing saved conversation")
        ]
        connection.execute(
            text("""
            INSERT INTO llm_parameter_receipts(usage_event_key,conversation_id,call_id,model_id,max_tokens)
            VALUES('usage','retained','call','openai/gpt-5.4',1234)
        """)
        )
        connection.execute(text("DELETE FROM conversations WHERE id='retained'"))
        assert connection.scalar(text("SELECT count(*) FROM llm_parameter_receipts")) == 0
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert connection.scalar(text("SELECT count(*) FROM conversations")) == 0

    db = await get_database()
    async with db.engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.run_sync(exercise)
        finally:
            await transaction.rollback()  # Disposable schema and all test rows disappear together.
