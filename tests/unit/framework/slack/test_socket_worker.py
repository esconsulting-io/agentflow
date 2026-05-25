from __future__ import annotations

import asyncio

import pytest

from framework.slack.socket_worker import SlackSocketWorker

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


def _message_im_envelope() -> dict:
    return {
        "type": "events_api",
        "envelope_id": "env_1",
        "payload": {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        },
    }


async def test_socket_worker_acks_before_scheduling_processing() -> None:
    order: list[str] = []

    async def ack() -> None:
        order.append("ack")

    async def handle_turn(turn) -> None:
        order.append(f"process:{turn.route}")

    worker = SlackSocketWorker(handle_turn)

    await worker.handle_envelope(_message_im_envelope(), ack)

    assert order == ["ack"]

    await worker.drain()

    assert order == ["ack", "process:message.im"]


async def test_socket_worker_acks_unsupported_events_without_processing() -> None:
    order: list[str] = []

    async def handle_turn(turn) -> None:
        order.append("process")

    worker = SlackSocketWorker(handle_turn)

    await worker.handle_envelope({"payload": {"event": {"type": "reaction_added"}}}, lambda: order.append("ack"))
    await worker.drain()

    assert order == ["ack"]


async def test_socket_worker_dedupes_after_ack_before_processing() -> None:
    order: list[str] = []
    seen: set[str] = set()

    async def dedupe(turn) -> bool:
        order.append(f"dedupe:{turn.event_id}")
        if turn.event_id in seen:
            return False
        seen.add(turn.event_id)
        return True

    async def handle_turn(turn) -> None:
        order.append(f"process:{turn.event_id}")

    envelope = _message_im_envelope()
    envelope["payload"]["event_id"] = "Ev123"
    worker = SlackSocketWorker(handle_turn, deduper=dedupe)

    await worker.handle_envelope(envelope, lambda: order.append("ack-1"))
    await worker.handle_envelope(envelope, lambda: order.append("ack-2"))
    await worker.drain()

    assert order.count("dedupe:Ev123") == 2
    assert order.count("process:Ev123") == 1
    assert order.index("ack-1") < order.index("process:Ev123")
    assert "ack-2" in order


async def test_socket_worker_respects_max_concurrency() -> None:
    running = 0
    max_seen = 0
    release = asyncio.Event()

    async def handle_turn(turn) -> None:  # noqa: ANN001
        nonlocal running, max_seen
        running += 1
        max_seen = max(max_seen, running)
        await release.wait()
        running -= 1

    worker = SlackSocketWorker(handle_turn, max_concurrency=1)
    first = _message_im_envelope()
    second = _message_im_envelope()
    first["payload"]["event"]["ts"] = "1737678000.000001"
    second["payload"]["event"]["ts"] = "1737678000.000002"

    await worker.handle_envelope(first)
    await worker.handle_envelope(second)
    await asyncio.sleep(0)

    assert max_seen == 1

    release.set()
    await worker.drain()
    assert running == 0
