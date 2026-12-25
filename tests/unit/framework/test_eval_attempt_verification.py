"""An owned environment must reject drift before spend, tool effects and continuation."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from agentflow_core.evals.attempt import prepare_eval_attempt, verify_eval_attempt
from agentflow_core.evals.context import active_eval_attempt, eval_environment_scope
from agentflow_core.evals.environment_registry import EvalEnvironmentRegistry, eval_environment_registry
from agentflow_core.evals.environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentContribution,
    EvalEnvironmentError,
)


@pytest.fixture
def owned_environment(tmp_path, monkeypatch):
    root = tmp_path / "owned_verification"
    root.mkdir()
    (root / "ENVIRONMENT.json").write_text("{}")
    saved_environments = eval_environment_registry.snapshot()
    eval_environment_registry.restore({})
    state = {"drift": None, "closed": False, "phases": []}
    request = EvalEnvironmentAttemptRequest("owned_verification", "tenant", "owner", "agent", "run", "attempt")
    resources = EvalEnvironmentAttemptResources((), "lease", 1)

    @asynccontextmanager
    async def prepare(actual):
        assert actual == request
        try:
            yield resources
        finally:
            state["closed"] = True

    async def verify(actual, actual_resources, phase):
        assert actual == request
        assert actual_resources == resources
        assert active_eval_attempt().request == request
        state["phases"].append(phase)
        if state["drift"] == phase:
            raise EvalEnvironmentError("owned source drift")

    eval_environment_registry.register(
        EvalEnvironmentContribution(
            name=request.eval_environment, environment_root=root, prepare_attempt=prepare, verify_attempt=verify
        )
    )
    yield request, state
    eval_environment_registry.restore(saved_environments)


async def test_preparation_rejection_closes_lease_before_candidate_entry(owned_environment):
    request, state = owned_environment
    state["drift"] = EvalEnvironmentAttemptPhase.PREPARATION
    entered = False
    with pytest.raises(EvalEnvironmentError, match="^owned source drift$"):
        async with prepare_eval_attempt(request):
            entered = True
    assert entered is False
    assert state["closed"] is True
    assert active_eval_attempt() is None


async def test_provider_rejection_prevents_accounting_or_provider_dispatch(owned_environment):
    from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting

    request, state = owned_environment
    async with prepare_eval_attempt(request):
        state["drift"] = EvalEnvironmentAttemptPhase.PROVIDER
        with pytest.raises(EvalEnvironmentError, match="^owned source drift$"):
            # No tenant is intentionally supplied: verification must reject before
            # even ordinary accounting admission, rather than after a paid call.
            await arm_provider_dispatch_accounting(tenant_id=None, model="openai/gpt-5.4-mini", usage_event_key="test")
    assert state["closed"] is True


async def test_tool_rejection_prevents_wrapped_function_effect(owned_environment):
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from agentflow_core.tools.tool import Tool

    request, state = owned_environment
    effects = []

    async def effect():
        effects.append("written")
        return "done"

    tool = Tool(name="owned_effect", description="Write a test-owned effect", func=effect)
    async with prepare_eval_attempt(request):
        state["drift"] = EvalEnvironmentAttemptPhase.TOOL
        with pytest.raises(EvalEnvironmentError, match="^owned source drift$"):
            async for _ in tool.run(input={}, runtime=build_tool_runtime_context(call_id="test")):
                pass
    assert effects == []
    assert state["closed"] is True


async def test_continuation_rechecks_current_source_not_prepared_snapshot(owned_environment):
    request, state = owned_environment
    async with prepare_eval_attempt(request):
        await verify_eval_attempt(EvalEnvironmentAttemptPhase.RESUME)
        state["drift"] = EvalEnvironmentAttemptPhase.RESUME
        with pytest.raises(EvalEnvironmentError, match="^owned source drift$"):
            await verify_eval_attempt(EvalEnvironmentAttemptPhase.RESUME)
    assert state["phases"] == [
        EvalEnvironmentAttemptPhase.PREPARATION,
        EvalEnvironmentAttemptPhase.RESUME,
        EvalEnvironmentAttemptPhase.RESUME,
    ]
    assert state["closed"] is True


async def test_verified_environment_cannot_dispatch_without_native_binding(owned_environment):
    request, _ = owned_environment
    with (
        eval_environment_scope(request.eval_environment),
        pytest.raises(EvalEnvironmentError, match="requires an active attempt binding"),
    ):
        await verify_eval_attempt(EvalEnvironmentAttemptPhase.PROVIDER)


async def test_verification_deadline_closes_preparation_without_entry(owned_environment, monkeypatch):
    from agentflow_core.evals import attempt

    request, state = owned_environment
    contribution = eval_environment_registry.require(request.eval_environment)
    settled = asyncio.Event()

    async def stalled(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            settled.set()

    monkeypatch.setitem(
        eval_environment_registry._environments,
        request.eval_environment,
        replace(contribution, verify_attempt=stalled),
    )
    monkeypatch.setattr(attempt, "EVAL_ATTEMPT_LIFECYCLE_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(TimeoutError):
        async with prepare_eval_attempt(request):
            pytest.fail("timed-out verification must not enter a candidate")
    assert settled.is_set()
    assert state["closed"] is True
    assert active_eval_attempt() is None


async def test_tool_rechecks_after_preapproval_metadata_before_effect(owned_environment):
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from agentflow_core.tools.tool import Tool

    request, state = owned_environment
    effects = []

    async def effect():
        effects.append("written")
        return "done"

    async def preapproval(_arguments, _runtime):
        state["drift"] = EvalEnvironmentAttemptPhase.TOOL

    tool = Tool(name="owned_effect", description="Write a test-owned effect", func=effect)
    tool.pre_approval_check = preapproval
    async with prepare_eval_attempt(request):
        events = [event async for event in tool.run(input={}, runtime=build_tool_runtime_context(call_id="test"))]
    assert effects == []
    assert state["phases"] == [
        EvalEnvironmentAttemptPhase.PREPARATION,
        EvalEnvironmentAttemptPhase.TOOL,
        EvalEnvironmentAttemptPhase.TOOL,
    ]
    # The public error shape is sanitized; the drift surfaces as the eval-environment error type.
    assert any(
        event.type.value == "error" and event.content["error_type"] == "EvalEnvironmentError" for event in events
    )


async def test_verified_judge_cannot_reset_or_bypass_completed_candidate_receipts(owned_environment):
    request, state = owned_environment
    with pytest.raises(EvalEnvironmentError, match="requires a read-only judge attempt preparer"):
        async with prepare_eval_attempt(request, judge_candidate_attempt_id="completed-candidate"):
            pytest.fail("a verified judge cannot fall back to candidate reset")
    assert state["closed"] is False
    assert state["phases"] == []


async def test_fresh_worker_registry_accepts_builtin_demo_environment(monkeypatch):
    from agentflow_core.evals import attempt

    monkeypatch.setattr(attempt, "eval_environment_registry", EvalEnvironmentRegistry())
    request = EvalEnvironmentAttemptRequest("demo", "tenant", "owner", "agent", "run", "attempt")

    async with prepare_eval_attempt(request) as resources:
        assert resources is None


async def test_judge_uses_distinct_readonly_scope_and_provider_verification(owned_environment, monkeypatch):
    request, state = owned_environment
    contribution = eval_environment_registry.require(request.eval_environment)
    entered = []

    @asynccontextmanager
    async def scoring(judge_request):
        entered.append(judge_request.candidate_attempt_id)
        assert judge_request.attempt == request
        yield EvalEnvironmentAttemptResources((), "lease", 1)

    monkeypatch.setitem(
        eval_environment_registry._environments,
        request.eval_environment,
        replace(contribution, prepare_judge_attempt=scoring),
    )
    async with prepare_eval_attempt(request, judge_candidate_attempt_id="completed-candidate"):
        await verify_eval_attempt(EvalEnvironmentAttemptPhase.PROVIDER)
    assert entered == ["completed-candidate"]
    assert state["closed"] is False  # candidate reset/exit never ran
    assert state["phases"] == [EvalEnvironmentAttemptPhase.PREPARATION, EvalEnvironmentAttemptPhase.PROVIDER]
