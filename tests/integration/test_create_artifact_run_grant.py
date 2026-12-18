"""Artifact creation runs through chat XML, including review waits that need a saved ID."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from agents.evaluation_judge_agent import EVALUATION_JUDGE_AGENT_NAME
from framework.agents.goal_follow_up_context import load_goal_follow_up_context
from framework.agents.root_agent_follow_up_service import trigger_agent_follow_up
from framework.artifacts.artifact_service import ArtifactService
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog_authoring.agent_catalog_store import attach_agent_resource_with_required_tools
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_database, set_current_tenant
from framework.goal_runs.goal_service import GoalService
from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from framework.goals.models import GoalCreate
from framework.model_requests.response_formats import strict_json_schema
from framework.plugins.budget_context import BudgetContext, BudgetSubject
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.guardrail_chat import ChatHarness, GuardrailModel, bootstrapped_agents, root_answers
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.test_agent_definition_history import history_api  # noqa: F401
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_QUESTION = "Summarize my renewals."
_FORMAT = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})


@pytest.fixture
async def artifact_grant_tenant(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with disposable_guardrail_tenant("create-artifact-grant") as (name, _db):
        monkeypatch.setenv("TENANT", name)
        yield name


class _ScriptedLLM(MockLLMService):
    """Records the tool names of every agent request and plays one step per request."""

    def __init__(self, *steps: Any) -> None:
        super().__init__()
        self.steps = list(steps)
        self.last_messages: list[dict[str, Any]] = []
        self.tool_names: list[set[str]] = []

    def _get_intelligent_response(self, messages, tools):
        if not any(_QUESTION in str(message.get("content")) for message in messages):
            return "Renewals", None
        self.last_messages = messages
        self.tool_names.append({tool["function"]["name"] for tool in tools})
        return self.steps.pop(0)


@pytest.mark.parametrize("name", ["MainAgent", "ResearchAgent", "DefaultSubAgent", "FreshAssistant"])
async def test_first_turn_discloses_and_saves_default_visuals(history_api, monkeypatch, name):  # noqa: F811
    """Catch missing seed grants, prompt snapshots and tool assignments at the first model request."""
    client, owner, _ = history_api
    if name == "FreshAssistant":
        created = await client.post("/api/v1/agents", json={"name": name, "description": "General assistant"})
        assert created.status_code == 201, created.text
        agent_id = created.json()["id"]
    else:
        agent = await AgentDefinitionStore(await get_database()).get_agent_by_name(name)
        assert agent is not None
        agent_id = agent.id
    xml = (
        '<chart>{"kind":"bar","rows":[{"month":"Jan","n":3}],"label_key":"month",'
        '"series":[{"key":"n","label":"Renewals"}]}</chart>\n'
        '<table>{"rows":[{"id":"Jan","n":3}],"columns":[{"key":"n","label":"Renewals"}]}</table>'
    )
    llm = _ScriptedLLM((xml, None))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())
    harness.principal = owner
    cid = await harness.chat(agent_id, _QUESTION)
    tools = llm.tool_names[0]
    assert {"load_artifact_spec", "read_artifact", "update_artifact"} <= tools
    prompt = str(llm.last_messages[0]["content"])
    assert "<ui_core>" in prompt and "<artifact_reuse>" in prompt
    catalog = prompt.rpartition("<available_artifacts>")[2].partition("</available_artifacts>")[0]
    assert "load_artifact_spec" in catalog
    for kind in ("chart", "table"):
        assert f"<name>{kind}</name>" in catalog, f"{name} is missing {kind} from the model catalog"
    assert len(llm.tool_names) == 1, "Default chart and table XML should require no repair turn"
    if name in {"MainAgent", "FreshAssistant"}:
        assert all(f"<name>{kind}</name>" in catalog for kind in ("report", "spreadsheet"))
        assert "<name>rich-ui</name>" in prompt
        assert "save_as_file" in tools
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    assert sorted(a.artifact_type for a in saved) == ["chart", "table"]
    [answer] = await root_answers(cid)
    assert all(a.id in answer[0] for a in saved)


async def test_plain_chat_saves_once_without_a_tool_and_structured_output_stays_json(
    artifact_grant_tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, _ = await bootstrapped_agents()
    xml = "<report><title>Renewals</title><content>Three accounts renew this quarter.</content></report>"
    llm = _ScriptedLLM((xml, None), ('{"answer":"ok"}', None))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())
    plain = await harness.chat(main.id, _QUESTION)
    structured = await harness.chat(main.id, _QUESTION, response_format=_FORMAT)
    assert len(llm.tool_names) == 2
    assert all("create_artifact" not in names for names in llm.tool_names)
    (saved,) = await ArtifactService.get_artifacts_by_conversation(plain)
    assert saved.content["title"] == "Renewals"
    assert [content for content, _ in await root_answers(structured)] == ['{"answer":"ok"}']


async def test_structured_output_without_an_authoring_catalog_or_with_an_explicit_selection_adds_no_tool(
    artifact_grant_tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a response_format run gains create_artifact without any authorable artifact type (the tool-free
    evaluation judge), or when a run whose explicit selected_tools exclude it fails or receives it."""
    _main, research = await bootstrapped_agents()
    db = await get_database()
    judge = await AgentDefinitionStore(db).get_agent_by_name(EVALUATION_JUDGE_AGENT_NAME)
    assert judge is not None
    answer = ('{"answer":"ok"}', None)
    llm = _ScriptedLLM(answer, answer, answer)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())

    async def structured_turn(agent_id: str, **request: Any) -> str:
        conversation_id = (
            await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=agent_id)
        ).id
        await harness.respond(agent_id, _QUESTION, conversation_id=conversation_id, response_format=_FORMAT, **request)
        return conversation_id

    judged = await structured_turn(judge.id)
    unassigned = await structured_turn(research.id, artifacts=[])
    async with db.async_session_factory() as session:
        report_id = await session.scalar(text("SELECT id::text FROM artifacts WHERE name = 'report'"))
    await attach_agent_resource_with_required_tools(db, research.id, resource_type="artifact", resource_id=report_id)
    selected = await structured_turn(research.id, selected_tools=["load_artifact_spec"])

    judge_tools, unassigned_tools, selected_tools = llm.tool_names
    assert "create_artifact" not in judge_tools
    assert "create_artifact" not in unassigned_tools
    assert selected_tools == {"load_artifact_spec"}
    for conversation_id in (judged, unassigned, selected):
        assert [content for content, _metadata in await root_answers(conversation_id)] == ['{"answer":"ok"}']


