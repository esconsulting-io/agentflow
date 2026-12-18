"""Offline policy comparison: real ingestion/chat/tool execution, an explicitly scripted provider decision.

This measures grounded fixture completion and real search/model-call counts. It does not measure a live model's
probability of choosing a tool or general answer quality. The scripted provider is the declared ownership boundary;
all source selection, authorization, automatic recall, retrieval, persistence and prompt assembly are production.
"""

import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from app.api_errors import ApiError, api_error_handler
from app.endpoints import chat_preparation, execution, shared
from framework.agents.configuration_service import AgentConfigurationService
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import ConversationPart
from framework.llm.providers import litellm_transport
from framework.models.settings_patch import SettingsPatch
from framework.settings.settings_service import SettingsService
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.test_retrieval import (  # noqa: F401
    _U1,
    Seeded,
    _retrieval_provider_environment,
    budget_runtime,
    cleanup_created_knowledge_bases,
    retrieval_provider,
    retrieval_template,
    seeded,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_tool_policy_avoids_unrequested_search_and_can_ground_contextual_followups(
    seeded: Seeded,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    cases = [
        {"id": "greeting", "message": "Hello there!", "facts": [], "query": None, "history": []},
        {
            "id": "direct",
            "message": "How long is the widget warranty?",
            "facts": ["37-month limited warranty"],
            "query": "How long is the widget warranty?",
            "history": [],
        },
        {
            "id": "contextual_followup",
            "message": "How often is the second one updated?",
            "facts": ["Firmware updates ship quarterly"],
            "query": "firmware updates quarterly",
            "history": [
                ("user", "Compare warranty and firmware."),
                ("agent_text", "First is warranty; the second is firmware."),
            ],
        },
        {
            "id": "summary",
            "message": "Summarize that in one sentence.",
            "facts": ["37-month limited warranty"],
            "query": None,
            "history": [("user", "What is the warranty?"), ("agent_text", "It has a 37-month limited warranty.")],
        },
        {
            "id": "multiple_facts",
            "message": "What is the warranty and firmware update schedule?",
            "facts": ["37-month limited warranty", "Firmware updates ship quarterly"],
            "query": "warranty firmware",
            "history": [],
        },
    ]
    active = {}
    counts = {"automatic": 0, "provider": 0}
    wire_input_facts = []
    real_search = chat_preparation.search_knowledge_bases_best_effort

    async def measured_search(*args, **kwargs):
        counts["automatic"] += 1
        return await real_search(*args, **kwargs)

    async def deny_unmocked_network(*_args, **_kwargs):
        raise AssertionError("Offline evaluation attempted an unmocked network transport")

    async def scripted_provider(**kwargs):
        counts["provider"] += 1
        if counts["provider"] > 3:
            raise AssertionError("The offline policy failed to ground its answer after a retrieval result")
        supplied = json.dumps(kwargs["input"], default=str)
        facts = active["facts"]
        grounded = all(fact in supplied for fact in facts)
        wire_input_facts.append(grounded)
        can_retrieve = any(tool.get("name") == "retrieval" for tool in kwargs.get("tools", []))
        needs_tool = bool(facts and not grounded and can_retrieve)
        response_id = f"resp_{uuid4().hex}"

        async def stream():
            output = []
            if needs_tool:
                call_id = f"call_{uuid4().hex}"
                item_id = f"fc_{uuid4().hex}"
                args = json.dumps({"query": active["query"]})
                item = SimpleNamespace(
                    type="function_call",
                    id=item_id,
                    call_id=call_id,
                    name="retrieval",
                    arguments=args,
                    status="completed",
                )
                payload = {
                    "type": "function_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": "retrieval",
                    "arguments": args,
                    "status": "completed",
                }
                item.model_dump = lambda **_: payload
                added = SimpleNamespace(**{**payload, "arguments": "", "status": "in_progress"})
                added.model_dump = lambda **_: {**payload, "arguments": "", "status": "in_progress"}
                yield SimpleNamespace(type="response.output_item.added", output_index=0, item=added)
                yield SimpleNamespace(
                    type="response.function_call_arguments.delta", output_index=0, item_id=item_id, delta=args
                )
                yield SimpleNamespace(
                    type="response.function_call_arguments.done",
                    output_index=0,
                    item_id=item_id,
                    arguments=args,
                    name="retrieval",
                )
                yield SimpleNamespace(type="response.output_item.done", output_index=0, item=item)
                output = [item]
            else:
                answer = (
                    "Grounded: " + "; ".join(facts)
                    if facts and grounded
                    else "Source unavailable."
                    if facts
                    else "Acknowledged."
                )
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta=answer)
            response = SimpleNamespace(
                id=response_id,
                status="completed",
                output=output,
                usage=SimpleNamespace(input_tokens=20, output_tokens=5, total_tokens=25),
            )
            yield SimpleNamespace(type="response.completed", response=response)

        return stream()

    monkeypatch.setattr(chat_preparation, "search_knowledge_bases_best_effort", measured_search)
    monkeypatch.setattr(litellm_transport.litellm, "aresponses", scripted_provider)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny_unmocked_network)
    principal = authenticated_principal_fixture(user_id=_U1, tenant_name=seeded.tenant)
    application = FastAPI()
    application.add_exception_handler(ApiError, api_error_handler)
    application.include_router(execution.router, prefix="/api/v1")
    application.dependency_overrides[execution.get_current_principal] = lambda: principal
    try:
        previous = shared.get_agent_registry()
    except RuntimeError:
        previous = None
    shared.set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    report = {"provider": "scripted-source-sensitive-tool-policy", "live_model_accuracy_measured": False, "cases": []}
    try:
        async with tenant_context(seeded.tenant):
            set_full_context_fixture(None, seeded.tenant, _U1)
            await SettingsService().update_settings(
                _U1, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": False}})
            )
            agent = await AgentConfigurationService.create_agent(
                user_id=_U1,
                name=f"PolicyEval{uuid4().hex}",
                description="Answer from assigned knowledge when required.",
                parent_ids=[],
                tool_ids=[],
                kb_ids=[seeded.kb_a.id],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[],
                llm_config={"model": "openai/gpt-5.4"},
            )
            assert agent.retrieval_mode == "tool_calls"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://test"
            ) as client:
                for mode in ("tool_calls", "both", "automatic"):
                    for case in cases:
                        active = case
                        counts = {"automatic": 0, "provider": 0}
                        wire_input_facts = []
                        conversation = await ConversationService.create_conversation(
                            owner_user_id=_U1, agent_id=agent.id, title="Offline retrieval comparison"
                        )
                        db = await get_database()

                        # Owned historical fixture rows; this comparison exercises their real request hydration.
                        async with db.async_session_factory() as session, session.begin():
                            session.add_all(
                                [
                                    ConversationPart(
                                        id=f"history_{uuid4().hex}",
                                        conversation_id=conversation.id,
                                        part_type=kind,
                                        seq=seq,
                                        content=text,
                                        status="completed",
                                        started_at=utc_now_aware(),
                                    )
                                    for seq, (kind, text) in enumerate(case["history"], 1)
                                ]
                            )
                        message_id = f"up_{uuid4().hex}"
                        response = await client.post(
                            f"/api/v1/agents/{agent.id}/chat",
                            json={
                                "message": case["message"],
                                "message_id": message_id,
                                "conversation_id": conversation.id,
                                "stream": False,
                                **({} if mode == "tool_calls" else {"retrieval_mode": mode}),
                            },
                        )
                        assert response.status_code == 200, (mode, case["id"], response.text)
                        runs = await ConversationService.list_runs(conversation.id, message_id=message_id)
                        assert len(runs) == 1 and runs[0].status == "completed", (mode, case["id"], runs)
                        parts = await ConversationService.get_conversation_parts(conversation.id, limit=None)
                        [user_part] = [part for part in parts if part.id == message_id]
                        assert user_part.extra_metadata["retrieval_mode"] == mode
                        answers = [
                            part.content
                            for part in parts
                            if part.part_type == AGENT_TEXT_PART_TYPE and not part.id.startswith("history_")
                        ]
                        assert answers, (mode, case["id"], parts)
                        answer = "".join(answers)
                        tools = [
                            part
                            for part in parts
                            if part.part_type == "tool_response" and part.tool_name == "retrieval"
                        ]
                        assert all(part.status == "completed" for part in tools)
                        coverage = (
                            sum(fact in answer for fact in case["facts"]) / len(case["facts"])
                            if case["facts"]
                            else None
                        )
                        row = {
                            "mode": mode,
                            "case": case["id"],
                            "automatic_searches": counts["automatic"],
                            "provider_calls": counts["provider"],
                            "tool_calls": len(tools),
                            "fact_coverage": coverage,
                            "requires_lookup": case["query"] is not None,
                            "first_request_grounded": wire_input_facts[0],
                        }
                        report["cases"].append(row)
                        assert counts["automatic"] == (0 if mode == "tool_calls" else 1), row
                        if case["facts"] and (mode != "automatic" or case["id"] != "contextual_followup"):
                            assert coverage == 1.0, row
                        if case["query"] is None:
                            assert tools == [], row
                (tmp_path / "retrieval_policy_report.json").write_text(json.dumps(report, indent=2))
                print("[retrieval_policy_eval]", json.dumps(report, sort_keys=True))
    finally:
        shared.set_agent_registry(previous)
        clear_context()
