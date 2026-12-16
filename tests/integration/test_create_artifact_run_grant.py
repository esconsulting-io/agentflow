"""``create_artifact`` reaches a structured-output run that can author artifacts, and no other run.

Turns run through the chat endpoint implementation on a disposable tenant. ResearchAgent is assigned the ``report``
artifact type but no capability that needs a new artifact id mid-turn, so its plain chat turns author inline and do
not see ``create_artifact``. Only the agent LLM is scripted.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import re
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from agents.evaluation_judge_agent import EVALUATION_JUDGE_AGENT_NAME
from framework.agents.goal_follow_up_context import load_goal_follow_up_context
from framework.agents.root_agent_follow_up_service import trigger_agent_follow_up
from framework.artifacts.artifact_service import ArtifactService
from framework.bootstrap.tenant_tools import tenant_tools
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
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REPORT = {"title": "Renewals", "content": "Three accounts renew this quarter."}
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
        self.tool_names: list[set[str]] = []

    def _get_intelligent_response(self, messages, tools):
        if not any(_QUESTION in str(message.get("content")) for message in messages):
            return "Renewals", None
        self.tool_names.append({tool["function"]["name"] for tool in tools})
        return self.steps.pop(0)


def _create_report_call() -> tuple[None, list[SimpleNamespace]]:
    call = SimpleNamespace(
        id=f"call_{uuid4().hex}",
        function=SimpleNamespace(
            name="create_artifact", arguments=json.dumps({"artifact_type": "report", "content": _REPORT})
        ),
    )
    return None, [call]


async def test_a_structured_output_run_gains_create_artifact_and_saves_through_it(
    artifact_grant_tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an agent without a dependency on create_artifact sees it in a plain run, or when a
    response_format run, where inline tags are not parsed, cannot create an artifact through it."""
    _main, research = await bootstrapped_agents()
    db = await get_database()
    async with db.async_session_factory() as session:
        report_id = await session.scalar(text("SELECT id::text FROM artifacts WHERE name = 'report'"))
    await attach_agent_resource_with_required_tools(db, research.id, resource_type="artifact", resource_id=report_id)
    llm = _ScriptedLLM(("Plain answer.", None), _create_report_call(), ('{"answer":"saved"}', None))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())

    plain = (await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=research.id)).id
    await harness.respond(research.id, _QUESTION, conversation_id=plain)
    structured = (await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=research.id)).id
    await harness.respond(
        research.id,
        _QUESTION,
        conversation_id=structured,
        response_format=_FORMAT,
    )

    assert ["create_artifact" in names for names in llm.tool_names] == [False, True, True]
    assert [content for content, _metadata in await root_answers(structured)] == ['{"answer":"saved"}']
    (saved,) = await ArtifactService.get_artifacts_by_conversation(structured)
    assert (saved.artifact_type, saved.content["title"]) == ("report", _REPORT["title"])
    assert await ArtifactService.get_artifacts_by_conversation(plain) == []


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
    unassigned = await structured_turn(research.id)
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


async def test_upgrading_a_seeded_main_agent_keeps_create_artifact_through_the_tool_sync(
    artifact_grant_tenant: str,  # noqa: ARG001 - binds the disposable tenant
) -> None:
    """Fails when the tool sync commits MainAgent without create_artifact after pruning the seed row an older
    release wrote, leaving a gap until a later requirement convergence."""
    main, _research = await bootstrapped_agents()
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                UPDATE agent_tools SET config = '{}'::jsonb, assignment_source = 'system_default', archived_at = NULL
                WHERE agent_id = :agent_id AND tool_id = (SELECT id FROM tools WHERE name = 'create_artifact')
            """),
            {"agent_id": main.id},
        )
        await session.commit()

    await tenant_tools.sync_system_tools_to_db(db)

    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT (at.archived_at IS NULL) AS is_active, at.assignment_source, at.config FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id WHERE at.agent_id = :agent_id AND t.name = 'create_artifact'
                """),
                {"agent_id": main.id},
            )
        ).one()
    assert (row.is_active, row.assignment_source, row.config["_managed_by_tool_requirement"]) == (
        True,
        "system_default",
        True,
    )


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
    draft through create_artifact and arm wait_for_artifact_response on a review type, or when it can park the goal
    waiting on a type that has no review and so never resolves."""
    main, _research = await bootstrapped_agents()
    created: list[str] = []
    wait_results: list[str] = []

    def create_draft(_messages: Any) -> tuple[None, list[SimpleNamespace]]:
        call = SimpleNamespace(
            id=f"call_{uuid4().hex}",
            function=SimpleNamespace(
                name="create_artifact", arguments=json.dumps({"artifact_type": artifact_type, "content": draft})
            ),
        )
        return None, [call]

    def wait_on_draft(messages: Any) -> tuple[None, list[SimpleNamespace]]:
        result = next(m for m in reversed(messages) if m.get("role") == "tool")
        created.append(re.search(r"art_[A-Za-z0-9_-]+", str(result["content"])).group(0))
        call = SimpleNamespace(
            id=f"call_{uuid4().hex}",
            function=SimpleNamespace(
                name="wait_for_artifact_response",
                arguments=json.dumps({"artifact_id": created[0], "summary": "Review and send the renewal email."}),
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

    llm = _StepLLM(create_draft, wait_on_draft, finish)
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
    assert all("create_artifact" in names and "wait_for_artifact_response" in names for names in llm.tool_names)
    (saved,) = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    assert (saved.id, saved.artifact_type) == (created[0], artifact_type)
    goal = await GoalService.get_active_goal(conversation_id)
    assert goal is not None
    if artifact_type == "draft_email":
        assert goal.goal.status == "waiting"
        assert goal.goal.extra_metadata["waiting_on_artifact"]["artifact_id"] == saved.id
    else:
        assert goal.goal.status != "waiting"
        assert "waiting_on_artifact" not in goal.goal.extra_metadata
        assert "Artifact type 'report' has no user review" in wait_results[0]