@pytest.mark.parametrize(
    ("artifact_type", "draft"),
    [
        ("draft_email", {"to": "dana@example.com", "subject": "Renewal", "body": "Can we meet Thursday?"}),
        ("report", {"title": "Renewal", "content": "Dana's renewal is due Thursday."}),
    ],
)
async def test_an_unattended_goal_turn_waits_only_on_a_draft_that_requires_review(
    artifact_grant_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
    artifact_type: str,
    draft: dict[str, str],
) -> None:
    """Fails when a goal wake-up, which runs as the goal owner with the hidden seed as its message, cannot create a
    draft through XML and arm wait_for_artifact_response on a review type, or when it can park the goal
    waiting on a type that has no review and so never resolves."""
    main, _research = await bootstrapped_agents()
    wait_results: list[str] = []

    def wait_on_draft(_messages: Any) -> tuple[None, list[SimpleNamespace]]:
        body = "".join(f"<{key}>{value}</{key}>" for key, value in draft.items())
        xml = f"<{artifact_type}>{body}</{artifact_type}>"
        call = SimpleNamespace(
            id=f"call_{uuid4().hex}",
            function=SimpleNamespace(
                name="wait_for_artifact_response",
                arguments=json.dumps({"content": xml, "summary": "Review and send the renewal email."}),
            ),
        )
        return None, [call]

    class _StepLLM(_ScriptedLLM):
        def _get_intelligent_response(self, messages, tools):
            if not any(_QUESTION in str(message.get("content")) for message in messages):
                return "Renewals", None
            self.tool_names.append({tool["function"]["name"] for tool in tools})
            step = self.steps.pop(0)
            return step(messages) if callable(step) else step

    def finish(messages: Any) -> tuple[str, None]:
        wait_results.append(str(next(m for m in reversed(messages) if m.get("role") == "tool")["content"]))
        return "Drafted it.", None

    llm = _StepLLM(wait_on_draft, finish)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())
    conversation_id = (
        await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=main.id)
    ).id
    snapshot = await GoalService.create_goal(
        GoalCreate(
            conversation_id=conversation_id,
            objective="Book the renewal call with Dana",
            created_by_user_id=harness.user_id,
            actor_type="user",
            actor_id=harness.user_id,
            metadata={
                GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(
                    BudgetContext(
                        provider="default",
                        funder_subject=BudgetSubject(
                            provider="default", subject_type="tenant", subject_id=artifact_grant_tenant
                        ),
                    )
                )
            },
        )
    )
    goal_context = await load_goal_follow_up_context(conversation_id=conversation_id, goal_id=snapshot.goal.id)
    assert goal_context is not None and goal_context.request_context.goal_mode_active
    clear_context()
    set_full_context_fixture(None, artifact_grant_tenant, harness.user_id)
    # clear_context() unbinds the routing tenant too; the batch worker running a goal wake keeps it bound.
    set_current_tenant(artifact_grant_tenant)

    result = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt=_QUESTION,
        seed_part_id=f"seed_{uuid4().hex}",
        trigger_type="goal_started",
        trigger_display="Goal started",
        call_id_prefix="goal_wake",
        run_kwargs={"request_context": goal_context.request_context},
        run_user_id=snapshot.goal.created_by_user_id,
    )
    await drain_background_tasks()

    assert not result.failed, result.error
    assert all("create_artifact" not in names and "wait_for_artifact_response" in names for names in llm.tool_names)
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    goal = await GoalService.get_active_goal(conversation_id)
    assert goal is not None
    if artifact_type == "draft_email":
        (saved,) = artifacts
        assert saved.id in wait_results[0]
        assert goal.goal.status == "waiting"
        assert goal.goal.extra_metadata["waiting_on_artifact"]["artifact_id"] == saved.id
    else:
        assert not artifacts
        assert goal.goal.status != "waiting"
        assert "waiting_on_artifact" not in goal.goal.extra_metadata
        assert "Artifact type 'report' has no user review" in wait_results[0]


