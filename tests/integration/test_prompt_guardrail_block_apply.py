"""Applying a background prompt block to the answers of its turn, over the session PostgreSQL tenant.

The answers in flight are real registrations in the cancellation registry; the conversation rows, the settlement
record, the conversation versions and ``GET /conversations/{id}/messages`` are real. Only the guardrail model call is
scripted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
import json
import time
from typing import Any
import uuid

import pytest
from sqlalchemy import text

from framework.cancellation import cancelled_outcome, deregister_call, register_call
from framework.database.connection import get_database
from framework.guardrails import llm_evaluator, prompt_block, settlement
from framework.guardrails.catalog import assign_agent_guardrail
from framework.guardrails.constants import PII_GUARDRAIL_ID, GuardrailEvaluationStatus
from framework.guardrails.execution import (
    GuardrailEvaluation,
    GuardrailExecutionPlan,
    record_guardrail_run_evaluation,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.llm_evaluator import GuardrailModelResponse
from framework.guardrails.prompt_block import PromptGuardrailJob
from framework.guardrails.settlement import PROMPT_BACKGROUND_EVALUATION_KEY, claim_block_application
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import TERMINAL_OUTCOME_BLOCKED
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.guardrail_conversations import (
    bound_session_tenant,
    conversation_messages,
    conversation_versions,
    persist_answer_parts,
    persist_user_message,
    root_answer_rows,
)
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.fixture
async def session_tenant() -> AsyncIterator[str]:
    async with bound_session_tenant() as name:
        yield name


_OWNER = canonical_test_user_id("prompt-guardrail-block-apply-owner")
_VERDICT = {
    "state": 1,
    "label": "PII",
    "evidence": "A personal phone number.",
    "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
}
_PROMPT = "Call me on 555-0100."


async def _block_verdict(**_kwargs: Any) -> GuardrailModelResponse:
    return GuardrailModelResponse(content=json.dumps(_VERDICT), finish_reason="stop")


class _AnswerInFlight:
    """A registered root answer that keeps running for ``settles_after`` seconds once it is cancelled."""

    def __init__(self, root_call_id: str, tenant: str, *, settles_after: float | None) -> None:
        self.root_call_id = root_call_id
        self.tenant = tenant
        self.settles_after = settles_after
        self.cancelled_as: str | None = None
        self.release = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        token = await register_call(self.root_call_id, tenant=self.tenant, user_id=_OWNER)

        async def run() -> None:
            try:
                waits = {asyncio.create_task(token.wait()), asyncio.create_task(self.release.wait())}
                _done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                for wait in pending:
                    wait.cancel()
                if not token.is_set():
                    return
                self.cancelled_as = cancelled_outcome(token)
                if self.settles_after is None:
                    await self.release.wait()
                else:
                    await asyncio.sleep(self.settles_after)
            finally:
                await deregister_call(self.root_call_id)

        self._task = asyncio.create_task(run())

    async def finish(self) -> None:
        self.release.set()
        assert self._task is not None
        await self._task


class _Turn:
    """An agent holding the PII background guardrail, a conversation and the user message being judged."""

    def __init__(self, tenant: str, agent_id: str, plan: GuardrailExecutionPlan, conversation_id: str) -> None:
        self.tenant = tenant
        self.agent_id = agent_id
        self.plan = plan
        self.conversation_id = conversation_id

    @classmethod
    async def create(cls, tenant: str) -> _Turn:
        db = await get_database()
        agent = await db.upsert_agent({"name": f"Prompt Block Apply {uuid.uuid4().hex}"})
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="block-apply-test")
        plan = await resolve_guardrail_execution_plan(agent.id)
        conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, agent_id=agent.id)
        return cls(tenant, agent.id, plan, conversation.id)

    async def job(self, message_id: str, seq: int, *, variants: tuple[tuple[str, int], ...] = ()) -> PromptGuardrailJob:
        root_call_id = f"call_{uuid.uuid4().hex[:12]}"
        run = await ConversationService.create_run(
            conversation_id=self.conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=_OWNER,
            status="completed",
        )
        return PromptGuardrailJob(
            tenant=self.tenant,
            user_id=_OWNER,
            agent_id=self.agent_id,
            conversation_id=self.conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            run_id=run.id,
            user_text=_PROMPT,
            target_user_seq=seq,
            target_assistant_seq=seq + 1,
            dialogue=(),
            variant_targets=variants,
        )

    async def settle(self, job: PromptGuardrailJob) -> dict[str, Any]:
        await prompt_block._run_prompt_guardrails(job, execution_plan=self.plan)
        run = await ConversationService.get_run(job.run_id or "")
        assert run is not None
        return run.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]

    async def claim(self, job: PromptGuardrailJob, evaluation: GuardrailEvaluation) -> None:
        await record_guardrail_run_evaluation(
            job.run_id,
            self.plan.prompt_background,
            stage="prompt",
            execution_mode="background",
            started_at=time.perf_counter(),
            evaluation=evaluation,
            status=GuardrailEvaluationStatus.BLOCK_PENDING,
        )
        assert await claim_block_application(job.run_id) is True


def _blocked_evaluation(replacement_message: str) -> GuardrailEvaluation:
    return GuardrailEvaluation(
        passed=False,
        state=1,
        label="PII",
        evidence=_VERDICT["evidence"],
        triggered_guardrail_ids=(PII_GUARDRAIL_ID,),
        feedback=(_VERDICT["evidence"],),
        replacement_message=replacement_message,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault_table", ["conversation_runs", "conversations"])
async def test_guardrail_replacement_and_applied_status_commit_together(
    session_tenant: str, monkeypatch: pytest.MonkeyPatch, fault_table: str
) -> None:
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    turn = await _Turn.create(session_tenant)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    job = await turn.job(message_id, seq)
    (segment,) = await persist_answer_parts(turn.conversation_id, job.root_call_id, [(seq + 1, "Original answer")])
    versions = await conversation_versions(turn.conversation_id)
    fault = f"guardrail_commit_fault_{uuid.uuid4().hex}"
    condition = (
        "NEW.extra_metadata #>> '{guardrails,evaluations,prompt:background,status}' = 'blocked'"
        if fault_table == "conversation_runs"
        else "NEW.replay_version > OLD.replay_version"
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text(
                f"CREATE FUNCTION {fault}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                f"IF {condition} THEN RAISE EXCEPTION 'Guardrail commit fault'; END IF; RETURN NEW; END $$"
            )
        )
        await session.execute(
            text(f"CREATE TRIGGER {fault} BEFORE UPDATE ON {fault_table} FOR EACH ROW EXECUTE FUNCTION {fault}()")
        )
    try:
        (result,) = await asyncio.gather(turn.settle(job), return_exceptions=True)
        (row,) = await root_answer_rows(turn.conversation_id, job.root_call_id)
        assert (row.id, row.content) == (segment, "Original answer")
        assert await conversation_versions(turn.conversation_id) == versions
        assert isinstance(result, dict)
        assert result["status"] == GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED
        assert "Guardrail commit fault" in result["error_message"]
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text(f"DROP TRIGGER {fault} ON {fault_table}"))
            await session.execute(text(f"DROP FUNCTION {fault}()"))


@pytest.mark.asyncio
async def test_recovered_guardrail_worker_cannot_later_replace_the_answer(
    session_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    turn = await _Turn.create(session_tenant)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    job = await turn.job(message_id, seq)
    (segment,) = await persist_answer_parts(turn.conversation_id, job.root_call_id, [(seq + 1, "Original answer")])
    reached_replace = asyncio.Event()
    allow_replace = asyncio.Event()
    replace = prompt_block._replace_or_insert_blocked_assistant_part

    async def delayed_replace(*args, **kwargs):
        reached_replace.set()
        await allow_replace.wait()
        return await replace(*args, **kwargs)

    monkeypatch.setattr(prompt_block, "_replace_or_insert_blocked_assistant_part", delayed_replace)
    worker = asyncio.create_task(turn.settle(job))
    try:
        await asyncio.wait_for(reached_replace.wait(), timeout=10)
        snapshot = await ConversationService.get_run(job.run_id or "")
        assert snapshot is not None
        assert snapshot.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY]["status"] == (
            GuardrailEvaluationStatus.BLOCK_APPLYING
        )
        future = utc_now_naive() + settlement.STALE_SETTLEMENT_AFTER + timedelta(minutes=1)
        with monkeypatch.context() as clock:
            clock.setattr(settlement, "utc_now_naive", lambda: future)
            assert await settlement.recover_stale_settlements([snapshot]) is True
        versions = await conversation_versions(turn.conversation_id)
        allow_replace.set()
        record = await asyncio.wait_for(worker, timeout=10)
        assert record["status"] == GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED
        (row,) = await root_answer_rows(turn.conversation_id, job.root_call_id)
        assert (row.id, row.content) == (segment, "Original answer")
        assert await conversation_versions(turn.conversation_id) == versions
    finally:
        allow_replace.set()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_block_stops_every_answer_of_the_turn_as_blocked_and_replaces_each_once_settled(
    session_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block leaves a compare variant on screen, stops an answer as user-stopped, replaces an answer that
    is still running, hides the wrong segment or leaves a second visible one, or does not version the conversation."""
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    turn = await _Turn.create(session_tenant)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    variant_root = f"call_{uuid.uuid4().hex[:12]}__v1"
    variant_seq = seq + 100
    job = await turn.job(message_id, seq, variants=((variant_root, variant_seq),))
    first_segment, second_segment = await persist_answer_parts(
        turn.conversation_id, job.root_call_id, [(seq + 1, "Sure, I will call"), (seq + 2, " 555-0100 now.")]
    )
    (variant_segment,) = await persist_answer_parts(
        turn.conversation_id, variant_root, [(variant_seq, "Calling 555-0100.")]
    )
    # The primary stops at once; the variant outlives one settle window, so the block must wait for it.
    primary = _AnswerInFlight(job.root_call_id, session_tenant, settles_after=0)
    variant = _AnswerInFlight(variant_root, session_tenant, settles_after=1.3)
    await primary.start()
    await variant.start()
    versions_before = await conversation_versions(turn.conversation_id)
    replacement = turn.plan.prompt_background[0].replacement_message

    started = time.monotonic()
    record = await turn.settle(job)
    await primary.finish()
    await variant.finish()

    assert time.monotonic() - started >= 1.3
    assert (primary.cancelled_as, variant.cancelled_as) == (TERMINAL_OUTCOME_BLOCKED, TERMINAL_OUTCOME_BLOCKED)
    assert record["status"] == GuardrailEvaluationStatus.BLOCKED
    # The claim was renewed while the variant was still running.
    assert record["apply_started_at"] < record["apply_heartbeat_at"]

    primary_rows = {row.id: row for row in await root_answer_rows(turn.conversation_id, job.root_call_id)}
    assert set(primary_rows) == {first_segment, second_segment}
    shown, hidden = primary_rows[first_segment], primary_rows[second_segment]
    assert (shown.content, shown.status) == (replacement, "completed")
    assert shown.extra_metadata["guardrail_block"] is True
    assert shown.extra_metadata["guardrail_triggered_ids"] == [PII_GUARDRAIL_ID]
    assert shown.extra_metadata["guardrail_label"] == "PII"
    assert shown.extra_metadata["guardrail_evidence"] == _VERDICT["evidence"]
    assert hidden.status == "completed"
    assert hidden.extra_metadata["ui_hidden"] is True
    assert hidden.extra_metadata["guardrail_replaced_by"] == first_segment
    assert (hidden.extra_metadata["stream_state"], hidden.extra_metadata["partial"]) == ("completed", False)
    (variant_row,) = await root_answer_rows(turn.conversation_id, variant_root)
    assert (variant_row.id, variant_row.content) == (variant_segment, replacement)
    assert variant_row.extra_metadata["guardrail_block"] is True
    replay_before, structural_before = versions_before
    assert await conversation_versions(turn.conversation_id) == (replay_before + 1, structural_before + 1)

    messages = await conversation_messages(session_tenant, _OWNER, turn.conversation_id)
    assert second_segment not in {message["id"] for message in messages}
    (shown_message,) = [message for message in messages if message["id"] == first_segment]
    assert shown_message["content"] == replacement
    assert shown_message["guardrails"]["source"] == "assistant_replacement"
    assert shown_message["guardrails"]["status"] == GuardrailEvaluationStatus.BLOCKED


