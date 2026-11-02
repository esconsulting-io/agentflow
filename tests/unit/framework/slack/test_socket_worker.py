from __future__ import annotations

import asyncio
import sys
from types import ModuleType

import pytest

from framework.slack.interactive import SlackRegenerateRequest, encode_regenerate_value
from framework.slack.socket_worker import SlackSocketWorker, run_bolt_socket_mode_worker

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


async def test_bolt_socket_mode_worker_requires_bot_token() -> None:
    async def handle_turn(_turn) -> None:
        return None

    with pytest.raises(ValueError, match="Slack Socket Mode bot_token is required"):
        await run_bolt_socket_mode_worker(app_token="xapp-token", bot_token=None, turn_handler=handle_turn)


async def test_bolt_socket_mode_worker_passes_normalized_tokens_to_bolt(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeAsyncApp:
        def __init__(self, *, token: str, process_before_response: bool) -> None:
            assert process_before_response is True
            captured["bot_token"] = token
            self.events: list[str] = []
            self.actions: list[str] = []

        def event(self, event_type: str):
            def _register(handler):  # noqa: ANN001
                self.events.append(event_type)
                return handler

            return _register

        def action(self, action_id: str):
            def _register(handler):  # noqa: ANN001
                self.actions.append(action_id)
                return handler

            return _register

    class FakeAsyncSocketModeHandler:
        def __init__(self, app: FakeAsyncApp, app_token: str) -> None:
            captured["app"] = app
            captured["app_token"] = app_token

        async def close_async(self) -> None:
            captured["closed"] = True

        async def start_async(self) -> None:
            captured["started"] = True

    slack_bolt = ModuleType("slack_bolt")
    slack_bolt.__path__ = []  # type: ignore[attr-defined]
    adapter = ModuleType("slack_bolt.adapter")
    adapter.__path__ = []  # type: ignore[attr-defined]
    socket_mode = ModuleType("slack_bolt.adapter.socket_mode")
    socket_mode.__path__ = []  # type: ignore[attr-defined]
    async_handler = ModuleType("slack_bolt.adapter.socket_mode.async_handler")
    async_handler.AsyncSocketModeHandler = FakeAsyncSocketModeHandler  # type: ignore[attr-defined]
    async_app = ModuleType("slack_bolt.async_app")
    async_app.AsyncApp = FakeAsyncApp  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "slack_bolt", slack_bolt)
    monkeypatch.setitem(sys.modules, "slack_bolt.adapter", adapter)
    monkeypatch.setitem(sys.modules, "slack_bolt.adapter.socket_mode", socket_mode)
    monkeypatch.setitem(sys.modules, "slack_bolt.adapter.socket_mode.async_handler", async_handler)
    monkeypatch.setitem(sys.modules, "slack_bolt.async_app", async_app)

    async def handle_turn(_turn) -> None:
        return None

    await run_bolt_socket_mode_worker(
        app_token="  xapp-token  ",
        bot_token="  xoxb-token  ",
        turn_handler=handle_turn,
        regenerate_handler=lambda _action: None,
    )

    assert captured["app_token"] == "xapp-token"
    assert captured["bot_token"] == "xoxb-token"
    assert captured["started"] is True
    app = captured["app"]
    assert isinstance(app, FakeAsyncApp)
    assert app.events == ["message", "app_mention", "assistant_thread_started", "assistant_thread_context_changed"]
    assert app.actions == ["slack_regenerate"]


async def test_socket_worker_acks_only_after_acceptance() -> None:
    order: list[str] = []

    async def ack() -> None:
        order.append("ack")

    async def handle_turn(turn) -> None:
        order.append(f"process:{turn.route}")

    worker = SlackSocketWorker(handle_turn)

    await worker.handle_envelope(_message_im_envelope(), ack)

    assert order == ["process:message.im", "ack"]


async def test_socket_worker_acks_unsupported_events_without_processing() -> None:
    order: list[str] = []

    async def handle_turn(turn) -> None:
        order.append("process")

    worker = SlackSocketWorker(handle_turn)

    await worker.handle_envelope({"payload": {"event": {"type": "reaction_added"}}}, lambda: order.append("ack"))

    assert order == ["ack"]


