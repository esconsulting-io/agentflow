"""Register completion callbacks and build accepted responses."""

from collections.abc import Awaitable, Callable

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.run_callback_registry import register_run_callback
from agentflow_core.streaming.run_contract import CallbackChatAccepted


async def _register_completion_callback(request: BaseAgentRequest, run_id: str | None) -> bool:
    """Record where this turn's terminal outcome should be delivered.

    Registered against the run id, and only once the run row exists, so the
    record cannot outlive a turn that never started. Registration precedes
    execution because a run can finish — and try to deliver — before the caller
    regains control.

    Returns whether a callback was requested, which is what decides between
    the 202 and the blocking response. A requested callback that cannot be
    registered fails the turn with 503 instead of degrading to a blocking
    response: a missing run id (run tracking is down, so there is nothing to
    register against) or a registry write that failed means the delivery the
    caller relies on does not exist, and it must hear that now rather than
    wait out its own deadline.
    """
    if request.callback_url is None or request.callback_secret is None:
        return False
    if not run_id:
        raise ApiError(
            503,
            ErrorCode.CALLBACK_RUN_UNAVAILABLE,
            "Completion callback unavailable: the run could not be recorded; retry the request",
        )
    if not await register_run_callback(run_id, url=request.callback_url, secret=request.callback_secret):
        raise ApiError(
            503,
            ErrorCode.CALLBACK_REGISTRATION_FAILED,
            "Completion callback unavailable: the callback could not be registered; retry the request",
        )
    return True


def _accepted_chat_response_builder(
    *,
    registered: bool,
    conversation_id: str,
    run_id: str | None,
) -> Callable[[], Awaitable[CallbackChatAccepted]] | None:
    """Build the typed accepted receipt for a turn whose callback is registered.

    Returns ``None`` when no callback will be delivered, which is how the
    caller stays on the blocking path — the two are the same decision, so they
    live in one place rather than as a conditional at the call site.
    """
    if not registered:
        return None

    if run_id is None:
        raise ValueError("An accepted callback requires its registered run")
    accepted_run_id = run_id

    async def _build() -> CallbackChatAccepted:
        # Supplying a callback IS the caller stating it will not wait, so
        # holding the request open anyway forces it to abandon a live one — and
        # an abandoned request is indistinguishable from a failure at the
        # client, which is what produces timeout → retry → 409
        # duplicate_in_flight → orphaned run. It also stops pinning a
        # connection open for the length of an agent run, which matters at
        # tenant scale.
        return CallbackChatAccepted(conversation_id=conversation_id, run_id=accepted_run_id, run_status="running")

    return _build