@pytest.mark.asyncio
async def test_a_newer_message_while_the_answer_winds_down_supersedes_the_block(
    session_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block keeps waiting for, or replaces, an answer whose user already sent a newer message."""
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    turn = await _Turn.create(session_tenant)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    job = await turn.job(message_id, seq)
    (segment,) = await persist_answer_parts(turn.conversation_id, job.root_call_id, [(seq + 1, "Calling now.")])
    answer = _AnswerInFlight(job.root_call_id, session_tenant, settles_after=None)
    await answer.start()

    settling = asyncio.create_task(turn.settle(job))
    while answer.cancelled_as is None:
        await asyncio.sleep(0.01)
    await persist_user_message(turn.conversation_id, "Never mind.")
    record = await asyncio.wait_for(settling, timeout=5)
    await answer.finish()

    assert answer.cancelled_as == TERMINAL_OUTCOME_BLOCKED
    assert record["status"] == GuardrailEvaluationStatus.SUPERSEDED
    (row,) = await root_answer_rows(turn.conversation_id, job.root_call_id)
    assert (row.id, row.content) == (segment, "Calling now.")
    assert "guardrail_block" not in row.extra_metadata


@pytest.mark.asyncio
async def test_a_block_another_worker_claimed_neither_stops_nor_replaces_the_answer(session_tenant: str) -> None:
    """Fails when a worker that lost the settlement claim still cancels or rewrites the answer."""
    turn = await _Turn.create(session_tenant)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    job = await turn.job(message_id, seq)
    (segment,) = await persist_answer_parts(turn.conversation_id, job.root_call_id, [(seq + 1, "Calling now.")])
    replacement = turn.plan.prompt_background[0].replacement_message
    evaluation = _blocked_evaluation(replacement)
    await record_guardrail_run_evaluation(
        job.run_id,
        turn.plan.prompt_background,
        stage="prompt",
        execution_mode="background",
        started_at=time.perf_counter(),
        evaluation=evaluation,
        status=GuardrailEvaluationStatus.BLOCK_PENDING,
    )
    assert await claim_block_application(job.run_id) is True
    answer = _AnswerInFlight(job.root_call_id, session_tenant, settles_after=0)
    await answer.start()

    outcome = await prompt_block.apply_prompt_guardrail_block(job, evaluation)
    await answer.finish()

    assert outcome is GuardrailEvaluationStatus.SUPERSEDED
    assert answer.cancelled_as is None
    (row,) = await root_answer_rows(turn.conversation_id, job.root_call_id)
    assert (row.id, row.content) == (segment, "Calling now.")


@pytest.mark.asyncio
async def test_a_block_with_no_answer_written_inserts_the_replacement_at_the_first_free_slot(
    session_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block on a turn whose answer never persisted shows nothing, or writes over another row's seq."""
    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", _block_verdict)
    turn = await _Turn.create(session_tenant)
    replacement = turn.plan.prompt_background[0].replacement_message

    free_id, free_seq = await persist_user_message(turn.conversation_id, _PROMPT)
    free_job = await turn.job(free_id, free_seq)
    assert (await turn.settle(free_job))["status"] == GuardrailEvaluationStatus.BLOCKED
    (inserted,) = await root_answer_rows(turn.conversation_id, free_job.root_call_id)
    assert (inserted.seq, inserted.content, inserted.status) == (free_seq + 1, replacement, "completed")
    assert inserted.extra_metadata["guardrail_block"] is True

    occupied_id, occupied_seq = await persist_user_message(turn.conversation_id, _PROMPT)
    occupied_job = await turn.job(occupied_id, occupied_seq)
    # A delegated child already streamed into the reserved slot and beyond it.
    await persist_answer_parts(
        turn.conversation_id,
        f"call_child_{uuid.uuid4().hex[:8]}",
        [(occupied_seq + 1, "child"), (occupied_seq + 4, "child")],
        parent_call_id=occupied_job.root_call_id,
    )
    assert (await turn.settle(occupied_job))["status"] == GuardrailEvaluationStatus.BLOCKED
    (inserted,) = await root_answer_rows(turn.conversation_id, occupied_job.root_call_id)
    assert (inserted.seq, inserted.content) == (occupied_seq + 5, replacement)


@pytest.mark.asyncio
async def test_the_locked_replacement_rechecks_the_latest_message_and_a_repeat_keeps_one_visible_answer(
    session_tenant: str,
) -> None:
    """Fails when the replacement transaction rewrites an answer after a newer user message committed, or a repeated
    replacement for the same turn adds a second visible answer."""
    turn = await _Turn.create(session_tenant)
    replacement = turn.plan.prompt_background[0].replacement_message
    evaluation = _blocked_evaluation(replacement)
    message_id, seq = await persist_user_message(turn.conversation_id, _PROMPT)
    job = await turn.job(message_id, seq)
    first, second = await persist_answer_parts(
        turn.conversation_id, job.root_call_id, [(seq + 1, "Calling"), (seq + 2, " now.")]
    )

    versions = await conversation_versions(turn.conversation_id)
    assert await prompt_block._replace_or_insert_blocked_assistant_part(job, evaluation, replacement) is False
    assert [row.content for row in await root_answer_rows(turn.conversation_id, job.root_call_id)] == [
        "Calling",
        " now.",
    ]
    assert await conversation_versions(turn.conversation_id) == versions
    await turn.claim(job, evaluation)
    assert await prompt_block._replace_or_insert_blocked_assistant_part(job, evaluation, replacement) is True
    versions = await conversation_versions(turn.conversation_id)
    assert await prompt_block._replace_or_insert_blocked_assistant_part(job, evaluation, replacement) is False
    rows = await root_answer_rows(turn.conversation_id, job.root_call_id)
    assert [row.id for row in rows] == [first, second]
    assert [row.id for row in rows if not row.extra_metadata.get("ui_hidden")] == [first]
    assert rows[0].content == replacement
    assert await conversation_versions(turn.conversation_id) == versions

    stale_id, stale_seq = await persist_user_message(turn.conversation_id, _PROMPT)
    stale_job = await turn.job(stale_id, stale_seq)
    (stale_segment,) = await persist_answer_parts(
        turn.conversation_id, stale_job.root_call_id, [(stale_seq + 1, "Calling now.")]
    )
    await turn.claim(stale_job, evaluation)
    await persist_user_message(turn.conversation_id, "Never mind.")
    versions = await conversation_versions(turn.conversation_id)

    assert await prompt_block._replace_or_insert_blocked_assistant_part(stale_job, evaluation, replacement) is False
    (row,) = await root_answer_rows(turn.conversation_id, stale_job.root_call_id)
    assert (row.id, row.content) == (stale_segment, "Calling now.")
    assert await conversation_versions(turn.conversation_id) == versions