async def test_socket_worker_deduplicates_before_acceptance() -> None:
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

    assert order.count("dedupe:Ev123") == 2
    assert order.count("process:Ev123") == 1
    assert order.index("process:Ev123") < order.index("ack-1")
    assert "ack-2" in order


def _regenerate_payload() -> dict:
    target = SlackRegenerateRequest(
        team_id="T123",
        channel_id="C123",
        thread_ts="1737677000.000001",
        user_part_id="slack_msg_abc123",
    )
    return {
        "type": "block_actions",
        "user": {"id": "U999"},
        "channel": {"id": "C123"},
        "message": {"ts": "1737690000.000100"},
        "actions": [{"action_id": "slack_regenerate", "type": "button", "value": encode_regenerate_value(target)}],
    }


async def test_socket_worker_accepts_regenerate_before_ack() -> None:
    order: list[str] = []
    received: list[dict] = []

    async def regenerate(action: dict) -> None:
        order.append("regenerate")
        received.append(action)

    worker = SlackSocketWorker(lambda _turn: None, regenerate_handler=regenerate)

    await worker.handle_regenerate_action(_regenerate_payload(), lambda: order.append("ack"))
    assert order == ["regenerate", "ack"]
    assert received == [_regenerate_payload()]


async def test_socket_worker_ignores_regenerate_without_handler() -> None:
    order: list[str] = []
    worker = SlackSocketWorker(lambda _turn: None)

    await worker.handle_regenerate_action(_regenerate_payload(), lambda: order.append("ack"))

    assert order == ["ack"]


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

    tasks = [asyncio.create_task(worker.handle_envelope(first)), asyncio.create_task(worker.handle_envelope(second))]
    await asyncio.sleep(0)

    assert max_seen == 1

    release.set()
    await asyncio.gather(*tasks)
    assert running == 0


async def test_socket_worker_regenerate_respects_max_concurrency() -> None:
    running = 0
    max_seen = 0
    release = asyncio.Event()

    async def regenerate(action: dict) -> None:
        nonlocal running, max_seen
        running += 1
        max_seen = max(max_seen, running)
        await release.wait()
        running -= 1

    worker = SlackSocketWorker(lambda _turn: None, max_concurrency=1, regenerate_handler=regenerate)

    tasks = [asyncio.create_task(worker.handle_regenerate_action(_regenerate_payload())) for _ in range(2)]
    await asyncio.sleep(0)

    assert max_seen == 1

    release.set()
    await asyncio.gather(*tasks)
    assert running == 0


async def test_failed_acceptance_is_not_acknowledged():
    acknowledged = []

    async def fail(_turn):
        raise RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await SlackSocketWorker(fail).handle_envelope(_message_im_envelope(), lambda: acknowledged.append(True))
    assert acknowledged == []


async def test_bolt_dispatch_waits_for_durable_acceptance_instead_of_auto_ack(monkeypatch):
    from slack_bolt.adapter.socket_mode import async_handler
    import slack_bolt.async_app
    from slack_bolt.async_app import AsyncApp
    from slack_bolt.authorization.authorize_result import AuthorizeResult
    from slack_bolt.request.async_request import AsyncBoltRequest

    accepted = asyncio.Event()
    persist = asyncio.Event()

    async def authorize(**_kwargs):
        return AuthorizeResult(enterprise_id=None, team_id="T123", bot_user_id="UAPP", bot_token="xoxb-test")

    def app_factory(**kwargs):
        kwargs.pop("token")
        return AsyncApp(**kwargs, authorize=authorize, request_verification_enabled=False)

    class Socket:
        def __init__(self, app, _token):
            self.app = app

        async def start_async(self):
            body = _message_im_envelope()["payload"]
            body.update(type="event_callback", event_id="Ev123")
            response = asyncio.create_task(self.app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode")))
            await accepted.wait()
            await asyncio.sleep(0)
            assert not response.done(), "Bolt acknowledged before the request was durably accepted"
            persist.set()
            assert (await response).status == 200

        async def close_async(self):
            pass

    async def queue(_turn):
        accepted.set()
        await persist.wait()

    monkeypatch.setattr(slack_bolt.async_app, "AsyncApp", app_factory)
    monkeypatch.setattr(async_handler, "AsyncSocketModeHandler", Socket)
    async with asyncio.timeout(5):
        await run_bolt_socket_mode_worker(app_token="xapp-test", bot_token="xoxb-test", turn_handler=queue)
