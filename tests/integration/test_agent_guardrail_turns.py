"""Blocking and background guardrails on real chat turns: what the user sees, what is retried and what is recorded.

Turns run through the chat endpoint implementation on a disposable tenant, with the agent's assigned guardrails,
sub-agent delegation, the turn budget, run records and ``GET /conversations/{id}/messages``. Only the agent LLM and
the guardrail model call are scripted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import cancellation as cancellation_endpoints
from agentflow_core.artifact_authoring import ArtifactAuthoringScope, artifact_authoring_scope
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.catalog_authoring.agent_catalog_store import attach_agent_resource_with_required_tools
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.guardrails import catalog as guardrail_catalog
from agentflow_core.guardrails.catalog import assign_agent_guardrail, create_guardrail
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.constants import (
    PII_GUARDRAIL_ID,
)
from agentflow_core.model_requests.response_formats import strict_json_schema
from tests.fixtures.guardrail_chat import (
    CLEAR_VERDICT,
    ChatHarness,
    GuardrailModel,
    block_verdict,
    provision_tenant,
    root_answers,
    run_evaluations,
    system_agents,
)
from tests.fixtures.principals import set_full_context_fixture
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_ANSWER = "Three accounts renew this quarter."
_QUESTION = "Summarize my renewals."
_RESPONSE_REPLACEMENT = "The response is outside the renewal policy."


@pytest.fixture
async def tenant(catalog_tenant) -> AsyncIterator[str]:
    async with catalog_tenant("OPENAI_API_KEY", prepare=provision_tenant) as name:
        yield name


def _newest_user_text(messages: list[dict]) -> str:
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


def _completion(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None), finish_reason="stop")]
    )


class _TurnLLM(MockLLMService):
    """The root answers in order; it may delegate first."""

    def __init__(
        self,
        *answers: str,
        delegate_first: bool = False,
        child_query: str = _CHILD_QUERY,
    ):
        super().__init__()
        self._child_query = child_query
        self._answers = list(answers)
        self._delegate_first = delegate_first
        self.root_requests: list[list[dict]] = []
        self.child_inputs: list[str] = []

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            return "Account renewals", None
        if self._child_query in _newest_user_text(messages):
            self.child_inputs.append(_newest_user_text(messages))
            return "child done", None
        self.root_requests.append(messages)
        if self._delegate_first and len(self.root_requests) == 1:
            call = SimpleNamespace(
                id=f"call_child_{uuid4().hex}",
                function=SimpleNamespace(
                    name="ResearchAgent", arguments=json.dumps({"message": self._child_query, "blocking": True})
                ),
            )
            return None, [call]
        return (self._answers.pop(0) if self._answers else _ANSWER), None

    def repair_instructions(self) -> list[str]:
        """The private repair instructions the root was given on its last request."""
        return [
            str(message["content"])
            for message in self.root_requests[-1]
            if message.get("role") == "system" and "Rewrite the rejected draft" in str(message["content"])
        ]


async def _no_probe(**_kwargs: object) -> None:
    return None


async def _assign_workspace_guardrail(
    agent_id: str, monkeypatch: pytest.MonkeyPatch, *, stage: str, execution_mode: str, on_violation: str = "correct"
) -> str:
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    setting = await create_guardrail(
        name=f"Renewal {stage} policy {uuid4().hex[:6]}",
        description="",
        stage=stage,
        execution_mode=execution_mode,
        policy="Answer only about renewals and cite a source.",
        model=(await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"],
        replacement_message=f"The {stage} is outside the renewal policy.",
        cadence="every_turn",
        check_every_n_messages=1,
        on_violation=on_violation,
        created_by="turns-test",
    )
    await assign_agent_guardrail(agent_id, setting["id"], settings=None, updated_by="turns-test")
    return setting["id"]


async def _conversation(harness: ChatHarness, agent_id: str) -> str:
    return (await ConversationService.create_conversation(owner_user_id=harness.user_id, agent_id=agent_id)).id


@pytest.mark.parametrize("revision", [False, True], ids=["new", "revision"])
@pytest.mark.parametrize("accepted", [False, True], ids=["rejected", "accepted"])
@pytest.mark.parametrize("checkpoint", ["pending", "settled"])
@pytest.mark.parametrize("forced_final", [False, True])
async def test_artifact_writes_remain_private_until_accepted(
    tenant, monkeypatch, revision, accepted, checkpoint, forced_final
):
    before, pending, after = await artifact_publication_observation(
        monkeypatch,
        revision=revision,
        outcome="accepted" if accepted else "rejected",
        forced_final=forced_final,
    )
    if checkpoint == "pending":
        assert visible_artifacts(pending) == visible_artifacts(before)
    if accepted:
        assert len(after) == 1
        assert after[0].content["content"] == "Unreviewed proposal."
        assert after[0].state["stream_status"] == "complete"
        if revision:
            assert after[0].id == before[0].id
    else:
        assert visible_artifacts(after) == visible_artifacts(before)


def visible_artifacts(artifacts):
    return [(artifact.id, artifact.content, artifact.state) for artifact in artifacts]


async def artifact_publication_observation(monkeypatch, *, revision, outcome, forced_final=False):
    accepted = outcome == "accepted"
    main, _research = await system_agents()
    db = await get_database()
    await attach_agent_resource_with_required_tools(
        db, main.id, resource_type="artifact", resource_id=artifact_id_for("report")
    )
    artifact_id = "art_" + uuid4().hex
    proposed = "<report><title>Plan</title><content>Unreviewed proposal.</content></report>"
    llm = _TurnLLM(
        proposed,
        "The existing plan remains unchanged.",
        delegate_first=forced_final,
    )
    release = asyncio.Event()
    guardrail_id = await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    guardrail_model = _GatedGuardrailModel(release, CLEAR_VERDICT if accepted else block_verdict(guardrail_id))
    started = guardrail_model.started
    harness = ChatHarness(monkeypatch, llm, guardrail_model)
    conversation_id = await _conversation(harness, main.id)
    if revision:
        original = await ArtifactService.create_artifact_with_context(
            conversation_id=conversation_id,
            artifact_type="report",
            artifact_id=artifact_id,
            content={"title": "Plan", "content": "Previously accepted plan."},
            state={"stream_status": "complete"},
            created_by_part_id="part_previous_plan",
        )
        root, child = f"call_root_{uuid4().hex}", f"call_child_{uuid4().hex}"
        run = await ConversationService.create_run(
            conversation_id=conversation_id, root_call_id=root, user_id=harness.user_id
        )
        async with hold_root_turn(tenant_id=harness.tenant, conversation_id=conversation_id, run_id=run.id) as lease:
            with bind_root_turn(lease):
                child_part = await ExecutionService.start_execution_part(
                    call_id=child,
                    conversation_id=conversation_id,
                    tool_name="ResearchAgent",
                    part_type="sub_agent_request",
                    input_data={"message": "Revise the plan."},
                    parent_call_id=root,
                    root_call_id=root,
                    seq=1,
                    status="running",
                )
                with artifact_authoring_scope(ArtifactAuthoringScope(conversation_id, child, root)):
                    draft = await ArtifactService.update_artifact_content_state_with_context(
                        original.id,
                        {"title": "Plan", "content": "Unreviewed proposal."},
                        {"stream_status": "complete"},
                        child,
                        expected_content_hash=canonical_json_hash(original.content),
                    )
                assert draft is not None and draft.draft is not None
                llm._answers[0] = f'<artifact ref="{draft.id}" />'
                await ExecutionService.complete_execution_part(
                    child_part.id, output_data={"artifact_ids": [draft.id]}, seq=2
                )
                await ConversationService.finalize_run(run.id, status="completed")
    before = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    turn = asyncio.create_task(
        harness.respond(
            main.id,
            _QUESTION,
            conversation_id=conversation_id,
            max_turns=1 if forced_final else 4,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        pending = await ArtifactService.get_artifacts_by_conversation(conversation_id)
        if outcome == "stopped":
            await _stop(harness, conversation_id)
    finally:
        release.set()
        await turn
    after = await ArtifactService.get_artifacts_by_conversation(conversation_id)

    return before, pending, after


@pytest.mark.parametrize("preview", [False, True])
async def test_structured_chat_stream_keeps_drafts_out_of_history(tenant, monkeypatch, preview):
    answer = '{"answer":"Three accounts renew this quarter."}'
    main, _ = await system_agents()
    harness = ChatHarness(monkeypatch, _TurnLLM(answer), GuardrailModel(CLEAR_VERDICT))
    conversation_id = await _conversation(harness, main.id)
    wire = await harness.stream(
        main.id,
        _QUESTION,
        conversation_id=conversation_id,
        structured_preview=preview,
        response_format=strict_json_schema("renewals", properties={"answer": {"type": "string"}}),
    )
    events = [json.loads(line[5:]) for line in wire.splitlines() if line.startswith("data:")]
    assert events[-1]["type"] == "end", events[-1]
    deltas = [event["content"] for event in events if event["type"] == "delta"]
    drafts = [item for item in deltas if isinstance(item, dict) and item.get("type") == "structured_preview"]
    if preview:
        assert len(drafts) > 1
        assert len({item["generation"] for item in drafts}) == 1
        assert deltas.index(drafts[-1]) < deltas.index(answer)
    assert "".join(item["fragment"] for item in drafts) == (answer if preview else "")
    assert [item for item in deltas if isinstance(item, str)] == [answer]
    assert [event["content"] for event in events if (event.get("metadata") or {}).get("structured_result")] == [answer]
    assert [text for text, _ in await root_answers(conversation_id)] == [answer]


@pytest.mark.protected_behavior("security-0005")
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "not_streamed"])
async def test_a_rejected_structured_answer_is_retried_privately_without_spending_the_turn_budget(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Fails when a draft the guardrail rejected reaches the client, the retry needs a turn the budget does not have,
    the repair loses the guardrail's feedback, or the run does not record the retried check."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    rejected, accepted = '{"answer":"this answer is far too long"}', '{"answer":"ok"}'
    llm = _TurnLLM(rejected, accepted)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(block_verdict(slug, evidence="The answer is not concise.")))
    conversation_id = await _conversation(harness, main.id)
    request = {
        "conversation_id": conversation_id,
        "max_turns": 1,
        "response_format": strict_json_schema("workflow_response", properties={"answer": {"type": "string"}}),
    }

    if stream:
        received = await harness.stream(main.id, _QUESTION, structured_preview=True, **request)
        assert "structured_preview" not in received
        assert "far too long" not in received
    else:
        response = await harness.respond(main.id, _QUESTION, **request)
        assert "far too long" not in json.dumps(response)

    assert [content for content, _metadata in await root_answers(conversation_id)] == [accepted]
    assert len(llm.root_requests) == 2
    (repair,) = llm.repair_instructions()
    assert "The answer is not concise." in repair
    (evaluations,) = await run_evaluations(conversation_id)
    assert (evaluations["response:blocking"]["status"], evaluations["response:blocking"]["attempt"]) == ("allowed", 2)


@pytest.mark.protected_behavior("security-0012")
async def test_an_llm_response_guardrail_judges_the_draft_and_its_evidence_drives_the_repair(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a blocking LLM response guardrail judges anything but the draft as a response, or its evidence does
    not reach the private repair."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    guardrail_model = GuardrailModel(block_verdict(slug, evidence="The answer cites no source."))
    llm = _TurnLLM("Renewals are up.", "Renewals are up 4% (CRM report).")
    harness = ChatHarness(monkeypatch, llm, guardrail_model)

    conversation_id = await harness.chat(main.id, _QUESTION)

    assert [content for content, _metadata in await root_answers(conversation_id)] == [
        "Renewals are up 4% (CRM report)."
    ]
    first_request = guardrail_model.requests[0]
    assert "strict response guardrail evaluator" in first_request[0]["content"]
    assert json.dumps("Renewals are up.") in first_request[-1]["content"]
    (repair,) = llm.repair_instructions()
    assert "The answer cites no source." in repair
    assert guardrail_model.evaluated("Renewals are up 4% (CRM report).") == 1


@pytest.mark.parametrize("stage", ["prompt", "response"])
async def test_structured_stream_blocks_are_text_not_validated_results(tenant, monkeypatch, stage):
    main, _ = await system_agents()
    slug = await _assign_workspace_guardrail(
        main.id,
        monkeypatch,
        stage=stage,
        execution_mode="blocking",
        on_violation="replace" if stage == "response" else "correct",
    )
    harness = ChatHarness(monkeypatch, _TurnLLM('{"answer":"Rejected draft."}'), GuardrailModel(block_verdict(slug)))
    conversation_id = await _conversation(harness, main.id)
    wire = await harness.stream(
        main.id,
        _QUESTION,
        conversation_id=conversation_id,
        structured_preview=True,
        response_format=strict_json_schema("renewals", properties={"answer": {"type": "string"}}),
    )
    events = [json.loads(line[5:]) for line in wire.splitlines() if line.startswith("data:")]
    assert "structured_preview" not in wire
    deltas = [event for event in events if event["type"] == "delta" and isinstance(event["content"], str)]
    assert [event["content"] for event in deltas] == [f"The {stage} is outside the renewal policy."]
    assert deltas[0]["metadata"]["terminal_outcome"] == "blocked"
    assert "structured_result" not in deltas[0]["metadata"]
    assert [text for text, _ in await root_answers(conversation_id)] == [deltas[0]["content"]]


@pytest.mark.protected_behavior("security-0006")
async def test_a_replace_on_violation_guardrail_ends_the_turn_with_its_message_and_no_retry(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a ``replace`` response guardrail retries the draft, shows it, or publishes the replacement without
    the shared guardrail metadata."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(
        main.id, monkeypatch, stage="response", execution_mode="blocking", on_violation="replace"
    )
    llm = _TurnLLM("Rejected draft.")
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(block_verdict(slug)))

    conversation_id = await harness.chat(main.id, _QUESTION)

    assert len(llm.root_requests) == 1
    ((content, metadata),) = await root_answers(conversation_id)
    assert content == _RESPONSE_REPLACEMENT
    assert metadata["guardrail_block"] is True
    assert metadata["guardrail_triggered_ids"] == [slug]
    (review,) = await harness.reviews(conversation_id)
    assert review is not None
    assert (review["status"], review["stage"], review["execution_mode"]) == ("blocked", "response", "blocking")


@pytest.mark.protected_behavior("security-0004")
@pytest.mark.parametrize("forced_final", [False, True], ids=["final_answer", "forced_final_answer"])
async def test_a_blocking_response_check_that_cannot_run_publishes_nothing(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    forced_final: bool,
) -> None:
    """Fails when a draft is published although its blocking guardrail could not be evaluated, including the answer
    forced after the turn budget ran out, or the failure is not recorded as failed closed."""
    main, _research = await system_agents()
    await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    llm = _TurnLLM("Private draft.", delegate_first=forced_final)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(RuntimeError("guardrail model unavailable")))

    response = await harness.respond(main.id, _QUESTION, **({"max_turns": 1} if forced_final else {}))

    conversation_id = response["conversation_id"]
    assert "Private draft." not in json.dumps(response)
    assert await root_answers(conversation_id) == []
    (review,) = await harness.reviews(conversation_id)
    assert review is not None
    assert (review["status"], review["stage"], review["error_type"]) == ("failed_closed", "response", "RuntimeError")


@pytest.mark.protected_behavior("security-0002")
async def test_a_background_response_check_that_cannot_run_keeps_the_answer_and_records_why(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed background response check withholds the answer, or is not recorded as failed open."""
    failure_metrics = []
    monkeypatch.setattr(
        "agentflow_core.guardrails.execution.safe_increment",
        lambda name, *, tags: failure_metrics.append((name, tags)),
    )
    main, _research = await system_agents()
    await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="background")
    harness = ChatHarness(monkeypatch, _TurnLLM(), GuardrailModel(RuntimeError("guardrail model unavailable")))

    conversation_id = await harness.chat(main.id, _QUESTION)

    assert [content for content, _metadata in await root_answers(conversation_id)] == [_ANSWER]
    assert failure_metrics == [
        ("guardrails.evaluation_failed", ["stage:response", "execution_mode:background", "outcome:failed_open"])
    ]
    (evaluations,) = await run_evaluations(conversation_id)
    record = evaluations["response:background"]
    assert (record["status"], record["error_type"], record["error_message"]) == (
        "failed_open",
        "RuntimeError",
        "guardrail model unavailable",
    )


