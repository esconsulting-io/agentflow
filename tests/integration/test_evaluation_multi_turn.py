"""PostgreSQL and Redis coverage for a question a candidate answers over several turns of one conversation."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import re
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.endpoints import evals as evals_endpoint
from framework import conversation_part_store
from framework.conversation_management.conversation_service import ConversationService
from framework.database.base import ConversationPartData
from framework.evals.datasets import QuestionTurn
from framework.evals.judge_input import JUDGE_INSTRUCTIONS
from framework.evaluation_runs.evaluation_run_service import EvaluationRunService
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.integration.test_evaluation_bulk_actions import evaluation_harness
from tests.integration.test_evaluation_run_persistence import _eventually, _SlowProviderLLM

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CANDIDATE = {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}


def _marker(text: str) -> str:
    """The ``<question><turn>`` marker of a scripted question, for example ``A2``, wherever the runtime wraps it."""
    match = re.search(r"\b([A-D][1-3])(?=:)", text)
    assert match is not None, text
    return match.group(1)


class _TurnScriptedProvider(_SlowProviderLLM):
    """The provider boundary behind real dispatch admission, each call settling an exact 0.25 USD receipt.

    A candidate call is labelled by the marker of the conversation's latest user message, so a second turn is
    ``candidate:A2`` although the first turn's message precedes it; ``transcripts`` keeps every candidate call's
    user and assistant messages. A candidate in ``fail_once`` raises once before anything is dispatched. A judge
    call is labelled by the question's first turn, and its verdict fails every turn whose marker is in ``wrong``.
    """

    def __init__(self, markers: tuple[str, ...]) -> None:
        super().__init__(markers)
        self.fail_once: set[str] = set()
        self.wrong: set[str] = set()
        self.transcripts: dict[str, list[tuple[str, str]]] = {}
        self.judge_inputs: dict[str, str] = {}

    def _judge_turns(self, user_text: str) -> list[dict]:
        lines = user_text.split("\n")
        return json.loads(lines[lines.index("## Turns") + 1])

    def _label(self, messages) -> tuple[str, bool]:
        user_text = [str(message.get("content")) for message in messages if message.get("role") == "user"][-1]
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return f"judge:{_marker(self._judge_turns(user_text)[0]['question'])}", False
        return f"candidate:{_marker(user_text)}", False

    def _get_intelligent_response(self, messages, tools):
        label, _ = self._label(messages)
        if label.startswith("judge:"):
            user_text = [str(message.get("content")) for message in messages if message.get("role") == "user"][-1]
            turns = [
                {
                    "turn": turn["turn"],
                    "verdict": "fail" if _marker(turn["question"]) in self.wrong else "pass",
                    "reason": f"Turn {turn['turn']} compared with 42.",
                }
                for turn in self._judge_turns(user_text)
            ]
            verdict = "pass" if all(turn["verdict"] == "pass" for turn in turns) else "fail"
            return json.dumps({"verdict": verdict, "reason": "Compared every turn with 42.", "turns": turns}), None
        return f"42 for {label.removeprefix('candidate:')}", None

    async def create_response(self, messages, model, temperature, stream=True, context=None, **kwargs):
        label, _ = self._label(messages)
        if label in self.fail_once:
            self.fail_once.remove(label)
            self.requests.append(label)
            raise RuntimeError("scripted provider outage before dispatch")
        if label.startswith("candidate:"):
            self.transcripts[label] = [
                (message["role"], str(message.get("content")))
                for message in messages
                if message.get("role") in {"user", "assistant"}
            ]
        else:
            self.judge_inputs[label.removeprefix("judge:")] = [
                str(message.get("content")) for message in messages if message.get("role") == "user"
            ][-1]
        return await super().create_response(
            messages=messages, model=model, temperature=temperature, stream=stream, context=context, **kwargs
        )


@pytest.fixture
async def multi_turn_harness(funded_processing_tenant, monkeypatch):
    provider = _TurnScriptedProvider(("A1", "A2", "B1", "C1", "C2", "C3", "D1", "D2"))
    async for api, database in evaluation_harness(funded_processing_tenant, monkeypatch, provider):
        yield api, provider, database


def _attempt(run: dict, question: int, attempt: int = -1) -> dict:
    return run["questions"][question]["candidate_attempts"][attempt]


def _judged(attempt: dict) -> tuple:
    judge = attempt["judge_attempts"][-1]
    return judge["status"], judge["verdict"], judge["turn_verdicts"]


async def test_a_two_turn_question_runs_both_turns_in_one_conversation_and_passes_only_when_every_turn_passes(
    multi_turn_harness, monkeypatch
) -> None:
    """Fails when a two-turn question is stored or returned without its turns; when its second turn is not sent
    into the conversation the first created, after the first completed, so the candidate does not see its own
    earlier answer; when the judge does not see both turns in order with their own expected and candidate answers
    and the trace's turn boundaries, or records no per-turn verdicts; when the attempt's cost, calls and tokens do
    not sum across its turns; or when the report scores a question whose second turn failed as passed."""
    api, provider, database = multi_turn_harness
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 1)
    created = await api.run([["A1: six times seven?", "A2: and that plus nothing?"], "B1: six times seven?"])
    run_id = created["id"]
    two_turns = [
        QuestionTurn(question=question, expected_answer="42").model_dump()
        for question in ("A1: six times seven?", "A2: and that plus nothing?")
    ]
    stored = await api.client.get(f"/api/v1/evals/question-sets/{api.question_set_ids[-1]}")
    assert [item["turns"] for item in stored.json()["questions"]] == [
        two_turns,
        [QuestionTurn(question="B1: six times seven?", expected_answer="42").model_dump()],
    ]
    assert [question["turns"] for question in created["questions"]] == [
        two_turns,
        [QuestionTurn(question="B1: six times seven?", expected_answer="42").model_dump()],
    ]

    finished = await api.process(run_id)

    assert provider.requests == ["candidate:A1", "candidate:A2", "judge:A1", "candidate:B1", "judge:B1"]
    # The second turn went into the first turn's conversation: the candidate saw its own earlier answer.
    assert [
        (role, _marker(content) if role == "user" else content)
        for role, content in provider.transcripts["candidate:A2"]
    ] == [("user", "A1"), ("assistant", "42 for A1"), ("user", "A2")]
    two_turn_attempt, one_turn_attempt = _attempt(finished, 0), _attempt(finished, 1)
    assert (two_turn_attempt["status"], two_turn_attempt["failed_turn"], two_turn_attempt["candidate_answer"]) == (
        "completed",
        None,
        "42 for A2",
    )
    conversation_id = two_turn_attempt["conversation_id"]
    async with database.async_session_factory() as session:
        user_parts = list(
            await session.execute(
                text(
                    "SELECT id, content FROM conversation_parts WHERE conversation_id = :conversation_id "
                    "AND part_type = 'user' ORDER BY seq"
                ),
                {"conversation_id": conversation_id},
            )
        )
    assert [tuple(row) for row in user_parts] == [
        (f"message_{two_turn_attempt['id']}_turn_1", "A1: six times seven?"),
        (f"message_{two_turn_attempt['id']}_turn_2", "A2: and that plus nothing?"),
    ]
    assert _judged(two_turn_attempt) == (
        "completed",
        {"verdict": "pass", "reason": "Compared every turn with 42.", "method": "model"},
        [
            {"turn": 1, "verdict": "pass", "reason": "Turn 1 compared with 42."},
            {"turn": 2, "verdict": "pass", "reason": "Turn 2 compared with 42."},
        ],
    )
    assert _judged(one_turn_attempt) == (
        "completed",
        {"verdict": "pass", "reason": "Compared every turn with 42.", "method": "model"},
        [{"turn": 1, "verdict": "pass", "reason": "Turn 1 compared with 42."}],
    )
    # The judge saw each turn's own expected and candidate answers, and where each turn's trace begins.
    lines = provider.judge_inputs["A1"].split("\n")
    assert json.loads(lines[lines.index("## Turns") + 1]) == [
        {
            "turn": 1,
            "question": "A1: six times seven?",
            "expected_answer": "42",
            "candidate_answer": "42 for A1",
            "tool_requests": [],
        },
        {
            "turn": 2,
            "question": "A2: and that plus nothing?",
            "expected_answer": "42",
            "candidate_answer": "42 for A2",
            "tool_requests": [],
        },
    ]
    trace_events = json.loads(lines[lines.index("## Candidate trace") + 1])["events"]
    # This provider's usage rows carry no call id, so no agent parts attach to the trace; the turn boundaries do.
    assert [(event["kind"], event["turn"], event["text"]) for event in trace_events] == [
        ("user_message", 1, "A1: six times seven?"),
        ("user_message", 2, "A2: and that plus nothing?"),
    ]
    # Every measure of the attempt spans both turns' calls.
    two_turn_metrics, one_turn_metrics = two_turn_attempt["metrics"], one_turn_attempt["metrics"]
    assert (Decimal(two_turn_metrics["cost"]["value"]), Decimal(one_turn_metrics["cost"]["value"])) == (
        Decimal("0.5"),
        Decimal("0.25"),
    )
    assert (two_turn_metrics["llm_calls"], one_turn_metrics["llm_calls"]) == (2, 1)
    assert two_turn_metrics["tokens"]["total"] == 2 * one_turn_metrics["tokens"]["total"]
    assert (two_turn_metrics["execution_time"]["status"], two_turn_metrics["execution_time"]["covered_attempts"]) == (
        "available",
        1,
    )
    report = (await api.client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
    assert [(candidate["scored_attempts"], candidate["passed_attempts"]) for candidate in report["candidates"]] == [
        (2, 2)
    ]

    # Re-judged with the second turn wrong, the question fails as a whole and is scored as failed.
    provider.wrong = {"A2"}
    rejudge = await api.client.post(
        f"/api/v1/evals/runs/{run_id}/rejudge", headers={"Idempotency-Key": uuid4().hex}, json={}
    )
    assert rejudge.status_code == 202, rejudge.text
    rejudged = await api.process(run_id)
    assert _judged(_attempt(rejudged, 0)) == (
        "completed",
        {"verdict": "fail", "reason": "Compared every turn with 42.", "method": "model"},
        [
            {"turn": 1, "verdict": "pass", "reason": "Turn 1 compared with 42."},
            {"turn": 2, "verdict": "fail", "reason": "Turn 2 compared with 42."},
        ],
    )
    report = (await api.client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
    assert [(candidate["scored_attempts"], candidate["passed_attempts"]) for candidate in report["candidates"]] == [
        (2, 1)
    ]


async def test_a_failing_turn_fails_the_attempt_at_that_turn_and_a_rerun_replays_every_turn(multi_turn_harness) -> None:
    """Fails when a provider failure on the second turn does not fail the attempt at turn 2, when the third turn is
    sent anyway, or when rerunning the failed slot does not answer every turn again in a fresh conversation."""
    api, provider, _database = multi_turn_harness
    provider.fail_once = {"candidate:C2"}
    created = await api.run([["C1: six times seven?", "C2: again?", "C3: once more?"]])
    run_id = created["id"]

    failed = await api.process(run_id)

    attempt = _attempt(failed, 0)
    assert (attempt["status"], attempt["failed_turn"]) == ("failed", 2)
    assert attempt["judge_attempts"][-1]["status"] == "not_run"
    assert provider.requests == ["candidate:C1", "candidate:C2"]

    rerun = await api.client.post(
        f"/api/v1/evals/runs/{run_id}/rerun-failed", headers={"Idempotency-Key": uuid4().hex}, json={}
    )
    assert rerun.status_code == 202, rerun.text
    rerun_done = await api.process(run_id)
    rerun_attempt = _attempt(rerun_done, 0)
    assert (rerun_attempt["attempt_number"], rerun_attempt["status"], rerun_attempt["failed_turn"]) == (
        2,
        "completed",
        None,
    )
    assert rerun_attempt["conversation_id"] != attempt["conversation_id"]
    assert [turn["verdict"] for turn in rerun_attempt["judge_attempts"][-1]["turn_verdicts"]] == ["pass"] * 3
    assert provider.requests[2:] == ["candidate:C1", "candidate:C2", "candidate:C3", "judge:C1"]


async def test_cancelling_a_run_between_turns_sends_no_further_turn(multi_turn_harness, monkeypatch) -> None:
    """Fails when a run cancelled after a question's first turn completed still sends its second turn, or when the
    attempt is not failed at the turn that was never sent."""
    api, provider, _database = multi_turn_harness
    created = await api.run([["D1: six times seven?", "D2: again?"]])
    run_id = created["id"]
    first_turn_answered = asyncio.Event()
    cancel_committed = asyncio.Event()
    run_cancelled = EvaluationRunService.run_cancelled

    async def run_cancelled_after_the_cancel_lands(**kwargs) -> bool:
        if "candidate:D1" in provider.requests:
            first_turn_answered.set()
            await asyncio.wait_for(cancel_committed.wait(), timeout=20)
        return await run_cancelled(**kwargs)

    monkeypatch.setattr(EvaluationRunService, "run_cancelled", run_cancelled_after_the_cancel_lands)
    worker = asyncio.create_task(api.process(run_id))
    await asyncio.wait_for(first_turn_answered.wait(), timeout=20)

    async def first_turn_recorded() -> bool:
        return _attempt(await api.get(run_id), 0)["conversation_id"] is not None

    await _eventually(first_turn_recorded)
    cancelled = await api.client.post(f"/api/v1/evals/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    cancel_committed.set()
    await asyncio.wait_for(worker, timeout=30)

    run = await api.get(run_id)
    attempt = _attempt(run, 0)
    assert run["status"] == "cancelled"
    assert (attempt["status"], attempt["failed_turn"], attempt["error_category"]) == ("failed", 2, "request_cancelled")
    assert "before turn 2" in attempt["error"]
    assert provider.requests == ["candidate:D1"]


async def test_rejudging_an_attempt_recorded_before_turns_finds_its_answer(multi_turn_harness) -> None:
    """Fails when a re-judge of a candidate attempt whose one user message was sent under the message id of the
    time before turns cannot find that turn's answer, or counts the run's own user-role parts (a parent agent's
    message inside a sub-agent scope, a hidden follow-up seed) as turns, so every re-judge of an older run fails."""
    api, provider, database = multi_turn_harness
    created = await api.run(["B1: six times seven?"])
    run_id = created["id"]
    finished = await api.process(run_id)
    attempt = _attempt(finished, 0)
    assert _judged(attempt)[0] == "completed"
    conversation_id = attempt["conversation_id"]
    async with database.async_session_factory() as session:
        root_call_id = await session.scalar(
            text("SELECT root_call_id FROM conversation_runs WHERE conversation_id = :conversation_id"),
            {"conversation_id": conversation_id},
        )
    assert root_call_id
    # Pre-existing business history, not an executing parent or a writer-authority proof.
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=f"inject_{uuid4().hex[:12]}",
            conversation_id=conversation_id,
            seq=await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1),
            part_type="user",
            content="Find the account first.",
            parent_call_id=f"{root_call_id}_records_agent",
            root_call_id=root_call_id,
            extra_metadata={
                "injected": True,
                "message_kind": "parent_agent_message",
                "source": "parent_agent",
                "source_agent_name": "MainAgent",
                "message_mode": "instruction",
                "continue_after_reply": False,
            },
            started_at=utc_now_aware(),
        )
    )
    await ConversationService.add_user_message_part(
        conversation_id=conversation_id,
        content="The draft email was saved; review it.",
        seq=await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1),
        part_id=f"seed_{uuid4().hex[:12]}",
        root_call_id=f"artifact_follow_up_{uuid4().hex[:12]}",
        extra_metadata={
            "ui_hidden": True,
            "trigger_type": "artifact_action_follow_up",
            "trigger_display": "Draft email saved",
        },
    )
    legacy_message_id = f"message_{attempt['id']}"
    async with database.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE conversation_parts SET id = :legacy WHERE id = :current"),
            {"legacy": legacy_message_id, "current": f"message_{attempt['id']}_turn_1"},
        )
        await session.execute(
            text("UPDATE conversation_runs SET message_id = :legacy WHERE message_id = :current"),
            {"legacy": legacy_message_id, "current": f"message_{attempt['id']}_turn_1"},
        )

    rejudge = await api.client.post(
        f"/api/v1/evals/runs/{run_id}/rejudge", headers={"Idempotency-Key": uuid4().hex}, json={}
    )
    assert rejudge.status_code == 202, rejudge.text
    rejudged = await api.process(run_id)

    judge = _attempt(rejudged, 0)["judge_attempts"][-1]
    assert (judge["attempt_number"], judge["status"], judge["error"], judge["turn_verdicts"]) == (
        2,
        "completed",
        None,
        [{"turn": 1, "verdict": "pass", "reason": "Turn 1 compared with 42."}],
    )
    assert provider.requests[-1] == "judge:B1"


async def test_judge_sees_the_original_draft_and_its_revision(multi_turn_harness, monkeypatch):
    api, _, database = multi_turn_harness
    wait = evals_endpoint.await_evaluation_chat_response
    created = await api.run([["A1: draft", "A2: revise"]])
    draft = None

    async def publish_draft(submitted):
        nonlocal draft
        response = await wait(submitted)
        if response["assistant_message"] == "42 for A1":
            draft = await evals_endpoint.ArtifactService.create_artifact(
                conversation_id=response["conversation_id"],
                artifact_type="draft_email",
                content={"subject": "Original"},
                created_by_part_id="draft-creation",
                validate_content=False,
            )
        elif response["assistant_message"] == "42 for A2":
            assert draft is not None
            async with database.async_session_factory() as session, session.begin():
                await session.execute(
                    text("UPDATE artifact_instances SET content = :revision WHERE id = :id"),
                    {"revision": json.dumps({"subject": "Revised"}), "id": draft.id},
                )
        return response

    monkeypatch.setattr(evals_endpoint, "await_evaluation_chat_response", publish_draft)
    finished = await api.process(created["id"])
    judge = _attempt(finished, 0)["judge_attempts"][0]
    assert judge["status"] == "completed"
    part = await ConversationService.get_conversation_part("message_" + judge["id"])
    artifacts = json.loads(part.content.splitlines()[-1])["artifacts"]
    assert {(a.get("turn"), a["content"]["subject"]) for a in artifacts} == {(1, "Original"), (None, "Revised")}
    assert len({a["id"] for a in artifacts}) == 1
