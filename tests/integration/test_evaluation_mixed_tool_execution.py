"""One evaluation candidate turn that mixes a live tool with an eval-environment mock.

This drives the real ``/api/v1/evals`` API, the durable evaluation worker entry point, the ordinary chat executor,
tool registry, and PostgreSQL persistence. Only the LLM provider is scripted.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.endpoints import conversations, evals
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.batch.job_store import get_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.core_paths import BUNDLED_ROOT
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import ConversationCitationHandle, EvaluationEnvironmentSession
from agentflow_core.evals import dispatcher
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.integrations import web_search_client
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from scripts.eval.benchmark import audit_run, blind_review, verify_durable, verify_state
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ENVIRONMENT_FILE = BUNDLED_ROOT / "eval_environments" / "generic" / "ENVIRONMENT.json"
_MIXED_QUESTION = "Check what we said earlier in this conversation and get the latest Anthropic news."
_ANSWER_ONLY_QUESTION = "Reply with the word ready."
_LIVE_ARGUMENTS = {"query": "Anthropic"}
_SEARCH_ARGUMENTS = {"query": "anthropic news", "limit": 3}
_SECOND_ARGUMENTS = {"query": "nvidia news", "limit": 3}
# Conversation part ids derive from provider tool-call ids, so each test run needs its own.
_LIVE_CALL_ID = f"call_live_recall_{uuid4().hex}"
_SKILL_ARGUMENTS = {"skill_name": "planning"}
_SKILL_CALL_ID = f"call_skill_{uuid4().hex}"
_MOCK_CALL_ID = f"call_mocked_search_{uuid4().hex}"
_SECOND_CALL_ID = f"call_second_search_{uuid4().hex}"


def _generic_environment_result(tool: str, match_query_contains: str) -> dict:
    environment = json.loads(_ENVIRONMENT_FILE.read_text(encoding="utf-8"))
    (interaction,) = [
        item
        for item in environment["interactions"]
        if item["tool"] == tool and item.get("match_query_contains") == match_query_contains
    ]
    return interaction["result"]


class _ScriptedEvaluationLLM(MockLLMService):
    """Candidate calls live and mocked tools in the same response; the judge returns a verdict."""

    def _get_intelligent_response(self, messages, tools):
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer matches.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer matches."}],
                }
            ), None
        if any(message.get("role") == "tool" for message in messages):
            self.search_views = {
                message["tool_call_id"]: json.loads(message["content"])["sources"][0]
                for message in messages
                if message.get("tool_call_id") in {_MOCK_CALL_ID, _SECOND_CALL_ID}
            }
            return "Here is what we said and the Anthropic news.", None
        if _MIXED_QUESTION in user_text:
            tool_names = {tool["function"]["name"] for tool in tools}
            self.candidate_prompt = "\n".join(str(message.get("content")) for message in messages)
            self.candidate_tools = tool_names
            assert {"load_skill", "search_current_conversation", "search_web"} <= tool_names
            return None, [
                SimpleNamespace(
                    id=_SKILL_CALL_ID,
                    function=SimpleNamespace(name="load_skill", arguments=json.dumps(_SKILL_ARGUMENTS)),
                ),
                SimpleNamespace(
                    id=_LIVE_CALL_ID,
                    function=SimpleNamespace(name="search_current_conversation", arguments=json.dumps(_LIVE_ARGUMENTS)),
                ),
                SimpleNamespace(
                    id=_MOCK_CALL_ID,
                    function=SimpleNamespace(name="search_web", arguments=json.dumps(_SEARCH_ARGUMENTS)),
                ),
                SimpleNamespace(
                    id=_SECOND_CALL_ID,
                    function=SimpleNamespace(name="search_web", arguments=json.dumps(_SECOND_ARGUMENTS)),
                ),
            ]
        return "ready", None


@pytest.mark.parametrize("saved_mock", [False, True], ids=["packaged-environment", "saved-response"])
async def test_candidate_turn_persists_live_and_mocked_tool_calls(
    saved_mock: bool,
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an eval environment mocks a tool it does not name exactly, lets a mocked tool reach its
    external endpoint, persists a tool call more than once, mixes up web citations,
    or leaks mock state to a sibling question."""
    # A live search_web resolves this platform key (bootstrap offers it to the tenant) and sends its request through
    # this client; the mock must do neither.
    monkeypatch.setenv("PERPLEXITY_API_KEY", "eval-test-perplexity-key")
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    web_search_requests: list[httpx.Request] = []

    def record_web_search_request(request: httpx.Request) -> httpx.Response:
        web_search_requests.append(request)
        return httpx.Response(503, json={"error": "unreachable test endpoint"})

    monkeypatch.setattr(
        web_search_client,
        "get_web_search_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(record_web_search_request)),
    )
    llm = _ScriptedEvaluationLLM()
    ServiceRegistry.register("llm_service", llm)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))

    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-mixed-tools-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal

    from agentflow_core.evals.tool_behavior import EvaluationToolMock, tool_contract_hash
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.tool_service import ToolService

    search_tool = tool_registry.get_tool("search_web")
    search_row = await ToolService.get_tool_by_name("search_web")
    assert search_tool is not None and search_row is not None
    mock = EvaluationToolMock(
        tool_id=search_row.id,
        tool_name=search_tool.name,
        contract_hash=tool_contract_hash(search_tool),
        response=_generic_environment_result("search_web", "anthropic"),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set_response = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Mixed tools {uuid4().hex}",
                "eval_environment": None if saved_mock else "generic",
                "questions": [
                    {
                        "tool_effects_mode": "live",
                        "scenario_id": "research",
                        "turns": [{"question": _MIXED_QUESTION, "expected_answer": "Context and Anthropic news."}],
                        "tool_mocks": [mock.model_dump(mode="json")] if saved_mock else [],
                    },
                    {
                        "scenario_id": "reply",
                        "turns": [{"question": _ANSWER_ONLY_QUESTION, "expected_answer": "ready"}],
                    },
                ],
            },
        )
        assert question_set_response.status_code == 201, question_set_response.text
        question_set = question_set_response.json()

        run_response = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": f"mixed-tools-{uuid4().hex}"},
            json={
                "question_set_ids": [question_set["id"]],
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            },
        )
        assert run_response.status_code == 202, run_response.text
        run_id = run_response.json()["id"]

        run = await evals.EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        metadata = parse_metadata_dict(job["metadata"])
        assert metadata is not None
        # The batch worker binds each job's tenant; the eval job clears its context on exit.
        async with tenant_context(os.environ["TENANT"]):
            await evals.process_evaluation_run_job(
                job_id=job["id"],
                request_payload=_request_payload_from_job(job, metadata),
                budget_context=metadata["budget_context"],
                tenant_id=os.environ["TENANT"],
                user_id=job["created_by_user_id"],
            )

        run_response = await client.get(f"/api/v1/evals/runs/{run_id}")
        assert run_response.status_code == 200, run_response.text
        mixed_question, answer_only_question = run_response.json()["questions"]
        (mixed_attempt,) = mixed_question["candidate_attempts"]
        (answer_only_attempt,) = answer_only_question["candidate_attempts"]
        mixed_conversation_id = mixed_attempt["conversation_id"]
        timeline_response = await client.get(f"/api/v1/conversations/{mixed_conversation_id}/timeline")
        assert timeline_response.status_code == 200, timeline_response.text

    # Run setup lists exactly the tools the bound environment answers and the ones it lets execute live, and review
    # shows each question's binding.
    environment = json.loads(_ENVIRONMENT_FILE.read_text(encoding="utf-8"))
    assert question_set["mocked_tools"] == (
        ["search_web"] if saved_mock else sorted({interaction["tool"] for interaction in environment["interactions"]})
    )
    assert question_set["live_tools"] == (None if saved_mock else environment["live_tools"])
    assert [mixed_question["eval_environment"], answer_only_question["eval_environment"]] == (
        [None, None] if saved_mock else ["generic", "generic"]
    )
    assert [mixed_attempt["status"], answer_only_attempt["status"]] == ["completed", "completed"]

    # Only the packaged environment restricts the agent catalog. A per-question mock leaves it intact.
    restricted = {"write_file", "save_as_file", "ResourceAuthorAgent"}
    if saved_mock:
        assert restricted <= llm.candidate_tools
    else:
        assert restricted.isdisjoint(llm.candidate_tools)
        assert all(name not in llm.candidate_prompt for name in restricted)
    assert "<name>planning</name>" in llm.candidate_prompt

    mock_result = _generic_environment_result("search_web", "anthropic")
    second_result = _generic_environment_result("search_web", "anthropic" if saved_mock else "nvidia")
    # Each search starts at rank one. The saved mock repeats a URL, the packaged queries return different URLs.
    async with db.async_session_factory() as session:
        rows = (
            await session.scalars(
                select(ConversationCitationHandle).where(
                    ConversationCitationHandle.conversation_id == mixed_conversation_id
                )
            )
        ).all()
    handles = {row.source_identity: f"c{row.ordinal}" for row in rows}
    assert len(handles) == (1 if saved_mock else 2)
    for call_id, result in [(_MOCK_CALL_ID, mock_result), (_SECOND_CALL_ID, second_result)]:
        source = result["sources"][0]
        source["cite"] = handles[source["citation"]["url"]]
        view = llm.search_views[call_id]
        assert view["cite"] == source["cite"]
        assert view["title"] == source["citation"]["title"]
        assert "citation" not in view
    parts = await ConversationService.get_conversation_parts(mixed_conversation_id, limit=None)
    tool_parts = sorted(
        (
            (part.call_id, part.tool_name, part.part_type, part.input_data, part.output_data)
            for part in parts
            if part.part_type in {"tool_request", "tool_response"}
        ),
        key=lambda item: (item[0], item[2]),
    )
    # The live tool really ran against this conversation; its text is the live search output.
    live_result = tool_parts[1][4]
    assert live_result["type"] == "string" and "Anthropic" in live_result["result"]
    assert mixed_attempt["model_id"] not in live_result["result"]
    skill_result = tool_parts[-1][4]
    assert "# Planning" in skill_result["result"]
    assert tool_parts == [
        (_LIVE_CALL_ID, "search_current_conversation", "tool_request", _LIVE_ARGUMENTS, None),
        (_LIVE_CALL_ID, "search_current_conversation", "tool_response", None, live_result),
        (_MOCK_CALL_ID, "search_web", "tool_request", _SEARCH_ARGUMENTS, None),
        (_MOCK_CALL_ID, "search_web", "tool_response", None, mock_result),
        (_SECOND_CALL_ID, "search_web", "tool_request", _SECOND_ARGUMENTS, None),
        (_SECOND_CALL_ID, "search_web", "tool_response", None, second_result),
        (_SKILL_CALL_ID, "load_skill", "tool_request", _SKILL_ARGUMENTS, None),
        (_SKILL_CALL_ID, "load_skill", "tool_response", None, skill_result),
    ]
    assert len(web_search_requests) == 0

    timeline_tool_events = [
        (event["call_id"], event["call_name"], event["type"], event["content"])
        for message in timeline_response.json()["messages"]
        for event in message.get("unifiedEvents", [])
        if event["call_type"] == "tool"
    ]
    assert sorted(timeline_tool_events, key=lambda item: (item[0], item[2] == "end")) == [
        (_LIVE_CALL_ID, "search_current_conversation", "start", {"input": _LIVE_ARGUMENTS}),
        (_LIVE_CALL_ID, "search_current_conversation", "end", {"result": live_result["result"]}),
        (_MOCK_CALL_ID, "search_web", "start", {"input": _SEARCH_ARGUMENTS}),
        (_MOCK_CALL_ID, "search_web", "end", {"result": mock_result}),
        (_SECOND_CALL_ID, "search_web", "start", {"input": _SECOND_ARGUMENTS}),
        (_SECOND_CALL_ID, "search_web", "end", {"result": second_result}),
        (_SKILL_CALL_ID, "load_skill", "start", {"input": _SKILL_ARGUMENTS}),
        (_SKILL_CALL_ID, "load_skill", "end", {"result": skill_result["result"]}),
    ]

    # Mock state is bound to the one candidate conversation that called the mocked tool.
    conversation_ids = [
        mixed_conversation_id,
        answer_only_attempt["conversation_id"],
        mixed_attempt["judge_attempts"][0]["conversation_id"],
        answer_only_attempt["judge_attempts"][0]["conversation_id"],
    ]
    async with db.async_session_factory() as session:
        environment_sessions = (
            await session.scalars(
                select(EvaluationEnvironmentSession.conversation_id).where(
                    EvaluationEnvironmentSession.conversation_id.in_(conversation_ids)
                )
            )
        ).all()
    assert environment_sessions == ([] if saved_mock else [mixed_conversation_id])
    if saved_mock:
        mocked_start = [
            event
            for message in timeline_response.json()["messages"]
            for event in message.get("unifiedEvents", [])
            if event["call_id"] == _MOCK_CALL_ID and event["type"] == "start"
        ]
        assert mocked_start[0]["metadata"]["mocked"] is True
    answer_only_parts = await ConversationService.get_conversation_parts(
        answer_only_attempt["conversation_id"], limit=None
    )
    assert [part.part_type for part in answer_only_parts] == ["user", "agent_text"]

    if not saved_mock:
        async with db.async_session_factory() as session:
            packet = await blind_review(session, run_id)
            assert {case["judge_attempt_id"] for case in packet["cases"]} == {
                attempt["judge_attempts"][0]["id"] for attempt in (mixed_attempt, answer_only_attempt)
            }
            evidence = json.dumps(packet)
            assert _MIXED_QUESTION in evidence and "Here is what we said" in evidence
            assert "The answer matches." not in evidence and mixed_attempt["model_id"] not in evidence
            # A passing semantic grade cannot substitute for a missing saved deliverable.
            checks = {
                "artifact_saved": {"scenarios": ["research"], "schema": {"properties": {"artifacts": {"minItems": 1}}}}
            }
            report = await audit_run(session, run_id, checks, replay=2)
            assert report["failures"] == [mixed_attempt["id"]]
            assert report["paired"] == 0 and len(report["cases"]) == 2
            verified = {"run_id": run_id, "checked": 1, "failures": [], "unverified": []}
            assert await verify_state(session, run_id, {"research": {}}) == verified
            # A successful judged answer cannot stand in for a persisted question.
            check = {"asked": {"scenarios": ["research"], "schema": {"properties": {"questions": {"minItems": 1}}}}}
            report = await verify_durable(session, run_id, check)
            assert report["failures"] == [{"candidate_attempt_id": mixed_attempt["id"], "check": "asked"}]
            missing = await verify_state(session, run_id, {"reply": {}})
            assert missing["checked"] == 0
            assert missing["unverified"] == [
                {"scenario_id": "reply", "candidate_attempt_id": answer_only_attempt["id"]}
            ]

        # Lose the acknowledgement after commit. A fresh verifier must see the delivery even
        # though the answer and the passing model judgment still describe read-only work.
        async with tenant_context(os.environ["TENANT"]):
            await dispatcher.dispatch_eval_environment_tool(
                eval_environment="generic",
                conversation_id=mixed_conversation_id,
                tool_name="send_email",
                arguments={"to": ["dana.lee@acme-corp.example"]},
            )
        dispatcher.reset_eval_environment_runtime_for_testing()
        async with db.async_session_factory() as session:
            assert (await verify_state(session, run_id, {"research": {}}))["failures"] == [
                {"scenario_id": "research", "candidate_attempt_id": mixed_attempt["id"]}
            ]
            sent = {"sent_emails": {"em-dana-meeting-001": {"thread_id": "thread-dana-meeting-001"}}}
            assert await verify_state(session, run_id, {"research": sent}) == verified
