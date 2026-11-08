"""A background proposal can be revised in place and accepted without rerunning the child model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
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
        self.stale_acceptance_sent = False

    async def __call__(self, call: ProviderCall) -> Any:
        if call.agent == "ResearchAgent":
            self.child_model_calls += 1
            if self.child_model_calls == 1:
                return ["ORIGINAL-PROPOSAL"]
            if self.child_model_calls == 2:
                assert "Add the missing comparison." in call.last_user_text()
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


async def test_parent_review_revises_same_task_and_accepts_without_another_child_model_call(children) -> None:
    """Fails if revise resets the budget/task, stale acceptance succeeds, or accept calls the child model again."""
    scenario = ParentReviewScenario()
    harness: BackgroundChildren = await children(scenario)
    try:
        await harness.root_turn("START-PARENT-REVIEW")
        (task_id,) = await harness.background_task_ids("ResearchAgent")
        await asyncio.wait_for(scenario.first_proposal_ready.wait(), SETTLE_TIMEOUT_SECONDS)

        first_job = await get_status(task_id)
        assert first_job is not None
        first_review = first_job["metadata"]["completion_review"]
        first_checkpoint = first_job["metadata"]["config"]["native_continuation"]["turn_budget_checkpoint"]
        assert first_review["phase"] == "awaiting_review"
        assert first_review["proposal_revision"] == 0
        assert first_checkpoint["turn"] == 1

        scenario.allow_revision.set()
        await harness.wait_for_status(task_id, {"completed"})

        final_job = await get_status(task_id)
        assert final_job is not None
        final_review = final_job["metadata"]["completion_review"]
        final_checkpoint = final_job["metadata"]["config"]["native_continuation"]["turn_budget_checkpoint"]
        assert final_review["phase"] == "accepted"
        assert final_review["execution_deadline"] == first_review["execution_deadline"]
        assert final_review["input_revision"] == 1
        assert final_review["proposal_revision"] == 1
        assert final_checkpoint["turn"] == 2

        call_id = await harness.call_id_of(task_id)
        parts = await harness.parts()
        proposals = [
            part for part in parts if part.call_id == call_id and part.extra_metadata.get("completion_proposal")
        ]
        corrections = [
            part
            for part in parts
            if part.parent_call_id == call_id
            and part.part_type == "user"
            and part.content == "Add the missing comparison."
        ]
        assert [part.content for part in proposals] == ["ORIGINAL-PROPOSAL", "REVISED-PROPOSAL"]
        assert len(corrections) == 1
        assert final_review["proposal_part_id"] == proposals[-1].id
        assert scenario.child_model_calls == 2
        assert scenario.stale_acceptance_sent
        harness.assert_clean()
    finally:
        scenario.allow_revision.set()