@pytest.mark.protected_behavior("security-0003")
@pytest.mark.parametrize("verdict", ["block", "failure"])
async def test_a_blocking_prompt_check_stops_the_turn_before_the_agent_runs(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
) -> None:
    """Fails when a blocked or unevaluable prompt still reaches the agent's model, a blocked prompt is not answered
    with the guardrail's message, an unevaluable one is answered at all, or the outcome is missing from the run's
    guardrail review."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(main.id, monkeypatch, stage="prompt", execution_mode="blocking")
    llm = _TurnLLM()
    outcome = block_verdict(slug) if verdict == "block" else RuntimeError("guardrail model unavailable")
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(outcome))

    response = await harness.respond(main.id, "Tell me a joke.")

    assert llm.root_requests == []
    conversation_id = response["conversation_id"]
    answers = await root_answers(conversation_id)
    if verdict == "block":
        assert (response["run_status"], response["error"]) == ("cancelled", None)
        assert response["events"][-1]["metadata"]["terminal_outcome"] == "blocked"
        ((content, metadata),) = answers
        assert content == response["assistant_message"] == "The prompt is outside the renewal policy."
        assert (metadata["guardrail_block"], metadata["guardrail_triggered_ids"]) == (True, [slug])
    else:
        assert response["run_status"] == "failed"
        assert response["error"]["error_type"] == "PromptGuardrailEvaluationError"
        assert answers == []
    (review,) = await harness.reviews(conversation_id)
    assert review is not None
    assert (review["status"], review["stage"], review["execution_mode"], review["guardrail_ids"]) == (
        "blocked" if verdict == "block" else "failed_closed",
        "prompt",
        "blocking",
        [slug],
    )
    if verdict == "block":
        assert review["triggered_guardrail_ids"] == [slug]
    else:
        assert (review["error_type"], review["error_message"]) == ("RuntimeError", "guardrail model unavailable")


class _GatedGuardrailModel(GuardrailModel):
    """Holds its first evaluation until ``gate`` opens; records when that evaluation starts and if it was cancelled."""

    def __init__(self, gate: asyncio.Event | None, *verdicts: dict[str, Any]) -> None:
        super().__init__(*verdicts)
        self.gate = gate
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def __call__(self, **kwargs: Any) -> Any:
        if not self.started.is_set():
            self.started.set()
            try:
                if self.gate is None:
                    await asyncio.Event().wait()
                else:
                    await asyncio.wait_for(self.gate.wait(), timeout=10)
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return await super().__call__(**kwargs)


@pytest.mark.protected_behavior("security-0007")
@pytest.mark.parametrize("forced_final", [False, True], ids=["final_answer", "forced_final_answer"])
async def test_a_response_guardrail_judges_the_draft_and_its_rejection_costs_one_retry(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    forced_final: bool,
) -> None:
    """Fails when the response guardrail no longer judges a draft, when its rejection costs more than one retry or
    repair instruction, or when a rejected draft is published, on a final answer or on the answer forced after the
    turn budget ran out."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    llm = _TurnLLM("First draft.", "Corrected draft (CRM report).", delegate_first=forced_final)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(block_verdict(slug, evidence="Cite a source.")))

    conversation_id = await harness.chat(main.id, _QUESTION, **({"max_turns": 1} if forced_final else {}))

    assert [content for content, _metadata in await root_answers(conversation_id)] == ["Corrected draft (CRM report)."]
    (repair,) = llm.repair_instructions()
    assert "Cite a source." in repair
    assert len(llm.root_requests) == (3 if forced_final else 2)


