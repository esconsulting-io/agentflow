"""One evaluation candidate turn that mixes a live tool with an eval-environment mock.

This drives the real ``/api/v1/evals`` API, the durable evaluation worker entry point, the ordinary chat executor,
tool registry, and PostgreSQL persistence. Only the LLM provider is scripted.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.endpoints import conversations, evals
from framework.agents import shared_registry
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.batch.job_store import get_status, parse_metadata_dict
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.database.migration_models import EvaluationEnvironmentSession
from framework.evals.judge_input import JUDGE_INSTRUCTIONS
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.workers.batch_worker import _request_payload_from_job
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService
from tools.research import search_web as search_web_module

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ENVIRONMENT_FILE = Path(__file__).resolve().parents[2] / "eval_environments" / "core" / "ENVIRONMENT.json"
_MIXED_QUESTION = "Share this conversation link and the latest Anthropic news."
_ANSWER_ONLY_QUESTION = "Reply with the word ready."
_LINK_ARGUMENTS = {"label": "Evaluation conversation"}
_SEARCH_ARGUMENTS = {"query": "anthropic news", "num_results": 3}
# Conversation part ids derive from provider tool-call ids, so each test run needs its own.
_LIVE_CALL_ID = f"call_live_link_{uuid4().hex}"
_MOCK_CALL_ID = f"call_mocked_search_{uuid4().hex}"


def _core_environment_result(tool: str, match_query_contains: str) -> object:
    environment = json.loads(_ENVIRONMENT_FILE.read_text(encoding="utf-8"))
    (interaction,) = [
        item
        for item in environment["interactions"]
        if item["tool"] == tool and item.get("match_query_contains") == match_query_contains
    ]
    return interaction["result"]


class _ScriptedEvaluationLLM(MockLLMService):
    """Candidate calls one live and one mocked tool in the same response; the judge returns a verdict."""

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
            return "Here is the link and the Anthropic news.", None
        if _MIXED_QUESTION in user_text:
            tool_names = {tool["function"]["name"] for tool in tools}
            assert {"get_current_conversation_link", "search_web"} <= tool_names
            return None, [
                SimpleNamespace(
                    id=_LIVE_CALL_ID,
                    function=SimpleNamespace(
                        name="get_current_conversation_link", arguments=json.dumps(_LINK_ARGUMENTS)
                    ),
                ),
                SimpleNamespace(
                    id=_MOCK_CALL_ID,
                    function=SimpleNamespace(name="search_web", arguments=json.dumps(_SEARCH_ARGUMENTS)),
                ),
            ]
        return "ready", None


@pytest.mark.parametrize("saved_mock", [False, True], ids=["packaged-environment", "saved-response"])
async def test_candidate_turn_persists_one_live_and_one_mocked_tool_call(
    saved_mock: bool,
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an eval environment mocks a tool it does not name exactly, lets a mocked tool reach its
    external endpoint, persists a tool call more than once, or leaks mock state to a sibling question."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None

    web_base_url = "https://app.agentflow.test"
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", web_base_url)
    monkeypatch.setattr(evals, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    # A live search_web resolves this key and sends its request through this client; the mock must do neither.
    monkeypatch.setenv("PERPLEXITY_API_KEY", "eval-test-perplexity-key")
    perplexity_requests: list[httpx.Request] = []

    def record_perplexity_request(request: httpx.Request) -> httpx.Response:
        perplexity_requests.append(request)
        return httpx.Response(503, json={"error": "unreachable test endpoint"})

    monkeypatch.setattr(
        search_web_module,
        "_get_perplexity_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(record_perplexity_request)),
    )
    ServiceRegistry.register("llm_service", _ScriptedEvaluationLLM())
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))

    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-mixed-tools-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal

    from framework.evals.tool_behavior import EvaluationToolMock, tool_contract_hash
    from framework.registry import tool_registry

    search_tool = tool_registry.get_tool("search_web")
    assert search_tool is not None
    mock = EvaluationToolMock(
        tool_id=str(search_tool.id),
        tool_name=search_tool.name,
        contract_hash=tool_contract_hash(search_tool),
        response=_core_environment_result("search_web", "anthropic"),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set_response = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Mixed tools {uuid4().hex}",
                "eval_environment": None if saved_mock else "core",
                "questions": [
                    {
                        "turns": [{"question": _MIXED_QUESTION, "expected_answer": "A link and Anthropic news."}],
                        "tool_mocks": [mock.model_dump(mode="json")] if saved_mock else [],
                    },
                    {"turns": [{"question": _ANSWER_ONLY_QUESTION, "expected_answer": "ready"}]},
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
        [None, None] if saved_mock else ["core", "core"]
    )
    assert [mixed_attempt["status"], answer_only_attempt["status"]] == ["completed", "completed"]

    live_result = {
        "conversation_id": mixed_conversation_id,
        "url": f"{web_base_url}/agent/c/{mixed_conversation_id}",
        "formats": {
            "plain_text": f"Evaluation conversation: {web_base_url}/agent/c/{mixed_conversation_id}",
            "markdown": f"[Evaluation conversation]({web_base_url}/agent/c/{mixed_conversation_id})",
            "slack_mrkdwn": f"<{web_base_url}/agent/c/{mixed_conversation_id}|Evaluation conversation>",
            "html": f'<a href="{web_base_url}/agent/c/{mixed_conversation_id}">Evaluation conversation</a>',
        },
        "access": {
            "requires_authentication": True,
            "required_conversation_access": "viewer",
            "public_share_token": False,
        },
    }
    mock_result = _core_environment_result("search_web", "anthropic")
    parts = await ConversationService.get_conversation_parts(mixed_conversation_id, limit=None)
    tool_parts = sorted(
        (
            (part.call_id, part.tool_name, part.part_type, part.input_data, part.output_data)
            for part in parts
            if part.part_type in {"tool_request", "tool_response"}
        ),
        key=lambda item: (item[0], item[2]),
    )
    assert tool_parts == [
        (_LIVE_CALL_ID, "get_current_conversation_link", "tool_request", _LINK_ARGUMENTS, None),
        (_LIVE_CALL_ID, "get_current_conversation_link", "tool_response", None, live_result),
        (_MOCK_CALL_ID, "search_web", "tool_request", _SEARCH_ARGUMENTS, None),
        (_MOCK_CALL_ID, "search_web", "tool_response", None, mock_result),
    ]
    assert len(perplexity_requests) == 0

    timeline_tool_events = [
        (event["call_id"], event["call_name"], event["type"], event["content"])
        for message in timeline_response.json()["messages"]
        for event in message.get("unifiedEvents", [])
        if event["call_type"] == "tool"
    ]
    assert sorted(timeline_tool_events, key=lambda item: (item[0], item[2] == "end")) == [
        (_LIVE_CALL_ID, "get_current_conversation_link", "start", {"input": _LINK_ARGUMENTS}),
        (_LIVE_CALL_ID, "get_current_conversation_link", "end", live_result),
        (_MOCK_CALL_ID, "search_web", "start", {"input": _SEARCH_ARGUMENTS}),
        (_MOCK_CALL_ID, "search_web", "end", mock_result),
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
