"""Bounded staging lifecycle for registered native evaluation candidates."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
import sys

from framework.evals.context import (
    EvalEnvironmentAttemptBinding,
    active_eval_attempt,
    active_eval_environment,
    eval_attempt_binding_scope,
)
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentError,
    EvalEnvironmentJudgeAttemptRequest,
    eval_environment_registry,
)

EVAL_ATTEMPT_LIFECYCLE_TIMEOUT_SECONDS = 30


async def verify_eval_attempt(phase: EvalEnvironmentAttemptPhase) -> None:
    """Revalidate registered owned state before execution, without caller identity overrides.

    Owners must bound blocking I/O in an owning process; cancelling a coroutine cannot
    stop an arbitrary thread. A verifier rejection propagates before dispatch.
    """
    if not isinstance(phase, EvalEnvironmentAttemptPhase):
        raise EvalEnvironmentError("eval attempt verification requires an exact phase")
    binding = active_eval_attempt()
    environment = active_eval_environment()
    if binding is None:
        if environment is not None and eval_environment_registry.require(environment).verify_attempt is not None:
            raise EvalEnvironmentError("verified eval environment requires an active attempt binding")
        return
    if environment is not None and environment != binding.request.eval_environment:
        raise EvalEnvironmentError("eval attempt binding does not match the active environment")
    verifier = eval_environment_registry.require(binding.request.eval_environment).verify_attempt
    if verifier is not None:
        async with asyncio.timeout(EVAL_ATTEMPT_LIFECYCLE_TIMEOUT_SECONDS):
            result = await verifier(binding.request, binding.resources, phase)
        if result is not None:
            raise EvalEnvironmentError("eval attempt verifier must return None")


@asynccontextmanager
async def prepare_eval_attempt(
    request: EvalEnvironmentAttemptRequest | None,
    *,
    judge_candidate_attempt_id: str | None = None,
) -> AsyncIterator[EvalEnvironmentAttemptResources | None]:
    if request is None:
        with eval_attempt_binding_scope(None):
            yield None
        return
    contribution = eval_environment_registry.require(request.eval_environment)
    if judge_candidate_attempt_id is None:
        preparer = contribution.prepare_attempt
        preparation = preparer(request) if preparer is not None else None
    else:
        judge_request = EvalEnvironmentJudgeAttemptRequest(request, judge_candidate_attempt_id)
        if contribution.verify_attempt is not None and contribution.prepare_judge_attempt is None:
            raise EvalEnvironmentError("verified eval environment requires a read-only judge attempt preparer")
        preparer = contribution.prepare_judge_attempt
        preparation = preparer(judge_request) if preparer is not None else None
    if preparation is None:
        with eval_attempt_binding_scope(None):
            yield None
        return

    with ExitStack() as bindings:
        bindings.enter_context(eval_attempt_binding_scope(None))
        stack = AsyncExitStack()
        try:
            async with asyncio.timeout(EVAL_ATTEMPT_LIFECYCLE_TIMEOUT_SECONDS):
                resources = await stack.enter_async_context(preparation)
            if not isinstance(resources, EvalEnvironmentAttemptResources):
                raise EvalEnvironmentError("eval attempt preparer must yield EvalEnvironmentAttemptResources")
            bindings.enter_context(eval_attempt_binding_scope(EvalEnvironmentAttemptBinding(request, resources)))
            await verify_eval_attempt(EvalEnvironmentAttemptPhase.PREPARATION)
            yield resources
        finally:
            # The owner sees failures while the binding is still active; uncertain writes stay quarantined.
            async with asyncio.timeout(EVAL_ATTEMPT_LIFECYCLE_TIMEOUT_SECONDS):
                try:
                    from framework.knowledge.kb_registry import close_current_eval_namespace

                    await close_current_eval_namespace()
                finally:
                    await stack.__aexit__(*sys.exc_info())
