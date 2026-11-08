"""A background proposal can be revised in place and accepted without rerunning the child model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
import re
from typing import Any

import pytest
import pytest_asyncio

from framework.batch.job_store import get_status
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]
NESTED_REVIEW_SYNC_TIMEOUT_SECONDS = 30


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


class ParentReviewScenario:
    def __init__(self) -> None:
        self.child_model_calls = 0
        self.task_id: str | None = None
        self.first_proposal_ready = asyncio.Event()
        self.allow_revision = asyncio.Event()
        self.manager_waiting_for_nested = asyncio.Event()
        self.allow_nested_child_finish = asyncio.Event()
        self.nested_accept_sent = asyncio.Event()
        self.stale_acceptance_sent = False
        self.nested_review_accepted = False
        self.nested_receipt_wait_turn_sent = False
        self.outer_proposal_started = False
        self.outer_proposals: list[str] = []
        self.parent_input_replays: list[str] = []
        self.child_notice_replays: list[str] = []
        self.proposal_replays: list[str] = []

    async def __call__(self, call: ProviderCall) -> Any:
        if call.agent == "DefaultSubAgent":
            await asyncio.wait_for(self.allow_nested_child_finish.wait(), NESTED_REVIEW_SYNC_TIMEOUT_SECONDS)
            return ["NESTED-FINDING"]

        if call.agent == "ResearchAgent":
            self.child_model_calls += 1
            nested_proposals = re.findall(
                r"(?:exact completion proposal|Completion proposal) ([^\s;]+)", call.last_user_text()
            )
            if nested_proposals and not self.nested_review_accepted:
                task_matches = re.findall(r'task_id="([^\"]+)"', call.all_text())
                assert task_matches
                self.nested_review_accepted = True
                self.nested_accept_sent.set()
                return [
                    ToolUse(
                        "message_sub_agent",
                        {
                            "task_id": task_matches[-1],
                            "completion_review": {
                                "proposal_part_id": nested_proposals[-1],
                                "disposition": "accept",
                            },
                        },
                    )
                ]
            if self.child_model_calls == 1:
                return [
                    ToolUse(
                        "DefaultSubAgent",
                        {
                            "message": "Find one relevant detail.",
                            "blocking": False,
                            "completion_mode": "parent_review",
                        },
                    )
                ]
            if not self.nested_review_accepted:
                self.manager_waiting_for_nested.set()
                return ["Waiting for the nested result."]
            if not self.nested_receipt_wait_turn_sent:
                self.nested_receipt_wait_turn_sent = True
                return ["Waiting for the nested completion receipt."]
            if not self.outer_proposal_started:
                assert 'background_result tool_name="DefaultSubAgent"' in call.all_text()
                self.outer_proposal_started = True
                self.outer_proposals.append("ORIGINAL-PROPOSAL")
                return ["ORIGINAL-PROPOSAL"]
            if "Add the missing comparison." in call.last_user_text():
                assert "Add the missing comparison." in call.last_user_text()
                self.outer_proposals.append("REVISED-PROPOSAL")
                return ["REVISED-PROPOSAL"]
            raise AssertionError("Accepted proposal must finish without another child model call")

        results = call.last_tool_results()
        if "START-PARENT-REVIEW" in call.last_user_text() and not results:
            return [
                ToolUse(
                    "ResearchAgent",
                    {
                        "message": "Compare the two options.",
                        "blocking": False,
                        "completion_mode": "parent_review",
                    },
                )
            ]

        proposal_ids = re.findall(r"exact completion proposal ([^\s;]+)", call.all_text())
        current_proposal_id = proposal_ids[-1] if proposal_ids else None
        if current_proposal_id is not None and self.stale_acceptance_sent and "message_sub_agent" in results:
            task_match = re.search(r'task_id="([^\"]+)"', call.all_text())
            assert task_match is not None
            self.task_id = task_match.group(1)
            return [
                ToolUse(
                    "message_sub_agent",
                    {
                        "task_id": self.task_id,
                        "completion_review": {
                            "proposal_part_id": current_proposal_id,
                            "disposition": "accept",
                        },
                    },
                )
            ]
        if current_proposal_id is not None and "REVISED-PROPOSAL" in call.last_user_text():
            task_match = re.search(r'task_id="([^\"]+)"', call.all_text())
            assert task_match is not None
            self.task_id = task_match.group(1)
            if not self.stale_acceptance_sent and not results:
                self.stale_acceptance_sent = True
                return [
                    ToolUse(
                        "message_sub_agent",
                        {
                            "task_id": self.task_id,
                            "completion_review": {
                                "proposal_part_id": f"{current_proposal_id}-stale",
                                "disposition": "accept",
                            },
                        },
                    )
                ]

        if current_proposal_id is not None and "ORIGINAL-PROPOSAL" in call.last_user_text() and not results:
            task_match = re.search(r'task_id="([^\"]+)"', call.all_text())
            assert task_match is not None
            self.task_id = task_match.group(1)
            self.first_proposal_ready.set()
            await asyncio.wait_for(self.allow_revision.wait(), SETTLE_TIMEOUT_SECONDS)
            return [
                ToolUse(
                    "message_sub_agent",
                    {
                        "task_id": self.task_id,
                        "message": "Add the missing comparison.",
                        "completion_review": {
                            "proposal_part_id": current_proposal_id,
                            "disposition": "revise",
                        },
                    },
                )
            ]

        return ["The proposal was handled."]


async def test_parent_review_revises_same_task_and_accepts_without_another_child_model_call(
    children, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if repeated review writes duplicate parts/proposals or revise/accept reruns the wrong work."""
    from framework.services import outbox_service
    from framework.services.outbox_handlers import HANDLER_TRIGGER_CHILD_MESSAGE_WAKE

    real_enqueue = outbox_service.enqueue_outbox_in_session
    queued_payloads: list[dict[str, Any]] = []

    async def capture_child_wake_payload(session, handler_name: str, payload: dict[str, Any]) -> str:
        if handler_name == HANDLER_TRIGGER_CHILD_MESSAGE_WAKE:
            queued_payloads.append(payload.copy())
        return await real_enqueue(session, handler_name, payload)

    monkeypatch.setattr(outbox_service, "enqueue_outbox_in_session", capture_child_wake_payload)
    scenario = ParentReviewScenario()
    harness: BackgroundChildren = await children(scenario)
    try:
        from framework.batch import completion_review, completion_review_runtime
        from tools.internal import background_sub_agents

        record_parent_input = completion_review.record_review_input_in_session
        record_child_notice = completion_review.record_child_review_input_in_session
        publish_proposal = completion_review_runtime.publish_proposal
        initial_parent_review_deadline: datetime | None = None
        initial_parent_execution_deadline: datetime | None = None
        original_parent_proposal: Any | None = None
        revised_proposal_at: datetime | None = None
        revised_parent_review_deadline: datetime | None = None
        parent_input_recorded = asyncio.Event()
        parent_input_states: tuple[Any, Any] | None = None
        late_revision_rejected = False
        stale_republication_rejected = False

        async def replay_parent_input(session, job_id, *, caller, part, now):
            nonlocal parent_input_states
            assert initial_parent_review_deadline is not None
            input_at = initial_parent_review_deadline - timedelta(seconds=1)
            first = await record_parent_input(session, job_id, caller=caller, part=part, now=input_at)
            replay = await record_parent_input(session, job_id, caller=caller, part=part, now=input_at)
            parent_input_states = (first, replay)
            scenario.parent_input_replays.append(part.id)
            parent_input_recorded.set()
            return first

        async def replay_child_notice(session, job_id, *, child_job_id, part, now):
            first = await record_child_notice(session, job_id, child_job_id=child_job_id, part=part, now=now)
            replay = await record_child_notice(session, job_id, child_job_id=child_job_id, part=part, now=now)
            assert replay == first
            scenario.child_notice_replays.append(part.id)
            return first

        async def replay_proposal(ownership, *, part, consumed_revision, now):
            nonlocal initial_parent_review_deadline
            nonlocal initial_parent_execution_deadline
            nonlocal original_parent_proposal
            nonlocal revised_proposal_at
            nonlocal revised_parent_review_deadline
            nonlocal stale_republication_rejected
            if part.content == "REVISED-PROPOSAL":
                assert initial_parent_review_deadline is not None
                assert initial_parent_execution_deadline is not None
                assert original_parent_proposal is not None
                revised_proposal_at = initial_parent_execution_deadline - timedelta(seconds=1)
                assert revised_proposal_at > initial_parent_review_deadline
                with pytest.raises(completion_review.CompletionReviewError, match="earlier completion proposal"):
                    await publish_proposal(
                        ownership,
                        part=original_parent_proposal,
                        consumed_revision=consumed_revision,
                        now=revised_proposal_at,
                    )
                stale_republication_rejected = True
                first = await publish_proposal(
                    ownership, part=part, consumed_revision=consumed_revision, now=revised_proposal_at
                )
                replay = await publish_proposal(
                    ownership, part=part, consumed_revision=consumed_revision, now=revised_proposal_at
                )
                revised_parent_review_deadline = first.review_deadline
                assert revised_parent_review_deadline == min(
                    revised_proposal_at + timedelta(seconds=completion_review.REVIEW_TIMEOUT_SECONDS),
                    first.execution_deadline,
                )
            else:
                first = await publish_proposal(ownership, part=part, consumed_revision=consumed_revision, now=now)
                replay = await publish_proposal(ownership, part=part, consumed_revision=consumed_revision, now=now)
                if part.content == "ORIGINAL-PROPOSAL":
                    initial_parent_review_deadline = first.review_deadline
                    initial_parent_execution_deadline = first.execution_deadline
                    original_parent_proposal = part
            assert replay == first
            scenario.proposal_replays.append(part.id)
            return first

        monkeypatch.setattr(completion_review, "record_review_input_in_session", replay_parent_input)
        monkeypatch.setattr(background_sub_agents, "record_review_input_in_session", replay_parent_input)
        monkeypatch.setattr(completion_review, "record_child_review_input_in_session", replay_child_notice)
        monkeypatch.setattr(completion_review_runtime, "publish_proposal", replay_proposal)
        decide_review = background_sub_agents.decide_review_in_session

        async def decide_at_revision_boundary(session, job_id, *, caller, decision, decision_part_id, correction, now):
            nonlocal late_revision_rejected
            if initial_parent_review_deadline is None:
                decision_at = now
            elif decision.disposition == "revise":
                with pytest.raises(completion_review.CompletionReviewTimeoutError):
                    await decide_review(
                        session,
                        job_id,
                        caller=caller,
                        decision=decision,
                        decision_part_id=decision_part_id,
                        correction=correction,
                        now=initial_parent_review_deadline,
                    )
                late_revision_rejected = True
                decision_at = initial_parent_review_deadline - timedelta(seconds=1)
            else:
                assert revised_proposal_at is not None
                decision_at = revised_proposal_at + timedelta(milliseconds=500)
            return await decide_review(
                session,
                job_id,
                caller=caller,
                decision=decision,
                decision_part_id=decision_part_id,
                correction=correction,
                now=decision_at,
            )

        monkeypatch.setattr(background_sub_agents, "decide_review_in_session", decide_at_revision_boundary)

        await harness.root_turn("START-PARENT-REVIEW")
        await asyncio.wait_for(scenario.manager_waiting_for_nested.wait(), NESTED_REVIEW_SYNC_TIMEOUT_SECONDS)
        (task_id,) = await harness.background_task_ids("ResearchAgent")
        (nested_task_id,) = await harness.background_task_ids("DefaultSubAgent")
        scenario.allow_nested_child_finish.set()
        await asyncio.wait_for(scenario.nested_accept_sent.wait(), NESTED_REVIEW_SYNC_TIMEOUT_SECONDS)
        await harness.wait_for_status(nested_task_id, {"completed"})
        await asyncio.wait_for(scenario.first_proposal_ready.wait(), SETTLE_TIMEOUT_SECONDS)

        first_job = await get_status(task_id)
        assert first_job is not None
        first_review = first_job["metadata"]["completion_review"]
        first_checkpoint = first_job["metadata"]["config"]["native_continuation"]["turn_budget_checkpoint"]
        assert first_review["phase"] == "awaiting_review"
        assert first_review["proposal_revision"] == first_review["input_revision"]
        assert first_checkpoint["turn"] == scenario.child_model_calls
        wake_payload = next(
            payload
            for payload in queued_payloads
            if payload.get("completion_review", {}).get("proposal_part_id") == first_review["proposal_part_id"]
        )
        assert "runtime_scope_snapshot" in wake_payload
        assert wake_payload["runtime_scope_snapshot"] == first_job["metadata"]["runtime_scope_snapshot"]

        scenario.allow_revision.set()
        await asyncio.wait_for(parent_input_recorded.wait(), SETTLE_TIMEOUT_SECONDS)
        assert parent_input_states is not None
        first_input_state, replayed_input_state = parent_input_states
        assert replayed_input_state == first_input_state
        assert first_input_state.phase == "revision_pending"
        assert first_input_state.review_deadline is None
        await harness.wait_for_status(task_id, {"completed"})

        final_job = await get_status(task_id)
        assert final_job is not None
        final_review = final_job["metadata"]["completion_review"]
        final_checkpoint = final_job["metadata"]["config"]["native_continuation"]["turn_budget_checkpoint"]
        assert final_review["phase"] == "accepted"
        assert final_review["execution_deadline"] == first_review["execution_deadline"]
        assert final_review["input_revision"] == first_review["input_revision"] + 1
        assert final_review["proposal_revision"] == final_review["input_revision"]
        assert initial_parent_review_deadline is not None
        assert initial_parent_execution_deadline is not None
        assert revised_parent_review_deadline is not None
        assert late_revision_rejected
        assert stale_republication_rejected
        assert revised_parent_review_deadline == initial_parent_execution_deadline
        assert revised_parent_review_deadline > initial_parent_review_deadline
        assert datetime.fromisoformat(final_review["review_deadline"]) == revised_parent_review_deadline
        assert final_checkpoint["turn"] == first_checkpoint["turn"] + 1
        assert len(scenario.parent_input_replays) == 1
        assert len(scenario.child_notice_replays) == 2
        assert len(scenario.proposal_replays) == 3

        call_id = await harness.call_id_of(task_id)
        parts = await harness.parts()
        proposals = [
            part for part in parts if part.call_id == call_id and part.extra_metadata.get("completion_proposal")
        ]
        all_proposals = [part for part in parts if part.extra_metadata.get("completion_proposal")]
        corrections = [
            part
            for part in parts
            if part.parent_call_id == call_id
            and part.part_type == "user"
            and part.content == "Add the missing comparison."
        ]
        assert [part.content for part in proposals] == ["ORIGINAL-PROPOSAL", "REVISED-PROPOSAL"]
        assert len(corrections) == 1
        assert len({part.id for part in proposals}) == 2
        assert len(all_proposals) == 3
        assert set(scenario.proposal_replays) == {part.id for part in all_proposals}
        child_notices = [part for part in parts if part.id in scenario.child_notice_replays]
        typed_child_notices = [part for part in child_notices if part.extra_metadata.get("completion_review")]
        assert len(child_notices) == len(scenario.child_notice_replays) == 2
        assert len({part.id for part in child_notices}) == 2
        assert len(typed_child_notices) == 1
        assert scenario.parent_input_replays == [corrections[0].id]
        assert final_review["proposal_part_id"] == proposals[-1].id
        assert set(scenario.child_notice_replays) == {part.id for part in child_notices}
        assert typed_child_notices[0].id in scenario.child_notice_replays
        assert scenario.outer_proposals == ["ORIGINAL-PROPOSAL", "REVISED-PROPOSAL"]
        assert scenario.child_model_calls == 6
        assert len([call for call in harness.provider.calls if call.agent == "DefaultSubAgent"]) == 1
        assert scenario.stale_acceptance_sent
        harness.assert_clean()
    finally:
        scenario.allow_revision.set()