async def test_unavailable_chart_withdraws_the_promise_and_publishes_only_the_replacement(
    artifact_grant_tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, research = await bootstrapped_agents()
    rejected = (
        'Here are your charts:\n<chart>{"kind":"line","rows":[{"week":"W1","users":1200}],'
        '"label_key":"week","series":[{"key":"users","label":"Users"}]}</chart>'
    )
    replacement = "Charts are unavailable here. The example has 1,200 users in week one."
    llm = _ScriptedLLM((rejected, None), (replacement, None))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())
    conversation_id = (
        await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=research.id)
    ).id
    received = await harness.stream(research.id, _QUESTION, conversation_id=conversation_id, artifacts=[])
    assert "repairing_generated_content" in received
    assert "was left out" not in received
    assert [content for content, _ in await root_answers(conversation_id)] == [replacement]
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []


async def test_saved_xml_report_flows_into_docx_without_duplicate_creation(
    artifact_grant_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO

    from docx import Document

    main, _ = await bootstrapped_agents()
    exports = []

    async def capture(**kwargs):
        data = kwargs["content_bytes"]
        assert kwargs["tenant"] == artifact_grant_tenant
        exports.append([p.text for p in Document(BytesIO(data)).paragraphs])
        return {
            "file_id": "file_renewals",
            "name": kwargs["filename"],
            "size": len(data),
            "content_type": kwargs["content_type"],
        }

    monkeypatch.setattr("framework.attachments.artifact_export.ingest_bytes", capture)

    xml = "<report><title>Renewals</title><content>Three accounts renew.</content></report>"
    call = SimpleNamespace(
        id=f"call_{uuid4().hex}",
        function=SimpleNamespace(name="save_as_file", arguments=json.dumps({"content": xml, "format": "docx"})),
    )

    class DownloadLLM(_ScriptedLLM):
        def _get_intelligent_response(self, messages, tools):
            text, calls = super()._get_intelligent_response(messages, tools)
            if text == "use_display":
                result = next(json.loads(m["content"]) for m in messages if m.get("tool_call_id") == call.id)
                return result["display"], None
            return text, calls

    broken = "Done — download it here: [Renewals.docx](sandbox:/mnt/data/file_renewals)"
    llm = DownloadLLM((None, [call]), (broken, None), ("use_display", None), ("Done.", None))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())
    conversation = (await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=main.id)).id
    stream = await harness.stream(main.id, _QUESTION, conversation_id=conversation)
    assert "repairing_artifact_contract" in stream
    assert len(exports) == 1 and "Three accounts renew." in exports[0]
    saved = await ArtifactService.get_artifacts_by_conversation(conversation)
    assert sorted(a.artifact_type for a in saved) == ["report", "saved_file"]
    [answer] = [text for text, _ in await root_answers(conversation)]
    download = next(a for a in saved if a.artifact_type == "saved_file")
    assert download.id in answer and "sandbox:" not in answer
    await harness.chat(main.id, "Thanks.", conversation_id=conversation)
    [result] = [json.loads(m["content"]) for m in llm.last_messages if m.get("tool_call_id") == call.id]
    ids = {a.artifact_type: a.id for a in saved}
    assert result["artifact_ids"] == [ids["saved_file"]]
    assert result["display"] == f'<artifact ref="{ids["saved_file"]}" />'
    assert result["source_artifact_id"] == ids["report"]
    [replayed] = [c for m in llm.last_messages for c in m.get("tool_calls") or [] if c["id"] == call.id]
    assert xml not in replayed["function"]["arguments"]
