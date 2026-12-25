"""Stopping a sender also stops the agent update it was sending, wherever that delivery is.

A background child sends ``message_agent`` to its parent chat, and the user stops the child through the UI's
Stop path (``cancel_processing_sub_agent`` plus the runtime signal). The stop is injected at each point of the
delivery's own attempt, with no wall-clock timing:

- ``before_prepare``: the attempt holds its claim and registered ``batch_<job id>``; its prompt is not prepared.
- ``hand_off``: the prompt is prepared (the source check passed); the model call has not started.
- ``mid_stream``: the recipient's model response is partly streamed.
- ``event_handler``: the delivery is handling a stream event while the producer is suspended at its yield.
- ``final_flush``: the model finished, but the last streaming checkpoint has not returned.

The Stop job that fences the rest of the subtree runs either ``late`` (only after the delivery attempt finished,
the race behind the old ``test_background_child_update_waits_for_foreground_without_interrupting_it[True]`` flake)
or ``prompt`` (it signals ``batch_<job id>`` while the attempt runs).

Each must end with the delivery cancelled, its attempt finished, nothing delivered to the recipient chat as a
completed update (a mid-stream stop leaves at most the partial segment already streamed), and no lease, open run,
outbox row or budget reservation of the attempt left behind.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import sqlalchemy as sa

from agentflow_core.agents import (
    agent as agent_module,
    message_delivery,
    message_queue,
    root_agent_follow_up_service,
    turn_loop,
)
from agentflow_core.batch import subtree_cancellation
from agentflow_core.batch.job_cancellation import cancel_processing_sub_agent
from agentflow_core.bundled.tools.conversations import message_agent as message_tool
from agentflow_core.cancellation import cancel_call
from agentflow_core.database.connection import get_async_session
from agentflow_core.models.executable import EventType
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
)

pytestmark = [pytest.mark.integration]

REPLY = "Parent processed the watcher update."
WATCH = "Send one watcher update to this chat."


async def _delivery() -> dict[str, Any]:
    async with get_async_session() as session:
        (row,) = (
            await session.execute(
                sa.text(
                    "SELECT id, status, claim_token, lease_expires_at, heartbeat_at FROM batch_jobs "
                    "WHERE metadata->>'operation'='agent_message_wake'"
                )
            )
        ).mappings()
        items = (
            await session.execute(sa.text("SELECT status FROM batch_job_items WHERE job_id=:id"), {"id": row["id"]})
        ).scalars()
        return {**row, "items": list(items)}


async def _open_attempt_state(delivery_id: str) -> dict[str, list[Any]]:
    """Outbox rows of the delivery's attempts, and any provider attempt whose budget reservation is still open.

    The child is held inside its ``message_agent`` tool call, not a provider call, so every provider attempt in
    this chat belongs to the root turn or the delivery and must be settled.
    """
    async with get_async_session() as session:
        outbox = (
            await session.execute(
                sa.text(
                    "SELECT handler FROM persistence_outbox "
                    "WHERE payload::text LIKE '%' || :id || '%' OR payload::text LIKE '%agent_message_attempt_%'"
                ),
                {"id": delivery_id},
            )
        ).scalars()
        budget = (
            await session.execute(
                sa.text(
                    "SELECT phase FROM provider_attempt_evidence "
                    "WHERE phase IN ('pre_dispatch', 'dispatchable', 'unknown')"
                )
            )
        ).scalars()
        return {"outbox": list(outbox), "budget": list(budget)}


@pytest.mark.parametrize(
    ("stop_at", "stop_job"),
    [(point, job) for point in ("before_prepare", "hand_off", "mid_stream") for job in ("late", "prompt")]
    + [("event_handler", "prompt"), ("final_flush", "prompt")],
)
async def test_stopping_the_sender_cancels_its_update_at_every_point_of_delivery(
    children, monkeypatch: pytest.MonkeyPatch, stop_at: str, stop_job: str
) -> None:
    root_done = asyncio.Event()
    child_release = asyncio.Event()
    attempt_done = asyncio.Event()
    stage_reached = asyncio.Event()
    stopped = asyncio.Event()
    fence_done = asyncio.Event()
    harness: BackgroundChildren | None = None

    async def pause_delivery() -> None:
        stage_reached.set()
        # Only the late fence lets the delivery resume on its own. A prompt
        # fence must interrupt the suspended delivery, even inside a consumer.
        if stop_job == "prompt":
            await attempt_done.wait()
        else:
            await stopped.wait()

    async def stop_child() -> None:
        assert harness is not None
        task_id = await harness.background_task_id("ResearchAgent", WATCH)
        status, should_signal = await cancel_processing_sub_agent(task_id, harness.user_id)
        assert (status, should_signal) == ("cancelled", True)
        await cancel_call(task_id, tenant=harness.tenant, user_id=harness.user_id)
        stopped.set()

    async def script(call: ProviderCall):
        if call.agent == "MainAgent":
            if "<agent_message" in call.last_user_text():
                return [REPLY]
            if "ResearchAgent" in call.last_tool_results():
                return ["Watcher started."]
            return [ToolUse("ResearchAgent", {"message": WATCH, "blocking": False})]
        if "message_agent" in call.last_tool_results():
            return ["Watcher setup finished."]
        # Send only once the root turn has ended, so the delivery never defers to a foreground run.
        await root_done.wait()
        return [
            ToolUse(
                "message_agent",
                {"recipient": {"type": "conversation", "conversation_id": harness.conversation_id}, "message": "x"},
            )
        ]

    real_send = message_queue.queue_agent_message

    async def send_and_stay_running(**kwargs: Any) -> Any:
        receipt = await real_send(**kwargs)
        # Keep the child running, outside any provider call, so the UI Stop path applies to it.
        await child_release.wait()
        return receipt

    monkeypatch.setattr(message_tool, "queue_agent_message", send_and_stay_running)

    real_cancel = subtree_cancellation.cancel_background_descendants

    async def ordered_fence(*args: Any, **kwargs: Any) -> None:
        # The subtree runs in a separate job. The test can signal stopped and
        # let the attempt finish while this job waits to fence descendants.
        if stop_job == "late":
            await attempt_done.wait()
        await real_cancel(*args, **kwargs)
        fence_done.set()

    monkeypatch.setattr(subtree_cancellation, "cancel_background_descendants", ordered_fence)

    real_run = message_delivery.run_internal_wake_job

    async def run_attempt(**kwargs: Any) -> None:
        try:
            await real_run(**kwargs)
        finally:
            # An earlier attempt may defer to a foreground run that is still settling; only the attempt the
            # stop landed in counts.
            if stage_reached.is_set():
                attempt_done.set()

    monkeypatch.setattr(message_delivery, "run_internal_wake_job", run_attempt)

    first_write = asyncio.Event()
    if stop_at in {"mid_stream", "event_handler"}:
        real_apply = agent_module.enqueue_outbox_and_apply

        async def observe_write(handler, payload, **kwargs):
            result = await real_apply(handler, payload, **kwargs)
            if handler == agent_module.HANDLER_RECORD_AGENT_TEXT_SEGMENT and payload.get("content") == REPLY:
                first_write.set()
            return result

        monkeypatch.setattr(agent_module, "enqueue_outbox_and_apply", observe_write)

    if stop_at == "before_prepare":
        real_check = message_delivery.require_background_source_not_stopped

        async def check_after_stop(*args: Any, **kwargs: Any) -> None:
            if not stopped.is_set():
                await pause_delivery()
            await real_check(*args, **kwargs)

        monkeypatch.setattr(message_delivery, "require_background_source_not_stopped", check_after_stop)
    elif stop_at == "hand_off":
        real_yield = turn_loop.yield_to_foreground

        async def yield_after_stop(*, call_id: str) -> None:
            if call_id.startswith("agent_message") and not stopped.is_set():
                await pause_delivery()
            await real_yield(call_id=call_id)

        monkeypatch.setattr(turn_loop, "yield_to_foreground", yield_after_stop)
    elif stop_at == "event_handler":
        real_record = root_agent_follow_up_service.record_conversation_run_event_markers

        async def stop_while_handling_event(**kwargs: Any) -> None:
            event = kwargs["event"]
            if (
                event.call_id.startswith("agent_message")
                and event.type == EventType.END
                and event.metadata.additional_data.get("phase_name") == "stream_model_response"
            ):
                await first_write.wait()
                await pause_delivery()
            await real_record(**kwargs)

        monkeypatch.setattr(
            root_agent_follow_up_service, "record_conversation_run_event_markers", stop_while_handling_event
        )
    elif stop_at == "final_flush":
        real_checkpoint = agent_module.ExecutionService.checkpoint_assistant_message_state

        async def stop_during_flush(**kwargs: Any) -> Any:
            if kwargs["content"] == REPLY and kwargs["stream_state"] == "streaming" and not stopped.is_set():
                # The first write has committed. The provider is done but the reply is still partial.
                await pause_delivery()
            return await real_checkpoint(**kwargs)

        monkeypatch.setattr(agent_module.ExecutionService, "checkpoint_assistant_message_state", stop_during_flush)

    try:
        harness = await children(script)
        if stop_at == "mid_stream":

            async def stop_mid_stream(call: ProviderCall) -> None:
                if "<agent_message" in call.last_user_text() and not stopped.is_set():
                    await first_write.wait()
                    await pause_delivery()

            harness.provider.mid_stream = stop_mid_stream
        await harness.root_turn("Start a background watcher.")
        root_done.set()

        async with asyncio.timeout(SETTLE_TIMEOUT_SECONDS):
            await stage_reached.wait()
            if stop_at in {"mid_stream", "event_handler", "final_flush"}:
                assert [p.status for p in await harness.parts() if p.content == REPLY] == ["streaming"]
            await stop_child()
            child_release.set()
            await attempt_done.wait()
            await fence_done.wait()
        delivery = await _delivery()
        assert delivery["status"] == "cancelled", delivery
        assert delivery["items"] == ["cancelled"], delivery
        assert (delivery["claim_token"], delivery["lease_expires_at"], delivery["heartbeat_at"]) == (None, None, None)

        recipient_saw_update = any("<agent_message" in c.last_user_text() for c in harness.provider.calls)
        assert recipient_saw_update is (stop_at in {"mid_stream", "event_handler", "final_flush"})
        # A mid-stream stop leaves at most the already-streamed partial segment; nothing completes in the chat,
        # and no attempt run stays open.
        replies = [p for p in await harness.parts() if p.content == REPLY]
        assert all(p.status != "completed" and (p.extra_metadata or {}).get("partial") for p in replies), replies
        assert replies == [] or stop_at in {"mid_stream", "event_handler", "final_flush"}, replies
        if stop_at in {"mid_stream", "event_handler", "final_flush"}:
            assert [(p.status, p.extra_metadata["stream_state"]) for p in replies] == [
                ("cancelled_partial", "cancelled_partial")
            ]
        async with get_async_session() as session:
            open_runs = (
                await session.execute(
                    sa.text(
                        "SELECT root_call_id, status FROM conversation_runs WHERE root_call_id LIKE 'agent_message%' "
                        "AND status NOT IN ('completed', 'failed', 'cancelled')"
                    )
                )
            ).all()
        assert open_runs == []
        # The attempt records its own cancellation even though the Stop ended its claim: any partial segment it
        # was streaming is finalized, and its run settles cancelled, not failed.
        streaming = [
            p
            for p in await harness.parts()
            if p.status == "streaming" or (p.extra_metadata or {}).get("stream_state") == "streaming"
        ]
        assert streaming == []
        async with get_async_session() as session:
            attempt_runs = (
                await session.execute(
                    sa.text("SELECT status FROM conversation_runs WHERE root_call_id LIKE 'agent_message%'")
                )
            ).scalars()
            assert set(attempt_runs) == {"cancelled"}

        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        while (state := await _open_attempt_state(delivery["id"])) != {"outbox": [], "budget": []}:
            assert loop.time() < deadline, state
            await asyncio.sleep(0.25)
        # Re-read after settlement so a late writer cannot escape the first snapshot.
        assert [p for p in await harness.parts() if p.content == REPLY] == replies
        harness.assert_clean()
    finally:
        root_done.set()
        child_release.set()
