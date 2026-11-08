from __future__ import annotations

import pytest

from framework.budget.providers import tenant_budget_context
from framework.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from framework.services import background_follow_up_jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_job", [False, True])
async def test_background_follow_up_dispatch_payload_restores_job_model_policy(existing_job, monkeypatch) -> None:
    model_policy_overlay = {
        "allowed_models": ["openai/gpt-5.4-mini"],
        "disabled_providers": None,
        "disabled_models": None,
    }
    source_metadata = {
        "tenant_id": "tenant-a",
        "budget_context": tenant_budget_context("tenant-a").model_dump(mode="json", by_alias=True),
        "operation": "tool_async",
        "model_policy_overlay": model_policy_overlay,
        "runtime_scope_snapshot": None,
        "config": {
            "conversation_id": "conversation-a",
            "tool_call_id": "call-a",
            "tool_name": "tool-a",
            "parent_call_id": "root-a",
            "root_call_id": "root-a",
            "tool_runtime": {},
        },
    }

    class QueryResult:
        def mappings(self):
            return self

        def one_or_none(self):
            return {
                "created_by_user_id": "user-a",
                "metadata": source_metadata,
                "agent_id": "agent-a",
            }

    class Session:
        async def execute(self, *_args, **_kwargs):
            return QueryResult()

    async def create_job(_session, **kwargs):
        assert kwargs["metadata"].model_policy_overlay == RuntimeModelPolicyOverlay.from_payload(model_policy_overlay)
        if not existing_job:
            return None
        return {"metadata": {"config": kwargs["metadata"].config}}

    monkeypatch.setattr(background_follow_up_jobs, "create_job_in_session", create_job)

    job_id, request_payload = await background_follow_up_jobs.enqueue_background_follow_up_job(
        session=Session(),
        tenant_id="tenant-a",
        payload={
            "job_id": "child-a",
            "conversation_id": "conversation-a",
            "role": "tool",
            "tool_name": "tool-a",
            "tool_call_id": "call-a",
            "success": True,
            "result": {"ok": True},
            "trigger_type": "test",
            "trigger_display": "test completion",
        },
    )

    assert job_id == background_follow_up_jobs.background_follow_up_job_id("child-a")
    assert request_payload["model_policy_overlay"] == model_policy_overlay
    assert request_payload["request_context"]