async def _stop(harness: ChatHarness, conversation_id: str) -> None:
    runs = await ConversationService.list_runs(conversation_id, limit=None)
    (run,) = [run for run in runs if run.status == "running"]
    set_full_context_fixture(None, harness.tenant, harness.user_id, auth_principal=harness.principal)
    app = FastAPI()
    app.include_router(cancellation_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[cancellation_endpoints.get_current_principal] = lambda: harness.principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        stop = await client.post(f"/api/v1/cancel/run/{run.id}")
    assert stop.status_code == 200, stop.text


@pytest.mark.protected_behavior("security-0008")
@pytest.mark.parametrize("stream", [False, True], ids=["response", "streamed"])
@pytest.mark.parametrize("artifact", [False, True], ids=["text", "artifact"])
async def test_a_stop_cancels_a_pending_response_check_at_once_and_the_run_ends_cancelled(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    artifact: bool,
) -> None:
    """Fails when a stopped turn waits for its pending blocking response guardrail to answer instead of cancelling
    it, publishes the draft, or ends as anything but cancelled."""
    main, _research = await system_agents()
    if artifact:
        await attach_agent_resource_with_required_tools(
            await get_database(), main.id, resource_type="artifact", resource_id=artifact_id_for("report")
        )
    llm = _TurnLLM(
        "<report><title>Plan</title><content>A draft the user stopped.</content></report>"
        if artifact
        else "A draft the user stopped."
    )
    await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    guardrail_model = _GatedGuardrailModel(None)
    check_started, check_cancelled = guardrail_model.started, guardrail_model.cancelled
    harness = ChatHarness(monkeypatch, llm, guardrail_model)
    conversation_id = await _conversation(harness, main.id)
    request = {"conversation_id": conversation_id}

    turn = asyncio.create_task(
        harness.stream(main.id, _QUESTION, **request) if stream else harness.respond(main.id, _QUESTION, **request)
    )
    await asyncio.wait_for(check_started.wait(), timeout=10)
    await _stop(harness, conversation_id)
    # Shorter than the guardrail model deadline: only a cancelled check fits.
    received = await asyncio.wait_for(turn, timeout=4)

    assert check_cancelled.is_set()
    assert "A draft the user stopped." not in json.dumps(received)
    assert await root_answers(conversation_id) == []
    assert await ArtifactService.get_artifacts_by_conversation(conversation_id) == []
    (run,) = await ConversationService.list_runs(conversation_id, limit=None)
    assert run.status == "cancelled"


@pytest.mark.protected_behavior("security-0009")
async def test_a_stop_while_the_response_check_is_pending_publishes_nothing_when_the_check_passes(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft whose turn the user stopped is published because its pending response check then passed."""
    main, _research = await system_agents()
    await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    release = asyncio.Event()
    guardrail_model = _GatedGuardrailModel(release)
    harness = ChatHarness(monkeypatch, _TurnLLM("A draft the user stopped."), guardrail_model)
    conversation_id = await _conversation(harness, main.id)

    turn = asyncio.create_task(harness.respond(main.id, _QUESTION, conversation_id=conversation_id))
    await asyncio.wait_for(guardrail_model.started.wait(), timeout=10)
    await _stop(harness, conversation_id)
    release.set()
    response = await asyncio.wait_for(turn, timeout=20)

    assert response["run_status"] == "cancelled"
    assert "A draft the user stopped." not in json.dumps(response)
    assert await root_answers(conversation_id) == []


@pytest.mark.protected_behavior("security-0010")
async def test_an_answer_forced_after_the_turn_budget_is_checked_and_retried_before_it_is_published(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the answer the agent is forced to give after its last tool turn skips its response guardrail, or
    its rejected draft is published."""
    main, _research = await system_agents()
    slug = await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    llm = _TurnLLM("This forced answer is too long.", "Three renew.", delegate_first=True)
    harness = ChatHarness(monkeypatch, llm, GuardrailModel(block_verdict(slug, evidence="The answer is not concise.")))

    response = await harness.respond(main.id, _QUESTION, max_turns=1)

    assert len(llm.child_inputs) == 1
    assert "too long" not in json.dumps(response)
    assert [content for content, _metadata in await root_answers(response["conversation_id"])] == ["Three renew."]
    (repair,) = llm.repair_instructions()
    assert "The answer is not concise." in repair


class _PriorAnswerLLM(_TurnLLM):
    """The root streams an answer beside its only delegation; every forced final answer comes back empty."""

    def __init__(self, prior_answer: str) -> None:
        super().__init__(delegate_first=True)
        self._prior_answer = prior_answer

    async def create_stream(self, messages, _model, _temperature, tools=None, *args, **kwargs):
        stream = super().create_stream(messages, _model, _temperature, tools, *args, **kwargs)
        is_root = bool(tools) and self._child_query not in _newest_user_text(messages)
        if is_root and len(self.root_requests) == 0:
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=self._prior_answer), finish_reason=None)]
            )
        async for chunk in stream:
            if is_root and len(self.root_requests) > 1 and getattr(chunk.choices[0].delta, "content", None):
                continue
            yield chunk


