"""Public evaluation runs compare configuration overrides, then adopt or apply a candidate with exact rollback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agents.agent_lab_source_changes import load_source_change_evidence
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app.api_errors import ApiError, api_error_handler, request_validation_error_handler
from agentflow_core.app.endpoints import agent_lab_source_changes, evals as evals_endpoint, evaluation_configurations
from agentflow_core.batch import job_store
from agentflow_core.batch.job_store import mark_completed, mark_processing
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation, ToolModel
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]

_MODEL = "openai/gpt-5.4-mini"
_LOW = {"mode": "effort", "effort": "low"}
_PASS = (
    '{"verdict":"pass","reason":"Matches the expected answer.",'
    '"turns":[{"turn":1,"verdict":"pass","reason":"Matches the expected answer."}]}'
)


async def _active_tool_ids(agent_id: str) -> set[str]:
    assignments = await get_active_agent_tool_assignments(await get_database(), [agent_id])
    return set(assignments[agent_id].tool_ids) if agent_id in assignments else set()


async def _block_ids(agent_id: str, user_id: str) -> list[str]:
    config = await (await get_prompt_config_service()).get_effective_prompt_config(agent_id=agent_id, user_id=user_id)
    assert config is not None
    return list(config["block_ids"])


async def _tool_rows(agent_id: str, tool_ids: list[str]) -> dict[str, tuple[str, bool | None]]:
    async with (await get_database()).async_session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT tool_id::text, assignment_source, (config->>'require_approval')::boolean FROM agent_tools "
                "WHERE agent_id = :agent AND tool_id::text = ANY(:tools) AND archived_at IS NULL"
            ),
            {"agent": agent_id, "tools": tool_ids},
        )
        return {tool_id: (source, approval) for tool_id, source, approval in rows}


async def test_candidate_overrides_dispatch_then_adopt_and_apply_with_assignment_rollback(
    processing_tenant, processing_tool_catalog, monkeypatch
) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    db = await get_database()
    user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("candidate-overrides"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    tools = await ToolService.list_tools_by_names(["calculator", "search_web"])
    assert len(tools) == 2
    kept, narrowed_away = sorted(tools, key=lambda tool: tool.name)
    built_in = await AgentDefinitionStore(db).get_agent_by_name("ResearchAgent")
    assert built_in is not None and built_in.is_system_agent
    custom_tool_id = str(uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ToolModel(
                is_public=True, id=custom_tool_id, name="custom_" + uuid4().hex[:12], description="V1", source="custom"
            )
        )
    source = await AgentConfigurationService.create_agent(
        user_id=user.user_id,
        audit_principal=user,
        name="OverrideSource" + uuid4().hex,
        description="Evaluated in place",
        parent_ids=[],
        tool_ids=[kept.id, narrowed_away.id, custom_tool_id],
        sub_agent_ids=[built_in.id],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        llm_config={"model": _MODEL, "reasoning": _LOW, "max_tokens": 4096},
    )
    source_tools = await _active_tool_ids(source.id)
    assert {kept.id, narrowed_away.id} <= source_tools
    # Bundled defaults keep their provenance and per-agent settings through an apply and its rollback.
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE agent_tools SET assignment_source = 'system_default', "
                "config = CASE WHEN tool_id = CAST(:removed AS uuid) "
                "THEN config || '{\"require_approval\": true}'::jsonb ELSE config END "
                "WHERE agent_id = :agent AND tool_id IN (CAST(:kept AS uuid), CAST(:removed AS uuid))"
            ),
            {"agent": source.id, "kept": kept.id, "removed": narrowed_away.id},
        )
    source_rows = await _tool_rows(source.id, [kept.id, narrowed_away.id])
    assert source_rows[narrowed_away.id] == ("system_default", True)
    unassigned = next(tool for tool in await ToolService.list_tools(include_system=True) if tool.id not in source_tools)
    source_blocks = await _block_ids(source.id, user.user_id)
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=user.user_id,
        question_set=EvaluationQuestionSetInput(
            name="Override comparison",
            questions=[EvaluationQuestionInput(turns=[QuestionTurn(question="What is 2 + 2?", expected_answer="4")])],
        ),
    )

    dispatched: list[dict[str, object]] = []

    async def provider_chat(*, request, id, evaluation: EvalChatContext, **_kwargs):  # noqa: A002
        conversation_id = f"conv_{uuid4().hex[:12]}"
        async with db.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=user.user_id,
                    title=request.title,
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=evaluation.experiment_id,
                )
            )
        if request.response_format is not None:
            return {"conversation_id": conversation_id, "assistant_message": _PASS, "run_status": "completed"}
        dispatched.append(
            {
                "selected_tools": request.selected_tools,
                "prompt_blocks": [block.name for block in request.prompt_blocks or []],
                "temperature": request.temperature,
            }
        )
        if request.selected_tools is None:
            # The agent's configured model was retired: every baseline attempt fails at the provider.
            return {
                "conversation_id": conversation_id,
                "run_status": "failed",
                "error": {"error_type": "NotFoundError", "error_message": "model not found", "status_code": 404},
            }
        return {"conversation_id": conversation_id, "assistant_message": "4", "run_status": "completed"}

    registered_agents: dict[str, object] = {source.id: object()}
    judge_agent = await AgentDefinitionStore(db).get_agent_by_name(evals_endpoint.EVALUATION_JUDGE_AGENT_NAME)
    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id=registered_agents)),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(_db_agent_id=judge_agent.id, config=SimpleNamespace(llm_config={}))
        ),
    )
    monkeypatch.setattr(evals_endpoint, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_chat)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    for router in (evals_endpoint.router, evaluation_configurations.router, agent_lab_source_changes.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: user
    added_block = "concise_answers_" + uuid4().hex[:8]
    candidate_overrides = {
        "runtime_overrides": {"temperature": 1.0},
        "tools": {"remove": [narrowed_away.id, custom_tool_id]},
        "prompt_blocks": {
            "unsaved": [{"name": added_block, "body": "Answer with the number only.", "message": "system"}]
        },
    }
    body = {
        "question_set_ids": [question_set_id],
        "agent_id": source.id,
        "judge": {"model_id": _MODEL, "reasoning": _LOW},
        "candidates": [
            {"model_id": _MODEL, "reasoning": _LOW, "label": "Baseline"},
            {"model_id": _MODEL, "reasoning": _LOW, "label": "Narrowed", "overrides": candidate_overrides},
        ],
    }

    async def run_count() -> int:
        async with db.async_session_factory() as session:
            return await session.scalar(
                text("SELECT count(*) FROM evaluation_runs WHERE owner_user_id = :owner"), {"owner": user.user_id}
            )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        invalid = {
            **body,
            "candidates": [
                body["candidates"][0],
                {
                    **body["candidates"][1],
                    "overrides": {**candidate_overrides, "tools": {"remove": [unassigned.id]}},
                },
            ],
        }
        refused = await client.post("/api/v1/evals/runs", json=invalid, headers={"Idempotency-Key": uuid4().hex})
        assert refused.status_code == 422, refused.text
        assert "Cannot remove tools the agent does not have" in refused.text
        nameless = {"prompt_blocks": {"unsaved": [{"content": "Answer briefly."}]}}
        malformed = await client.post(
            "/api/v1/evals/runs",
            json={**body, "candidates": [body["candidates"][0], {**body["candidates"][1], "overrides": nameless}]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert malformed.status_code == 422, malformed.text
        block = ["body", "candidates", 1, "overrides", "prompt_blocks", "unsaved", 0]
        assert [(error["loc"], error["msg"]) for error in malformed.json()["details"]["errors"]] == [
            ([*block, "name"], "Field required"),
            ([*block, "body"], "Field required"),
            ([*block, "content"], "Extra inputs are not permitted"),
        ]
        refused_preflight = await client.post("/api/v1/evals/runs/preflight", json=invalid)
        assert refused_preflight.status_code == 422, refused_preflight.text
        for placement in ({"message": "user"}, {}):
            user_turn_block = {"name": added_block, "body": "Answer with the number only.", **placement}
            user_turn = {
                **body,
                "candidates": [
                    body["candidates"][0],
                    {**body["candidates"][1], "overrides": {"prompt_blocks": {"unsaved": [user_turn_block]}}},
                ],
            }
            for path in ("/api/v1/evals/runs", "/api/v1/evals/runs/preflight"):
                unsaveable = await client.post(path, json=user_turn, headers={"Idempotency-Key": uuid4().hex})
                assert unsaveable.status_code == 422, unsaveable.text
                assert unsaveable.json()["code"] == "prompt_composition_invalid"
                assert added_block in unsaveable.json()["message"]
        assert await run_count() == 0

        created = await client.post("/api/v1/evals/runs", json=body, headers={"Idempotency-Key": uuid4().hex})
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        candidates = created.json()["candidates"]
        assert [(c["candidate_position"], c["label"]) for c in candidates] == [(0, "Baseline"), (1, "Narrowed")]
        assert candidates[0]["overrides"] is None
        persisted = candidates[1]["overrides"]
        assert persisted["runtime_overrides"] == {"temperature": 1.0}
        # A block that states only message "system" runs for the whole conversation in the system prompt.
        (ran,) = persisted["prompt_blocks"]["unsaved"]
        assert (ran["name"], ran["message"], ran["scope"]) == (added_block, "system", "conversation")

        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        ownership = await mark_processing(run.active_job_id)
        assert ownership is not None
        await evals_endpoint.execute_evaluation_run(
            run_id=run_id,
            current_user=user,
            pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
            ownership=ownership,
        )
        assert await mark_completed(ownership)
        baseline, narrowed = sorted(dispatched, key=lambda item: item["selected_tools"] is not None)
        assert baseline == {"selected_tools": None, "prompt_blocks": [], "temperature": None}
        assert (narrowed["prompt_blocks"], narrowed["temperature"]) == ([added_block], 1.0)
        assert kept.id in narrowed["selected_tools"] and narrowed_away.id not in narrowed["selected_tools"]
        read = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
        assert read["status"] == "failed", read
        rejected = await client.post(f"/api/v1/evals/runs/{run_id}/configurations/0/adopt", json={"name": "Baseline"})
        assert rejected.status_code == 409, rejected.text
        attempt = next(a for a in read["questions"][0]["candidate_attempts"] if a["candidate_position"] == 1)
        assert attempt["label"] == "Narrowed" and attempt["overrides"]["tools"]["remove"] == [
            narrowed_away.id,
            custom_tool_id,
        ]

        adopt_path = f"/api/v1/evals/runs/{run_id}/configurations/1/adopt"
        adopted = await client.post(adopt_path, json={"name": "Adopted" + uuid4().hex})
        assert adopted.status_code == 201, adopted.text
        adopted_id = adopted.json()["agent_id"]
        assert kept.id in await _active_tool_ids(adopted_id)
        assert narrowed_away.id not in await _active_tool_ids(adopted_id)
        assert added_block in await _block_ids(adopted_id, user.user_id)
        assert (await AgentDefinitionStore(db).get_agent(adopted_id)).llm_config["temperature"] == 1.0
        assert await _active_tool_ids(source.id) == source_tools

        revision = (await AgentDefinitionStore(db).get_agent(source.id)).revision
        await evaluation_configurations.check_run_candidate_apply(run_id, 1, expected_revision=revision, principal=user)
        apply_body = {"request_id": str(uuid4()), "expected_revision": revision}
        apply_path = f"/api/v1/evals/runs/{run_id}/configurations/1/apply"
        stale = await client.post(apply_path, json={**apply_body, "expected_revision": revision + 1})
        assert stale.status_code == 409, stale.text
        assert stale.json()["code"] == "agent_revision_conflict"

        async def execute(statement: str, **params: str) -> None:
            async with db.async_session_factory() as session, session.begin():
                assert (await session.execute(text(statement), params)).rowcount == 1

        async def assert_changed_since_run() -> None:
            with pytest.raises(ApiError) as changed:
                await evaluation_configurations.check_run_candidate_apply(
                    run_id, 1, expected_revision=revision, principal=user
                )
            assert (changed.value.status_code, changed.value.code) == (409, "eval_agent_configuration_changed")
            refused_adopt = await client.post(adopt_path, json={"name": "Refused" + uuid4().hex})
            assert refused_adopt.status_code == 409, refused_adopt.text
            assert "changed" in refused_adopt.json()["message"]
            fresh_apply = {"request_id": str(uuid4()), "expected_revision": revision}
            refused_apply = await client.post(apply_path, json=fresh_apply)
            assert refused_apply.status_code == 409, refused_apply.text
            assert refused_apply.json()["code"] == "eval_agent_configuration_changed"
            # The write repeats the comparison under its lock, so a change landing after the check is refused too.
            with monkeypatch.context() as passed_check:
                passed_check.setattr(evaluation_configurations, "_require_unchanged_agent", AsyncMock())
                raced = await client.post(apply_path, json=fresh_apply)
            assert raced.status_code == 409, raced.text
            assert "changed" in raced.json()["message"]
            assert (await AgentDefinitionStore(db).get_agent(source.id)).revision == revision

        describe = "UPDATE tools SET description = :description WHERE id = CAST(:id AS uuid)"
        await execute(describe, description="V2", id=custom_tool_id)
        await assert_changed_since_run()
        await execute(describe, description="V1", id=custom_tool_id)

        assignment = "WHERE agent_id = :agent AND tool_id = CAST(:tool AS uuid)"
        await execute(
            f"UPDATE agent_tools SET archived_at = now() {assignment}",  # noqa: S608
            agent=source.id,
            tool=custom_tool_id,
        )
        await assert_changed_since_run()
        await execute(
            f"UPDATE agent_tools SET archived_at = NULL {assignment}",  # noqa: S608
            agent=source.id,
            tool=custom_tool_id,
        )

        applied = await client.post(apply_path, json=apply_body)
        assert applied.status_code == 200, applied.text
        assert (await client.post(apply_path, json=apply_body)).json() == applied.json()
        receipt = applied.json()["source_change"]
        assert (receipt["origin"], receipt["session_id"]) == ("evaluation_run", run_id)
        assert (receipt["candidate_id"], receipt["message_id"]) == ("position:1", "evaluation_run")
        assert receipt["after_revision"] == revision + 1
        evidence = await load_source_change_evidence(source.id, receipt["id"], user)
        scores = [
            (score.candidate_position, score.completed_attempts, score.passed_attempts) for score in evidence.scores
        ]
        assert scores == [(0, 0, 0), (1, 1, 1)]
        assert narrowed_away.id not in await _active_tool_ids(source.id)
        assert kept.id in await _active_tool_ids(source.id)
        # The saved order renders, so applying keeps it and adds the block after the configured instructions.
        applied_blocks = await _block_ids(source.id, user.user_id)
        assert [block for block in applied_blocks if block != added_block] == source_blocks
        following = applied_blocks[applied_blocks.index(added_block) + 1 :]
        assert {prompt_block_registry.get_block(block).block_type for block in following} <= {"dynamic"}
        assert (await AgentDefinitionStore(db).get_agent(source.id)).llm_config["temperature"] == 1.0

        compare = f"/api/v1/agents/{source.id}/lab-source-changes/{receipt['id']}"
        preview = await client.get(compare)
        assert preview.status_code == 200, preview.text
        assert preview.json()["can_rollback"] is True
        assert set(preview.json()["before"]["tool_ids"]) == source_tools
        assert "assignment_rows" not in preview.json()["before"]
        rolled = await client.post(
            compare + "/rollback",
            json={
                "request_id": str(uuid4()),
                "expected_revision": receipt["after_revision"],
            },
        )
        assert rolled.status_code == 200, rolled.text
        assert (await client.get(compare)).json()["can_rollback"] is False
        assert await _active_tool_ids(source.id) == source_tools
        assert await _block_ids(source.id, user.user_id) == source_blocks
        restored = await AgentDefinitionStore(db).get_agent(source.id)
        assert "temperature" not in restored.llm_config
        assert restored.revision == revision + 2
        assert await _tool_rows(source.id, [kept.id, narrowed_away.id]) == source_rows

        async def ship_default_tool() -> str:
            """Add a new system tool as a default of the built-in sub-agent and the evaluated agent."""
            tool_id = str(uuid4())
            async with db.async_session_factory() as session, session.begin():
                session.add(
                    ToolModel(
                        is_public=True, id=tool_id, name="default_" + tool_id[:8], description="New", source="system"
                    )
                )
                await session.flush()
                for agent_id in (built_in.id, source.id):
                    await session.execute(
                        text(
                            "INSERT INTO agent_tools (agent_id, tool_id, config, assignment_source) "
                            "VALUES (:agent, CAST(:tool AS uuid), '{}'::jsonb, 'system_default')"
                        ),
                        {"agent": agent_id, "tool": tool_id},
                    )
            return tool_id

        # The run still applies after an apply, its rollback and a deploy, when nobody edited the agent.
        await AgentDefinitionStore(db).upsert_agent(
            {
                "name": built_in.name,
                "llm_config": {**built_in.llm_config, "reasoning": {"mode": "effort", "effort": "medium"}},
                "metadata": {},
            },
            preserve_system_overrides=True,
        )
        assert (await AgentDefinitionStore(db).get_agent(built_in.id)).llm_config != built_in.llm_config
        first_default = await ship_default_tool()
        await execute(describe, description="Reworded by a deploy", id=kept.id)
        revision = restored.revision
        for change, undo, params in (
            (
                'UPDATE agents SET llm_config = llm_config || \'{"model": "openai/gpt-5.4-nano"}\' WHERE id = :agent',
                f'UPDATE agents SET llm_config = llm_config || \'{{"model": "{_MODEL}"}}\' WHERE id = :agent',  # noqa: S608
                {"agent": source.id},
            ),
            (
                "UPDATE tools SET function_code = 'edited' WHERE id = CAST(:tool AS uuid)",
                "UPDATE tools SET function_code = NULL WHERE id = CAST(:tool AS uuid)",
                {"tool": custom_tool_id},
            ),
            (
                f"UPDATE agent_tools SET archived_at = NULL {assignment}",  # noqa: S608
                f"UPDATE agent_tools SET archived_at = now() {assignment}",  # noqa: S608
                {"agent": source.id, "tool": unassigned.id},
            ),
        ):
            await execute(change, **params)
            await assert_changed_since_run()
            await execute(undo, **params)
        adopted_after_deploy = await client.post(adopt_path, json={"name": "AdoptedLater" + uuid4().hex})
        assert adopted_after_deploy.status_code == 201, adopted_after_deploy.text
        reapplied = await client.post(
            apply_path, json={"request_id": str(uuid4()), "expected_revision": restored.revision}
        )
        assert reapplied.status_code == 200, reapplied.text
        second_receipt = reapplied.json()["source_change"]
        assert narrowed_away.id not in await _active_tool_ids(source.id)
        second_default = await ship_default_tool()
        await execute(describe, description="Reworded by the next deploy", id=kept.id)
        compare = f"/api/v1/agents/{source.id}/lab-source-changes/{second_receipt['id']}"
        assert (await client.get(compare)).json()["can_rollback"] is True
        # A tool the person adds after the apply still blocks the rollback.
        added = {"agent": source.id, "tool": unassigned.id}
        await execute(f"UPDATE agent_tools SET archived_at = NULL {assignment}", **added)  # noqa: S608
        assert (await client.get(compare)).json()["can_rollback"] is False
        await execute(f"UPDATE agent_tools SET archived_at = now() {assignment}", **added)  # noqa: S608
        rolled_again = await client.post(
            compare + "/rollback",
            json={"request_id": str(uuid4()), "expected_revision": second_receipt["after_revision"]},
        )
        assert rolled_again.status_code == 200, rolled_again.text
        assert await _active_tool_ids(source.id) == source_tools | {first_default, second_default}
        assert await _tool_rows(source.id, [kept.id, narrowed_away.id, first_default, second_default]) == {
            **source_rows,
            first_default: ("system_default", None),
            second_default: ("system_default", None),
        }
        assert await _block_ids(source.id, user.user_id) == source_blocks
        assert (await AgentDefinitionStore(db).get_agent(source.id)).llm_config == restored.llm_config

        # An agent that follows the workspace default keeps following it when a prompt-only candidate is applied.
        inheriting = await AgentConfigurationService.create_agent(
            user_id=user.user_id,
            audit_principal=user,
            name="InheritsModel" + uuid4().hex,
            description="Runs on the workspace default model",
            parent_ids=[],
            tool_ids=[kept.id],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            llm_config={"reasoning": _LOW},
        )
        registered_agents[inheriting.id] = object()
        inherited_config = (await AgentDefinitionStore(db).get_agent(inheriting.id)).llm_config
        assert inherited_config.get("model") is None
        default_model = (await resolve_tenant_model(user.tenant_name, None, task="the test", principal=user)).model
        prompt_only = {
            "prompt_blocks": {
                "unsaved": [{"name": "inherit_" + uuid4().hex[:8], "body": "Answer briefly.", "message": "system"}]
            }
        }
        inheriting_run = await client.post(
            "/api/v1/evals/runs",
            json={
                **body,
                "agent_id": inheriting.id,
                "candidates": [
                    {"model_id": default_model, "reasoning": _LOW, "label": "Baseline"},
                    {"model_id": default_model, "reasoning": _LOW, "label": "Briefer", "overrides": prompt_only},
                ],
            },
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert inheriting_run.status_code == 202, inheriting_run.text
        inheriting_run_id = inheriting_run.json()["id"]
        run = await EvaluationRunService.get_run(run_id=inheriting_run_id)
        assert run is not None and run.active_job_id
        ownership = await mark_processing(run.active_job_id)
        assert ownership is not None
        await evals_endpoint.execute_evaluation_run(
            run_id=inheriting_run_id,
            current_user=user,
            pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
            ownership=ownership,
        )
        assert await mark_completed(ownership)
        inheriting_revision = (await AgentDefinitionStore(db).get_agent(inheriting.id)).revision
        applied_prompt = await client.post(
            f"/api/v1/evals/runs/{inheriting_run_id}/configurations/1/apply",
            json={"request_id": str(uuid4()), "expected_revision": inheriting_revision},
        )
        assert applied_prompt.status_code == 200, applied_prompt.text
        assert (await AgentDefinitionStore(db).get_agent(inheriting.id)).llm_config.get("model") is None
        prompt_receipt = applied_prompt.json()["source_change"]
        rolled_prompt = await client.post(
            f"/api/v1/agents/{inheriting.id}/lab-source-changes/{prompt_receipt['id']}/rollback",
            json={
                "request_id": str(uuid4()),
                "expected_revision": prompt_receipt["after_revision"],
            },
        )
        assert rolled_prompt.status_code == 200, rolled_prompt.text
        assert (await AgentDefinitionStore(db).get_agent(inheriting.id)).llm_config == inherited_config
