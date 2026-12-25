"""A reviewed held-out improvement updates one source version and rolls back without changing grants."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text

from agentflow_core.agents import agent_lab_source_changes as source_changes
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import (
    agent_lab as lab,
    agent_lab_evaluations as improvement,
    agent_lab_evidence,
    agent_lab_post_promotion as checks,
    agent_lab_session_state,
    agent_lab_source_changes as changes,
    catalog_origins,
    evals,
    evaluation_configurations,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration, configuration_fingerprint
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import AgentLabSourceChange, Base, ConversationPart
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_agent_lab_post_promotion import score_run

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


async def test_reviewed_source_apply_compares_and_rolls_back_one_version_with_recovery_and_no_grant_changes(
    processing_tenant,
    processing_tool_catalog,
    monkeypatch,
):
    db = await get_database()

    # Compare the new table's actual migrated physical metadata on this fixture's disposable DB only.
    def parity(connection):
        def included(obj, name, kind, reflected, compare_to):
            table = obj if kind == "table" else getattr(obj, "table", None)
            return table is None or table.name == "agent_lab_source_changes"

        ctx = MigrationContext.configure(
            connection,
            opts={
                "include_object": included,
                "include_name": lambda name, kind, _parent: kind != "table" or name == "agent_lab_source_changes",
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        assert compare_metadata(ctx, Base.metadata) == []

    async with db.engine.connect() as connection:
        await connection.run_sync(parity)

    user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("source-change-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    # The agent's creator acting as a member applies and rolls back; admin rights are not required.
    member_owner = authenticated_principal_fixture(user_id=user.user_id, tenant_name=processing_tenant)
    actor = [user]
    reasoning = ReasoningConfig(mode="effort", effort="low")
    source = await AgentConfigurationService.create_agent(
        user_id=user.user_id,
        audit_principal=user,
        creation_metadata={"evaluation_origin": {"run_id": "prior-reviewed-adoption"}},
        name="Source" + uuid4().hex,
        description="Keep this identity",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        llm_config={"model": "openai/gpt-5.4-mini", "reasoning": reasoning.model_dump(mode="json"), "max_tokens": 4096},
    )
    configuration = await capture_configuration(source.id, user.user_id)
    original_id = await EvaluationRunService.create_run(
        question_set_ids=["working"],
        agent_id=source.id,
        candidates=[
            EvaluationModelConfig(
                model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": 4096}
            )
        ],
        judge_agent_id="EvaluationJudgeAgent",
        judge=EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": 1234}
        ),
        execution_principal=user,
        idempotency_key=uuid4().hex,
        max_cost_usd=Decimal("1"),
        snapshot_questions=[
            EvaluationQuestionInput(turns=[{"question": "Working question", "expected_answer": "Reference"}])
        ],
        agent_configuration=configuration.model_dump(mode="json"),
    )
    contract = capture_judge_contract(
        instructions=evals.JUDGE_INSTRUCTIONS,
        role=evals.EVALUATION_JUDGE_ROLE,
        response_format=evals.EVALUATION_JUDGE_RESPONSE_FORMAT,
    )
    original = await score_run(original_id, contract, target_passes=False)
    initial_attempt = original.questions[0].candidate_attempts[0]
    frozen = EvaluationLabSource(
        run_id=original.id,
        attempt_id=initial_attempt.id,
        question_id=original.questions[0].id,
        turns=original.questions[0].turns,
        eval_environment=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning=reasoning,
        judge_max_tokens=1234,
        judge_contract=contract,
        runtime_overrides=source.llm_config,
        request_overrides={"max_tokens": 4096},
        verdict={"verdict": "fail"},
        source_config_fingerprint=await configuration_fingerprint(source.id, user.user_id),
        baseline_configuration_verified=True,
    )
    source_conversation = await lab.ConversationService.create_conversation(
        owner_user_id=user.user_id, agent_id=source.id, title="Source result", origin_type="user_chat"
    )
    source_user_part = await lab.ConversationService.add_user_message_part(
        conversation_id=source_conversation.id, part_id="up_" + uuid4().hex, content="Working question", seq=1
    )
    # Retained provider-result fixture; no executing writer or paid provider is involved in this source.
    source_answer = ConversationPart(
        id="ap_" + uuid4().hex,
        conversation_id=source_conversation.id,
        part_type=AGENT_TEXT_PART_TYPE,
        seq=2,
        content="Fixture candidate answer",
        status="completed",
    )
    async with db.async_session_factory() as sql, sql.begin():
        sql.add(source_answer)
        await sql.execute(
            text(
                "UPDATE evaluation_candidate_attempts SET conversation_id=:conversation, candidate_answer=:answer "
                "WHERE id=:id"
            ),
            {"conversation": source_conversation.id, "answer": source_answer.content, "id": initial_attempt.id},
        )
    session = await lab.start_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[source.id, source.id],
            title="Review source improvement",
            seed=lab.AgentLabSeedRequest(
                source_conversation_id=source_conversation.id,
                source_user_part_id=source_user_part.id,
                source_assistant_part_id=source_answer.id,
                source_agent_id=source.id,
            ),
        ),
        user,
        evaluation_source=frozen,
    )
    candidate = session.candidates[1]
    block_name = "reviewed_source_" + uuid4().hex
    response = agent_lab_sessions.AgentLabStoredMessageResponse(
        candidate_id=candidate.id,
        message_id="lane_" + uuid4().hex,
        runtime_overrides={"max_tokens": 8192},
        effective_config=CandidateConfigOverrides(
            prompt_blocks=[
                {
                    "name": block_name,
                    "body": "Use the reviewed source instructions.",
                    "description": "Reviewed improvement",
                    "message": "system",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                }
            ]
        ),
    )
    summary_id = session.messages[0].id
    seeded_part = await lab.ConversationService.get_conversation_part(summary_id, conversation_id=session.id)
    stored = agent_lab_sessions.stored_message_responses(seeded_part)
    await agent_lab_session_state._persist_agent_lab_message(
        session_id=session.id,
        message_id=summary_id,
        prompt="Working question",
        stored_responses=[response if item.candidate_id == candidate.id else item for item in stored],
        tool_behavior=session.tool_behavior,
    )
    proposed_model, proposed_reasoning, proposed = improvement._execution_config(frozen, response)
    baseline_model, baseline_reasoning, baseline = improvement._execution_config(
        frozen, agent_lab_sessions.AgentLabStoredMessageResponse(candidate_id="baseline", message_id="baseline")
    )
    link = EvaluationLabRunLink(
        run_id=original.id,
        attempt_id=initial_attempt.id,
        session_id=session.id,
        candidate_ids=[candidate.id],
        scope="question_set",
        baseline_candidate_position=1,
        validation_question_set_ids=["heldout"],
        source_config_fingerprint=frozen.source_config_fingerprint,
    )
    validation_id = await EvaluationRunService.create_run(
        question_set_ids=["heldout"],
        agent_id=source.id,
        candidates=[
            EvaluationModelConfig(model_id=proposed_model, reasoning=proposed_reasoning, request_overrides=proposed),
            EvaluationModelConfig(model_id=baseline_model, reasoning=baseline_reasoning, request_overrides=baseline),
        ],
        judge_agent_id="EvaluationJudgeAgent",
        judge=EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": 1234}
        ),
        execution_principal=user,
        idempotency_key=uuid4().hex,
        max_cost_usd=Decimal("1"),
        source_evaluation=link.model_dump(mode="json"),
        agent_configuration=configuration.model_dump(mode="json"),
        snapshot_questions=[
            EvaluationQuestionInput(turns=[{"question": "Held-out question", "expected_answer": "Reference"}])
        ],
    )
    await score_run(validation_id, contract, target_passes=True)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in (lab.router, changes.router, checks.router, catalog_origins.router, evaluation_configurations.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[lab.get_current_principal] = lambda: actor[0]
    path = f"/api/v1/agent-lab/sessions/{session.id}/messages/{summary_id}/responses/{candidate.id}/promote"
    body = {
        "destination": "source",
        "request_id": str(uuid4()),
        "expected_source_revision": source.revision,
        "evaluation_run_id": validation_id,
        "candidate_position": 0,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        invalid = await client.post(path, json={**body, "name": "Must not rename"})
        assert invalid.status_code == 422, invalid.text
        stale = await client.post(path, json={**body, "expected_source_revision": source.revision + 1})
        assert stale.status_code == 409, stale.text
        adopted = await client.post(
            f"/api/v1/evals/runs/{original_id}/configurations/0/adopt", json={"name": "EvaluatedCopy" + uuid4().hex}
        )
        assert adopted.status_code == 201, adopted.text
        adopted_origin = await client.get(f"/api/v1/catalog/agent/{adopted.json()['agent_id']}/origin")
        assert adopted_origin.status_code == 200, adopted_origin.text
        assert adopted_origin.json()["authoring_reference"] == {
            "kind": "evaluation",
            "id": original_id,
            "candidate_position": 0,
        }
        assert adopted_origin.json()["model_name"] is None
        # The default fork still saves a separate target and exposes only its verified retained authoring source.
        forked = await client.post(
            path,
            json={"name": "ReviewedFork" + uuid4().hex, "evaluation_run_id": validation_id, "candidate_position": 0},
        )
        assert forked.status_code == 201, forked.text
        fork_id = forked.json()["agent_id"]
        origin_path = f"/api/v1/catalog/agent/{fork_id}/origin"
        origin = await client.get(origin_path)
        assert origin.status_code == 200, origin.text
        assert origin.json()["authoring_reference"] == {
            "kind": "agent_lab",
            "id": session.id,
            "candidate_position": None,
        }
        assert origin.json()["model_name"] is None, (
            "The selected candidate model is not evidence of the authoring model"
        )
        assert "Fixture candidate answer" not in origin.text
        actor[0] = authenticated_principal_fixture(
            user_id=canonical_test_user_id("origin-reader-without-lab-access"),
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",),
        )
        hidden_source = await client.get(origin_path)
        assert hidden_source.status_code == 200 and hidden_source.json()["authoring_reference"] is None
        actor[0] = user
        # An ordinary clone must not inherit the source's evaluation provenance or initial receipt.
        copy_source = await capture_configuration(source.id, user.user_id)
        copied = await AgentConfigurationService.create_agent(
            user_id=user.user_id,
            audit_principal=user,
            name="PlainCopy" + uuid4().hex,
            description="Copy",
            parent_ids=[],
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            clone_source_agent_id=source.id,
            clone_source_definition=copy_source.definition,
            clone_source_user_id=user.user_id,
            block_ids=(
                await (await agent_lab_evidence.get_prompt_config_service()).get_effective_prompt_config(
                    agent_id=source.id, user_id=user.user_id
                )
            )["block_ids"],
        )
        assert not ({"agent_lab_origin", "evaluation_origin", "initial_configuration"} & set(copied.metadata))
        assert (await client.get(f"/api/v1/catalog/agent/{copied.id}/origin")).json()["authoring_reference"] is None
        # Catalog origin reads above are admin-only; the creator applies and rolls back as a member.
        actor[0] = member_owner
        # An audit failure must abort the same definition/history/receipt transaction.
        audit = source_changes.record_catalog_mutation
        monkeypatch.setattr(
            source_changes, "record_catalog_mutation", AsyncMock(side_effect=RuntimeError("Audit unavailable"))
        )
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await client.post(path, json=body)
        assert (await AgentDefinitionStore(db).get_agent(source.id)).revision == source.revision
        async with db.async_session_factory() as sql:
            assert (
                await sql.scalar(select(AgentLabSourceChange.id).where(AgentLabSourceChange.agent_id == source.id))
                is None
            )
        monkeypatch.setattr(source_changes, "record_catalog_mutation", audit)
        # Both requests miss the receipt first; the second preflight then observes
        # the first request's committed prompt. Recovery must return that receipt.
        actual_promote = lab._promote_selected_response
        prompt_service = await agent_lab_evidence.get_prompt_config_service()
        actual_prompt_read = prompt_service.get_effective_prompt_config
        both_validating = asyncio.Event()
        first_committed = asyncio.Event()
        prompt_reads = 0

        async def concurrent_prompt_read(**kwargs):
            nonlocal prompt_reads
            prompt_reads += 1
            if prompt_reads == 1:
                before = await actual_prompt_read(**kwargs)
                await asyncio.wait_for(both_validating.wait(), timeout=10)
                return before
            both_validating.set()
            await asyncio.wait_for(first_committed.wait(), timeout=10)
            return await actual_prompt_read(**kwargs)

        async def record_commit(**kwargs):
            result = await actual_promote(**kwargs)
            first_committed.set()
            return result

        with monkeypatch.context() as concurrent_requests:
            concurrent_requests.setattr(prompt_service, "get_effective_prompt_config", concurrent_prompt_read)
            concurrent_requests.setattr(lab, "_promote_selected_response", record_commit)
            accepted = await asyncio.gather(client.post(path, json=body), client.post(path, json=body))
        assert prompt_reads == 2
        assert [r.status_code for r in accepted] == [201, 201], [r.text for r in accepted]
        result = accepted[0].json()
        assert result == accepted[1].json()
        receipt = result["source_change"]
        assert result["agent_id"] == source.id
        assert receipt["before_revision"] == source.revision
        assert receipt["after_revision"] == source.revision + 1
        updated = await AgentDefinitionStore(db).get_agent(source.id)
        assert updated.name == source.name and updated.description == source.description
        assert updated.llm_config["max_tokens"] == 8192
        compare = f"/api/v1/agents/{source.id}/lab-source-changes/{receipt['id']}"
        preview = await client.get(compare)
        assert preview.status_code == 200, preview.text
        assert preview.json()["can_rollback"] is True
        assert preview.json()["before"]["tool_ids"] == preview.json()["after"]["tool_ids"]
        assert {b["block_id"] for b in preview.json()["after"]["owned_prompt_blocks"]} - {
            b["block_id"] for b in preview.json()["before"]["owned_prompt_blocks"]
        } == {block_name}
        assert (
            await client.post(path, json={**body, "expected_source_revision": source.revision + 1})
        ).status_code == 409
        rollback = {"request_id": str(uuid4()), "expected_revision": receipt["after_revision"]}
        # A member who did not create the agent cannot read or roll back its source change.
        actor[0] = authenticated_principal_fixture(
            user_id=canonical_test_user_id("source-change-other-member"), tenant_name=processing_tenant
        )
        assert (await client.get(compare)).status_code == 403
        assert (await client.post(compare + "/rollback", json=rollback)).status_code == 403
        actor[0] = member_owner
        # A post-update check is explicit, binds this exact receipt/source, and retains the validated questions.
        check_path = f"/api/v1/agent-lab/sessions/{session.id}/created-agents/{source.id}/evaluation"
        query = {"source_change_id": receipt["id"]}
        untouched = await client.get(check_path, params=query)
        assert untouched.status_code == 200, untouched.text
        assert untouched.json()["status"] == "not_started"
        monkeypatch.setattr(checks.evals, "require_runnable_evaluation_models", AsyncMock())
        monkeypatch.setattr(
            checks.evals,
            "evaluation_judge_config",
            AsyncMock(
                return_value=(
                    "EvaluationJudgeAgent",
                    EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=reasoning),
                )
            ),
        )
        check_body = {"configuration_fingerprint": receipt["after_fingerprint"], "max_cost_usd": "0.25"}
        headers = {"Idempotency-Key": uuid4().hex}
        paid = await client.post(check_path, params=query, json=check_body, headers=headers)
        assert paid.status_code == 202, paid.text
        repeat = await client.post(check_path, params=query, json=check_body, headers=headers)
        assert repeat.status_code == 202 and repeat.json()["run_id"] == paid.json()["run_id"]
        saved_run = await score_run(paid.json()["run_id"], contract, target_passes=False)
        assert saved_run.agent_configuration["agent_id"] == source.id
        assert saved_run.agent_configuration["fingerprint"] == receipt["after_fingerprint"]
        measured = await client.get(check_path, params=query)
        assert measured.json()["comparison"] == "measured", measured.text
        assert (
            measured.json()["source_passed"],
            measured.json()["validated_passed"],
            measured.json()["saved_agent_passed"],
            measured.json()["changed_from_validation"],
        ) == (0, 1, 0, 1)
        # Rollback's audit failure leaves both the applied source and receipt intact.
        monkeypatch.setattr(
            source_changes, "record_catalog_mutation", AsyncMock(side_effect=RuntimeError("Audit unavailable"))
        )
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await client.post(compare + "/rollback", json=rollback)
        assert (await AgentDefinitionStore(db).get_agent(source.id)).revision == receipt["after_revision"]
        assert (await client.get(compare)).json()["can_rollback"] is True
        monkeypatch.setattr(source_changes, "record_catalog_mutation", audit)
        rolled = await asyncio.gather(
            client.post(compare + "/rollback", json=rollback), client.post(compare + "/rollback", json=rollback)
        )
        assert [r.status_code for r in rolled] == [200, 200], [r.text for r in rolled]
        assert rolled[0].json() == rolled[1].json()
        restored = await AgentDefinitionStore(db).get_agent(source.id)
        assert restored.llm_config == source.llm_config
        assert restored.revision == source.revision + 2
        assert (await client.get(compare)).json()["can_rollback"] is False
        assert (await client.get(check_path, params=query)).json()["comparison"] == "measured"
        assert (
            await client.post(check_path, params=query, json=check_body, headers={"Idempotency-Key": uuid4().hex})
        ).status_code == 409
        assert (
            await client.post(compare + "/rollback", json={**rollback, "request_id": str(uuid4())})
        ).status_code == 409
    async with db.async_session_factory() as sql:
        changes_saved = (
            await sql.scalars(select(AgentLabSourceChange).where(AgentLabSourceChange.agent_id == source.id))
        ).all()
        assert len(changes_saved) == 1
        assert changes_saved[0].rolled_back_by_user_id == user.user_id
        assert changes_saved[0].rollback_revision == restored.revision == rolled[0].json()["rollback_revision"]