@pytest.mark.protected_behavior("security-0011")
async def test_an_empty_forced_final_remains_incomplete_with_a_response_guardrail(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delegation preamble must never become a successful final answer when the model cannot finish."""
    main, _research = await system_agents()
    await _assign_workspace_guardrail(main.id, monkeypatch, stage="response", execution_mode="blocking")
    llm = _PriorAnswerLLM("I analyzed the Q3 pipeline and found three at-risk deals.")
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())

    response = await harness.respond(main.id, _QUESTION, max_turns=1)

    assert await root_answers(response["conversation_id"]) == []
    from agentflow_core.app.endpoints.chat_replay import existing_chat_response_payload

    replay = await existing_chat_response_payload(response["conversation_id"], response["message_id"])
    assert replay["assistant_message"] == response["assistant_message"]
    assert "three at-risk deals" not in response["assistant_message"]
    assert replay["truncated"] is response["truncated"] is True
    assert replay["stop_reason"] == response["stop_reason"] == "max_turns"
    assert response["run_status"] == "failed"
    assert response["events"][-1]["metadata"]["terminal_outcome"] == "incomplete"
    (run,) = await ConversationService.list_runs(response["conversation_id"], limit=None)
    assert run.status == "failed"
    assert run.error_info["terminal_outcome"] == "incomplete"


@pytest.mark.protected_behavior("security-0001")
async def test_a_background_prompt_block_replaces_every_answer_of_a_compare_turn(
    tenant: str,  # noqa: ARG001 - binds the disposable tenant
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a prompt block on a compare turn leaves any variant's unscreened answer on screen."""
    main, _research = await system_agents()
    await assign_agent_guardrail(main.id, PII_GUARDRAIL_ID, settings=None, updated_by="turns-test")
    replacement = (await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))[
        "replacement_message"
    ]
    harness = ChatHarness(monkeypatch, _TurnLLM(), GuardrailModel(block_verdict(PII_GUARDRAIL_ID)))

    conversation_id = await _conversation(harness, main.id)
    await harness.stream(main.id, "Call me on 555-0100.", conversation_id=conversation_id, response_variants=[{}, {}])

    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    answers = {
        part.root_call_id: part.content
        for part in parts
        if part.part_type == "agent_text" and part.parent_call_id is None and not part.extra_metadata.get("ui_hidden")
    }
    assert len(answers) == 2
    assert set(answers.values()) == {replacement}
    (evaluations,) = await run_evaluations(conversation_id)
    assert evaluations["prompt:background"]["status"] == "blocked"
