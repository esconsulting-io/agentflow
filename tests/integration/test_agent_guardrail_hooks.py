"""Agent-side guardrail hooks over real chat turns, follow-ups, sub-agent delegation and PostgreSQL.

Chat turns run through the real chat endpoint implementation, tool executor, sub-agent dispatch, follow-up service,
run records and ``GET /conversations/{id}/messages``. Only the agent LLM, the guardrail model call and the
workspace-guardrail model probe are scripted.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import os
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import conversations as conversation_endpoints, execution
from app.endpoints.shared import BaseAgentRequest
from framework.agents import shared_registry
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.guardrails import catalog as guardrail_catalog, llm_evaluator
from framework.guardrails.catalog import GuardrailInstanceSettings, assign_agent_guardrail, create_guardrail
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
)
from framework.guardrails.execution import GuardrailExecutionPlan, resolve_guardrail_execution_plan
from framework.guardrails.llm_evaluator import GuardrailModelResponse
from framework.guardrails.prompt_block import resolve_prompt_guardrail_turn
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up
from framework.utils.async_tasks import drain_background_tasks
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_ANSWER = "Three accounts renew this quarter."
_REVISED = "Several accounts renew soon."
_CLEAR = {"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": []}


@pytest.fixture
async def tenant(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with disposable_guardrail_tenant("agent-hooks") as (name, _db):
        monkeypatch.setenv("TENANT", name)
        yield name


def _newest_user_text(messages: list[dict]) -> str:
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


class _ScriptedLLM(MockLLMService):
    """The root answers, or delegates to ResearchAgent once per user question when ``delegate`` is set."""

    def __init__(self, *, delegate: bool = False, answers: list[str] | None = None) -> None:
        super().__init__()
        self._delegate = delegate
        self._answers = answers or []
        self._delegated: set[str] = set()
        self.system_prompts: list[str] = []
        self.root_requests: list[list[dict]] = []

    async def create_chat_completion(self, messages, model, temperature=None, **kwargs):
        return await super().create_chat_completion(messages, model, temperature, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            if "Revise the assistant answer" in str(messages[0]["content"]):
                return _REVISED, None
            return "Account renewals", None
        if _CHILD_QUERY in _newest_user_text(messages):
            return "child done", None
        self.system_prompts.append(str(messages[0]["content"]))
        self.root_requests.append(messages)
        question = _newest_user_text(messages)
        if self._delegate and question not in self._delegated:
            self._delegated.add(question)
            call = SimpleNamespace(
                id=f"call_child_{uuid4().hex}",
                function=SimpleNamespace(
                    name="ResearchAgent", arguments=json.dumps({"message": _CHILD_QUERY, "blocking": True})
                ),
            )
            return None, [call]
        return (self._answers.pop(0) if self._answers else _ANSWER), None


class _GuardrailModel:
    """Records each evaluated target and answers with the scripted verdicts, then ``clear``."""

    def __init__(self, *verdicts: dict[str, Any]) -> None:
        self.targets: list[str] = []
        self._verdicts = list(verdicts)

    async def __call__(self, *, messages: list[dict[str, str]], **_kwargs: Any) -> GuardrailModelResponse:
        self.targets.append(messages[-1]["content"])
        verdict = self._verdicts.pop(0) if self._verdicts else _CLEAR
        return GuardrailModelResponse(content=json.dumps(verdict), finish_reason="stop")

    def answer_next(self, verdict: dict[str, Any]) -> None:
        self._verdicts.append(verdict)

    def evaluated(self, text: str) -> int:
        return sum(1 for target in self.targets if json.dumps(text) in target or text in target)


def _block(guardrail_id: str) -> dict[str, Any]:
    return {"state": 1, "label": "Policy", "evidence": "Matched the policy.", "triggered_guardrail_ids": [guardrail_id]}


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, llm: _ScriptedLLM, guardrail_model: _GuardrailModel) -> None:
        monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
        monkeypatch.setattr(llm_evaluator, "call_guardrail_model", guardrail_model)
        ServiceRegistry.register("llm_service", llm)
        self.tenant = os.environ["TENANT"]
        self.user_id = canonical_test_user_id(f"guardrail-hooks-{uuid4().hex}")
        self.principal = authenticated_principal_fixture(user_id=self.user_id, tenant_name=self.tenant)

    async def chat(self, agent_id: str, question: str, conversation_id: str | None = None) -> str:
        response = await execution._chat_with_agent_impl(
            request=BaseAgentRequest(
                message=question,
                message_id=f"message_{uuid4().hex}",
                stream=False,
                conversation_id=conversation_id,
            ),
            id=agent_id,
            current_user=self.principal,
            credentials=None,
        )
        await drain_background_tasks()
        return response["conversation_id"]

    async def follow_up(self, conversation_id: str, prompt: str) -> None:
        set_full_context_fixture(None, self.tenant, self.user_id)
        await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt=prompt,
            seed_part_id=f"seed_{uuid4().hex}",
            trigger_type="goal_started",
            trigger_display="Goal started",
            call_id_prefix="hooks-followup",
            run_user_id=self.user_id,
        )
        await drain_background_tasks()

    async def reviews(self, conversation_id: str) -> list[dict[str, Any] | None]:
        app = FastAPI()
        app.include_router(conversation_endpoints.router, prefix="/api/v1")
        app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: self.principal
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.get(f"/api/v1/conversations/{conversation_id}/messages")
        assert response.status_code == 200, response.text
        return [message["guardrails"] for message in response.json()["messages"] if message["role"] == "user"]


async def _agents() -> tuple[Any, Any]:
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    main = await db.get_agent_by_name("MainAgent")
    research = await db.get_agent_by_name("ResearchAgent")
    assert main is not None and research is not None
    return main, research


async def _assign_every_second_message(agent_id: str, slug: str) -> None:
    catalog = await (await get_database()).get_db_guardrail(slug)
    await assign_agent_guardrail(
        agent_id,
        slug,
        settings=GuardrailInstanceSettings(
            policy=catalog["policy"],
            replacement_message=catalog["replacement_message"],
            model=catalog["model"],
            config={},
            cadence="every_turn",
            check_every_n_messages=2,
            on_violation="correct",
        ),
        updated_by="hooks-test",
    )


async def _follow_up_run_evaluations(conversation_id: str) -> list[dict[str, Any]]:
    runs = await ConversationService.list_runs(conversation_id, limit=None)
    return [
        run.metadata.get("guardrails", {}).get("evaluations", {})
        for run in runs
        if run.metadata.get("source") == "follow_up"
    ]


async def _root_answers(conversation_id: str) -> list[tuple[str, dict[str, Any]]]:
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    return [
        (part.content, part.extra_metadata)
        for part in parts
        if part.part_type == "agent_text" and part.parent_call_id is None and part.extra_metadata.get("final_response")
    ]


async def test_a_sub_agent_prompt_guardrail_counts_the_conversation_user_messages(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delegated sub-agent's ``first_message`` prompt guardrail runs on a later user message's
    delegation, or never sees the conversation's dialogue."""
    main, research = await _agents()
    await assign_agent_guardrail(research.id, ADHERENCE_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    guardrail_model = _GuardrailModel()
    harness = _Harness(monkeypatch, _ScriptedLLM(delegate=True), guardrail_model)

    conversation_id = await harness.chat(main.id, "Which of my accounts renew soon?")
    assert guardrail_model.evaluated(_CHILD_QUERY) == 1
    await harness.chat(main.id, "And which ones renew next quarter?", conversation_id)
    assert guardrail_model.evaluated(_CHILD_QUERY) == 1


async def test_follow_ups_share_the_cadence_number_of_the_user_message_they_continue(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a follow-up counts as a user message, or earlier follow-up seeds shift the cadence count."""
    main, _research = await _agents()
    await _assign_every_second_message(main.id, PII_GUARDRAIL_ID)
    guardrail_model = _GuardrailModel()
    harness = _Harness(monkeypatch, _ScriptedLLM(), guardrail_model)

    conversation_id = await harness.chat(main.id, "user message one")
    await harness.follow_up(conversation_id, "follow up A")
    await harness.follow_up(conversation_id, "follow up B")
    await harness.chat(main.id, "user message two", conversation_id)
    await harness.follow_up(conversation_id, "follow up C")

    evaluated = [
        text
        for text in ("user message one", "follow up A", "follow up B", "user message two", "follow up C")
        if guardrail_model.evaluated(text)
    ]
    assert evaluated == ["user message two", "follow up C"]


async def test_an_audit_only_prompt_verdict_is_flagged_and_replaces_nothing(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a follow-up's background prompt verdict is recorded as ``blocked`` although no answer was
    replaced."""
    main, _research = await _agents()
    await assign_agent_guardrail(main.id, PII_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    guardrail_model = _GuardrailModel()
    harness = _Harness(monkeypatch, _ScriptedLLM(), guardrail_model)
    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    guardrail_model.answer_next(_block(PII_GUARDRAIL_ID))
    await harness.follow_up(conversation_id, "The renewal report finished.")

    (evaluations,) = await _follow_up_run_evaluations(conversation_id)
    assert evaluations["prompt:background"]["status"] == "flagged"
    assert evaluations["prompt:background"]["triggered_guardrail_ids"] == [PII_GUARDRAIL_ID]
    assert [content for content, _metadata in await _root_answers(conversation_id)] == [_ANSWER, _ANSWER]


async def test_a_persisted_turn_counts_visible_user_messages_and_reads_their_dialogue(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the turn of a follow-up seed counts hidden seeds, shows them in the dialogue, or an input that is
    not a message of the conversation resolves silently."""
    main, _research = await _agents()
    await assign_agent_guardrail(main.id, ADHERENCE_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    harness = _Harness(monkeypatch, _ScriptedLLM(), _GuardrailModel())
    conversation_id = await harness.chat(main.id, "user message one")
    await harness.follow_up(conversation_id, "hidden follow up")
    await harness.chat(main.id, "user message two", conversation_id)
    plan = await resolve_guardrail_execution_plan(main.id)
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    (seed_id,) = [part.id for part in parts if part.part_type == "user" and part.content == "hidden follow up"]
    (second_id,) = [part.id for part in parts if part.part_type == "user" and part.content == "user message two"]

    after_first = await resolve_prompt_guardrail_turn(
        plan, conversation_id=conversation_id, message_id=seed_id, prior_history=()
    )
    second = await resolve_prompt_guardrail_turn(
        plan, conversation_id=conversation_id, message_id=second_id, prior_history=()
    )

    assert [item.slug for item in after_first.plan.prompt_background] == [ADHERENCE_GUARDRAIL_ID]
    assert second.plan.prompt_background == ()
    assert second.dialogue == ()
    assert [message["content"] for message in after_first.dialogue] == ["user message one", _ANSWER]
    with pytest.raises(RuntimeError, match="is not a message of"):
        await resolve_prompt_guardrail_turn(
            plan, conversation_id=conversation_id, message_id="missing", prior_history=()
        )
    assert (
        await resolve_prompt_guardrail_turn(
            GuardrailExecutionPlan(), conversation_id=conversation_id, message_id="missing", prior_history=()
        )
    ).dialogue == ()


async def test_a_response_guardrail_steers_the_system_prompt_and_its_repair_names_no_guardrail(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a blocking response guardrail's steering does not reach the system prompt, or the repair
    instruction carries guidance written for one bundled guardrail."""
    main, _research = await _agents()
    catalog = await (await get_database()).get_db_guardrail(MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
    await assign_agent_guardrail(
        main.id,
        MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
        settings=GuardrailInstanceSettings(
            policy=None,
            replacement_message=catalog["replacement_message"],
            model=None,
            config={"max_characters": 20},
            cadence="every_turn",
            check_every_n_messages=1,
            on_violation="correct",
        ),
        updated_by="hooks-test",
    )
    llm = _ScriptedLLM(answers=["This answer is far longer than twenty characters.", "Short answer."])
    harness = _Harness(monkeypatch, llm, _GuardrailModel())

    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    assert all("Keep your final response within 20 characters." in prompt for prompt in llm.system_prompts)
    (repair,) = [
        str(message["content"])
        for message in llm.root_requests[-1]
        if message.get("role") == "system" and "Guardrail feedback:" in str(message["content"])
    ]
    assert "revise it to at most 20 characters" in repair
    assert "length limit" not in repair
    assert [content for content, _metadata in await _root_answers(conversation_id)] == ["Short answer."]


@pytest.mark.parametrize(
    ("on_violation", "verdicts", "status", "published", "blocked"),
    [
        ("correct", 1, "remediated", _REVISED, False),
        ("correct", 2, "replaced", "Outside the renewal policy.", True),
        ("replace", 1, "replaced", "Outside the renewal policy.", True),
    ],
    ids=["corrected", "correction-rejected", "replace"],
)
async def test_a_background_response_verdict_records_how_the_published_answer_changed(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    on_violation: str,
    verdicts: int,
    status: str,
    published: str,
    blocked: bool,
) -> None:
    """Fails when a remediated or replaced answer leaves the run ``flagged``, the replaced answer lacks the shared
    guardrail metadata, or a follow-up's flagged answer records no reason for staying as published."""

    async def _no_probe(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    main, _research = await _agents()
    pii_model = (await (await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"]
    setting = await create_guardrail(
        name="Renewal policy",
        description="",
        stage="response",
        execution_mode="background",
        policy="Answer only about renewals.",
        model=pii_model,
        replacement_message="Outside the renewal policy.",
        cadence="every_turn",
        check_every_n_messages=1,
        on_violation=on_violation,
        created_by="hooks-test",
    )
    slug = setting["id"]
    await assign_agent_guardrail(main.id, slug, settings=None, updated_by="hooks-test")
    guardrail_model = _GuardrailModel(*([_block(slug)] * verdicts))
    harness = _Harness(monkeypatch, _ScriptedLLM(), guardrail_model)

    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    ((content, metadata),) = await _root_answers(conversation_id)
    assert content == published
    assert metadata["guardrail_block"] is blocked
    assert metadata["guardrail_triggered_ids"] == [slug]
    assert metadata["guardrail_label"] == "Policy"
    assert metadata["guardrail_evidence"] == "Matched the policy."
    (review,) = await harness.reviews(conversation_id)
    assert review is not None
    assert review["status"] == status
    assert "remediation_skip_reason" not in review

    guardrail_model.answer_next(_block(slug))
    await harness.follow_up(conversation_id, "The renewal report finished.")
    (evaluations,) = await _follow_up_run_evaluations(conversation_id)
    assert evaluations["response:background"]["status"] == "flagged"
    assert evaluations["response:background"]["remediation_skip_reason"] == "not_user_chat"
    assert [answer for answer, _metadata in await _root_answers(conversation_id)] == [published, _ANSWER]
