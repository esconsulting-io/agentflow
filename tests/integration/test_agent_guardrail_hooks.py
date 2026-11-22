"""Agent-side guardrail hooks over real chat turns, follow-ups, sub-agent delegation and PostgreSQL.

Chat turns run through the real chat endpoint implementation, tool executor, sub-agent dispatch, follow-up service,
run records and ``GET /conversations/{id}/messages``. Only the agent LLM, the guardrail model call and the
workspace-guardrail model probe are scripted.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from framework.database.connection import get_database
from framework.guardrails import catalog as guardrail_catalog
from framework.guardrails.catalog import GuardrailInstanceSettings, assign_agent_guardrail, create_guardrail
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
)
from framework.guardrails.execution import GuardrailExecutionPlan, resolve_guardrail_execution_plan
from framework.guardrails.prompt_block import resolve_prompt_guardrail_turn
from framework.services.conversation_service import ConversationService
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.guardrail_chat import (
    ChatHarness,
    GuardrailModel,
    block_verdict,
    bootstrapped_agents,
    root_answers,
    run_evaluations,
)
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_ANSWER = "Three accounts renew this quarter."
_REVISED = "Several accounts renew soon."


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


async def test_a_sub_agent_prompt_guardrail_counts_the_conversation_user_messages(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delegated sub-agent's ``first_message`` prompt guardrail runs on a later user message's
    delegation, or never sees the conversation's dialogue."""
    main, research = await bootstrapped_agents()
    await assign_agent_guardrail(research.id, ADHERENCE_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    guardrail_model = GuardrailModel()
    harness = ChatHarness(monkeypatch, _ScriptedLLM(delegate=True), guardrail_model)

    conversation_id = await harness.chat(main.id, "Which of my accounts renew soon?")
    assert guardrail_model.evaluated(_CHILD_QUERY) == 1
    await harness.chat(main.id, "And which ones renew next quarter?", conversation_id)
    assert guardrail_model.evaluated(_CHILD_QUERY) == 1


async def test_follow_ups_share_the_cadence_number_of_the_user_message_they_continue(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a follow-up counts as a user message, or earlier follow-up seeds shift the cadence count."""
    main, _research = await bootstrapped_agents()
    await _assign_every_second_message(main.id, PII_GUARDRAIL_ID)
    guardrail_model = GuardrailModel()
    harness = ChatHarness(monkeypatch, _ScriptedLLM(), guardrail_model)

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
    main, _research = await bootstrapped_agents()
    await assign_agent_guardrail(main.id, PII_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    guardrail_model = GuardrailModel()
    harness = ChatHarness(monkeypatch, _ScriptedLLM(), guardrail_model)
    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    guardrail_model.answer_next(block_verdict(PII_GUARDRAIL_ID))
    await harness.follow_up(conversation_id, "The renewal report finished.")

    (evaluations,) = await run_evaluations(conversation_id, source="follow_up")
    assert evaluations["prompt:background"]["status"] == "flagged"
    assert evaluations["prompt:background"]["triggered_guardrail_ids"] == [PII_GUARDRAIL_ID]
    assert [content for content, _metadata in await root_answers(conversation_id)] == [_ANSWER, _ANSWER]


async def test_a_persisted_turn_counts_visible_user_messages_and_reads_their_dialogue(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the turn of a follow-up seed counts hidden seeds, shows them in the dialogue, or an input that is
    not a message of the conversation resolves silently."""
    main, _research = await bootstrapped_agents()
    await assign_agent_guardrail(main.id, ADHERENCE_GUARDRAIL_ID, settings=None, updated_by="hooks-test")
    harness = ChatHarness(monkeypatch, _ScriptedLLM(), GuardrailModel())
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
    main, _research = await bootstrapped_agents()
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
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())

    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    assert all("Keep your final response within 20 characters." in prompt for prompt in llm.system_prompts)
    (repair,) = [
        str(message["content"])
        for message in llm.root_requests[-1]
        if message.get("role") == "system" and "Guardrail feedback:" in str(message["content"])
    ]
    assert "revise it to at most 20 characters" in repair
    assert "length limit" not in repair
    assert [content for content, _metadata in await root_answers(conversation_id)] == ["Short answer."]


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
    main, _research = await bootstrapped_agents()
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
    guardrail_model = GuardrailModel(*([block_verdict(slug)] * verdicts))
    harness = ChatHarness(monkeypatch, _ScriptedLLM(), guardrail_model)

    conversation_id = await harness.chat(main.id, "Summarize my renewals.")

    ((content, metadata),) = await root_answers(conversation_id)
    assert content == published
    assert metadata["guardrail_block"] is blocked
    assert metadata["guardrail_triggered_ids"] == [slug]
    assert metadata["guardrail_label"] == "Policy"
    assert metadata["guardrail_evidence"] == "Matched the policy."
    (review,) = await harness.reviews(conversation_id)
    assert review is not None
    assert review["status"] == status
    assert "remediation_skip_reason" not in review

    guardrail_model.answer_next(block_verdict(slug))
    await harness.follow_up(conversation_id, "The renewal report finished.")
    (evaluations,) = await run_evaluations(conversation_id, source="follow_up")
    assert evaluations["response:background"]["status"] == "flagged"
    assert evaluations["response:background"]["remediation_skip_reason"] == "not_user_chat"
    assert [answer for answer, _metadata in await root_answers(conversation_id)] == [published, _ANSWER]
