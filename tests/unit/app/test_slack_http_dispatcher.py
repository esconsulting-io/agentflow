from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

from config.settings import settings
from framework.database.connection import get_current_tenant, tenant_context
from framework.slack import http_dispatcher
from framework.slack.http_dispatcher import SlackHttpDispatcher, configured_slack_event_tenants
from framework.slack.interactive import SlackRegenerateRequest, encode_regenerate_value

pytestmark = [pytest.mark.asyncio]


class FakeSlackIntegrationService:
    from framework.services.slack_integration_service import DEFAULT_SLACK_BOT_ID as bot_id

    def __init__(self, *, dedupe_allows_processing: bool = True) -> None:
        self.dedupe_allows_processing = dedupe_allows_processing
        self.install_queries: list[tuple[str, str]] = []
        self.receipts: list[tuple[str, str, str]] = []
        self.statuses: list[str] = []
        self.error_infos: list[dict | None] = []
        self.bot_scopes: list[str] = []

    async def require_bot(self, *, tenant_id: str):
        assert tenant_id == "tenant_b"
        return SimpleNamespace(bot_scopes=self.bot_scopes)

    async def get_installation(self, *, tenant_id: str, slack_team_id: str, include_disabled: bool = False):
        self.install_queries.append((tenant_id, slack_team_id))
        if tenant_id == "tenant_b" and slack_team_id == "T123":
            return SimpleNamespace(slack_team_id=slack_team_id, is_enabled=True)
        return None

    async def record_event_receipt(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_event_id: str,
        slack_event_type: str | None = None,
        payload: dict | None = None,
    ):
        self.receipts.append((tenant_id, slack_team_id, slack_event_id))
        return SimpleNamespace(id="receipt-1"), self.dedupe_allows_processing

    async def mark_event_receipt(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_event_id: str,
        processing_status: str,
        error_info: dict | None = None,
    ):
        self.statuses.append(processing_status)
        self.error_infos.append(error_info)
        return SimpleNamespace(id="receipt-1", processing_status=processing_status)


def _event_payload() -> dict:
    return {
        "type": "event_callback",
        "team_id": "T123",
        "event_id": "Ev123",
        "event": {
            "type": "message",
            "channel_type": "im",
            "channel": "D123",
            "user": "U123",
            "text": "hello",
            "ts": "1737678000.123456",
        },
    }


def _capture_warning_to(warnings: list[tuple[str, dict[str, Any]]]):
    def capture_warning(message: str, **kwargs: Any) -> None:
        warnings.append((message, kwargs))

    return capture_warning


UseTurnHandlerFactory = Callable[[Callable[..., Any]], None]


@pytest.fixture
def use_turn_handler_factory() -> Iterator[UseTurnHandlerFactory]:
    """Route turns and actions to a fake turn-handler factory through the dispatcher's public test seam."""
    with contextlib.ExitStack() as stack:

        def use(factory: Callable[..., Any]) -> None:
            stack.enter_context(http_dispatcher.slack_turn_handler_factory_for_testing(factory))

        yield use


def _handler_factory(handler_cls):
    """Wrap a fake turn handler class in the registered turn-handler-factory shape."""

    def factory(*, tenant_id, **_):
        return handler_cls(tenant_id=tenant_id, slack_client=None, slack_client_factory=None)

    return factory


def _outbox_capture(record):
    """Fake the durable outbox boundary, unpacking each stored row back into its callback fields."""

    async def enqueue_outbox(handler_name: str, data: dict) -> None:
        await record(
            handler_name, tenant_id=data["tenant_id"], bot_id=uuid.UUID(data["bot_id"]), payload=data["payload"]
        )

    return enqueue_outbox


async def test_dispatch_event_callback_routes_to_installed_tenant(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    handled: list[tuple[str, str]] = []

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            handled.append((self.tenant_id, turn.message_id))

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a,tenant_b")
    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_event_callback(_event_payload())

    assert service.install_queries == [("tenant_a", "T123"), ("tenant_b", "T123")]
    assert service.receipts == [("tenant_b", "T123", "Ev123")]
    assert service.statuses == ["processing", "processed"]
    assert handled == [("tenant_b", "slack_msg_70d65d026fdf17c18d4039bfc374fd18")]


async def test_enqueue_event_callback_resolves_tenant_before_durable_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    service = FakeSlackIntegrationService()
    enqueued: list[tuple[str, str, dict]] = []

    async def fake_enqueue(handler_name: str, *, tenant_id: str, bot_id, payload: dict) -> None:
        enqueued.append((handler_name, tenant_id, payload))

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a,tenant_b")
    monkeypatch.setattr(http_dispatcher, "enqueue_outbox", _outbox_capture(fake_enqueue))

    payload = _event_payload()
    await SlackHttpDispatcher(integration_service=service).enqueue_event_callback(payload)

    assert service.install_queries == [("tenant_a", "T123"), ("tenant_b", "T123")]
    assert enqueued == [(http_dispatcher.HANDLER_SLACK_EVENT_CALLBACK, "tenant_b", payload)]
    assert service.receipts == []
    assert service.statuses == []


async def test_event_callback_validation_warnings_match_for_enqueue_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a")
    expected_warnings = [
        (
            "Ignoring Slack event callback with mismatched team identity",
            {
                "event": "slack_http_team_mismatch",
                "data": {"payload_team_id": "T123", "turn_team_id": "T999"},
            },
        ),
        (
            "Ignoring Slack event callback without event_id",
            {
                "event": "slack_http_missing_event_id",
                "data": {"slack_team_id": "T123", "route": "message.im"},
            },
        ),
        (
            "Ignoring Slack event callback for uninstalled workspace",
            {
                "event": "slack_http_installation_not_found",
                "data": {"slack_team_id": "T123", "event_id": "Ev123", "tenant_id": None},
            },
        ),
    ]

    for method_name in ("enqueue_event_callback", "dispatch_event_callback"):
        warnings: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(http_dispatcher.logger, "warning", _capture_warning_to(warnings))
        dispatcher = SlackHttpDispatcher(integration_service=FakeSlackIntegrationService())

        mismatch_payload = deepcopy(_event_payload())
        mismatch_payload["event"]["team"] = "T999"
        await getattr(dispatcher, method_name)(mismatch_payload)

        missing_event_id_payload = deepcopy(_event_payload())
        missing_event_id_payload.pop("event_id")
        await getattr(dispatcher, method_name)(missing_event_id_payload)

        await getattr(dispatcher, method_name)(_event_payload())

        assert warnings == expected_warnings


async def test_dispatch_event_callback_reuses_verified_team_tenant_cache(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    handled: list[str] = []

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            handled.append(self.tenant_id)

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a,tenant_b")
    use_turn_handler_factory(_handler_factory(FakeTurnHandler))
    dispatcher = SlackHttpDispatcher(integration_service=service)

    await dispatcher.dispatch_event_callback(_event_payload())
    second_payload = _event_payload()
    second_payload["event_id"] = "Ev456"
    await dispatcher.dispatch_event_callback(second_payload)

    assert service.install_queries == [("tenant_a", "T123"), ("tenant_b", "T123"), ("tenant_b", "T123")]
    assert handled == ["tenant_b", "tenant_b"]


async def test_dispatch_event_callback_uses_explicit_tenant_without_scanning(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    handled: list[str] = []

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            handled.append(self.tenant_id)

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a,tenant_b")
    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_event_callback(
        _event_payload(),
        tenant_id="tenant_b",
    )

    assert service.install_queries == [("tenant_b", "T123")]
    assert service.receipts == [("tenant_b", "T123", "Ev123")]
    assert handled == ["tenant_b"]


async def test_dispatch_turn_restores_tenant_context(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    captured_contexts: list[str | None] = []
    turn = http_dispatcher.normalize_slack_event(_event_payload())
    assert turn is not None

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            captured_contexts.append(get_current_tenant())

    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_turn(
        tenant_id="tenant_b",
        turn=turn,
        slack_event_type="message",
        receipt_payload=_event_payload(),
    )

    assert captured_contexts == ["tenant_b"]
    assert get_current_tenant() is None


async def test_dispatch_turn_rejects_uninstalled_socket_team_before_receipt(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    handled: list[str] = []
    payload = _event_payload()
    payload["team_id"] = "T999"
    payload["event"]["team"] = "T999"
    turn = http_dispatcher.normalize_slack_event(payload)
    assert turn is not None

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            handled.append(turn.team_id)

    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_turn(
        tenant_id="tenant_b",
        turn=turn,
        slack_event_type="message",
        receipt_payload=payload,
    )

    assert service.install_queries == [("tenant_b", "T999")]
    assert service.receipts == []
    assert handled == []


async def test_dispatch_event_callback_dedupes_before_turn_handler(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService(dedupe_allows_processing=False)
    handled: list[str] = []

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            handled.append(turn.message_id)

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_b")
    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_event_callback(_event_payload())

    assert service.receipts == [("tenant_b", "T123", "Ev123")]
    assert service.statuses == []
    assert handled == []


async def test_dispatch_event_callback_marks_receipt_failed_when_turn_handler_raises(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()

    class FailingTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_turn(self, turn) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_b")
    use_turn_handler_factory(_handler_factory(FailingTurnHandler))

    with pytest.raises(RuntimeError, match="boom"):
        await SlackHttpDispatcher(integration_service=service).dispatch_event_callback(_event_payload())

    assert service.receipts == [("tenant_b", "T123", "Ev123")]
    assert service.statuses == ["processing", "failed"]
    assert service.error_infos[-1] == {"error": "boom", "type": "RuntimeError"}


async def test_event_callback_outbox_queues_the_turn_in_the_outbox_session(monkeypatch):
    from framework.services.slack_integration_service import DEFAULT_SLACK_BOT_ID
    from framework.slack import jobs

    captured = []
    outbox_session = object()

    async def queue(*, tenant_id, request, delivery_id, session):
        captured.append(
            (tenant_id, get_current_tenant(), request.bot_id, request.kind, request.payload, delivery_id, session)
        )

    monkeypatch.setattr(jobs, "queue_slack_turn", queue)
    payload = _event_payload()
    async with tenant_context("tenant_b"):
        await http_dispatcher._handle_slack_event_callback_outbox(
            {
                "tenant_id": "tenant_b",
                "bot_id": str(DEFAULT_SLACK_BOT_ID),
                "payload": payload,
            },
            session=outbox_session,
        )
    assert captured == [("tenant_b", "tenant_b", DEFAULT_SLACK_BOT_ID, "event", payload, "Ev123", outbox_session)]
    assert get_current_tenant() is None


async def test_event_callback_outbox_rejects_a_row_for_another_tenant(monkeypatch):
    from framework.services.slack_integration_service import DEFAULT_SLACK_BOT_ID
    from framework.slack import jobs

    async def queue(**_kwargs):
        raise AssertionError("a row for another tenant must not use this tenant's outbox session")

    monkeypatch.setattr(jobs, "queue_slack_turn", queue)
    async with tenant_context("tenant_a"):
        with pytest.raises(ValueError, match="worker's tenant"):
            await http_dispatcher._handle_slack_event_callback_outbox(
                {"tenant_id": "tenant_b", "bot_id": str(DEFAULT_SLACK_BOT_ID), "payload": _event_payload()},
                session=object(),
            )


async def test_dispatch_interactivity_routes_regenerate_action(
    monkeypatch: pytest.MonkeyPatch, use_turn_handler_factory: UseTurnHandlerFactory
) -> None:
    service = FakeSlackIntegrationService()
    handled: list[tuple[str, str]] = []
    target = SlackRegenerateRequest(
        team_id="T123",
        channel_id="C123",
        thread_ts="1737678000.123456",
        user_part_id="slack_msg_abc123",
    )

    class FakeTurnHandler:
        def __init__(self, *, tenant_id: str, slack_client, slack_client_factory):
            self.tenant_id = tenant_id

        async def handle_regenerate(self, action) -> None:
            handled.append((self.tenant_id, action.target.user_part_id))

    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_b")
    use_turn_handler_factory(_handler_factory(FakeTurnHandler))

    await SlackHttpDispatcher(integration_service=service).dispatch_interactivity(
        {
            "type": "block_actions",
            "team": {"id": "T123"},
            "channel": {"id": "C123"},
            "user": {"id": "U123"},
            "actions": [{"action_id": "slack_regenerate", "value": encode_regenerate_value(target)}],
        }
    )

    assert handled == [("tenant_b", "slack_msg_abc123")]


async def test_configured_slack_event_tenants_prefers_explicit_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_EVENT_TENANTS", "tenant_a tenant_b,tenant_a")
    monkeypatch.setenv("TENANT_NAMES", "ignored")

    assert configured_slack_event_tenants()[:2] == ["tenant_a", "tenant_b"]


async def test_mention_preference_blocks_ingress_and_rechecks_queued_delivery(
    monkeypatch, use_turn_handler_factory: UseTurnHandlerFactory
):
    service = FakeSlackIntegrationService()
    queued, handled = [], []
    payload = _event_payload()
    payload["event"].update(type="app_mention", channel="C123", text="<@U456> hello")
    payload["event"].pop("channel_type")

    async def capture_queue(handler_name, *, tenant_id, bot_id, payload):
        queued.append((handler_name, tenant_id, bot_id, payload))

    class Handler:
        async def handle_turn(self, turn):
            assert get_current_tenant() == "tenant_b"
            handled.append((turn.route, turn.event_id))

    monkeypatch.setattr(http_dispatcher, "enqueue_outbox", _outbox_capture(capture_queue))

    use_turn_handler_factory(lambda **_: Handler())
    dispatcher = SlackHttpDispatcher(integration_service=service)
    await dispatcher.enqueue_event_callback(payload, "tenant_b")
    assert queued == []
    assert handled == []

    service.bot_scopes = ["app_mentions:read"]
    await dispatcher.enqueue_event_callback(payload, "tenant_b")
    assert queued == [(http_dispatcher.HANDLER_SLACK_EVENT_CALLBACK, "tenant_b", service.bot_id, payload)]
    assert handled == []

    service.bot_scopes = []
    await dispatcher.dispatch_event_callback(queued[0][3], "tenant_b")
    assert handled == []
    assert service.receipts == []

    service.bot_scopes = ["app_mentions:read"]
    await dispatcher.dispatch_event_callback(queued[0][3], "tenant_b")
    assert handled == [("app_mention", "Ev123")]
    assert service.receipts == [("tenant_b", "T123", "Ev123")]
    assert service.statuses[-1] == "processed"


@pytest.mark.parametrize("bound", [False, True])
async def test_only_bound_channel_threads_enter_the_durable_queue(monkeypatch, bound):
    from unittest.mock import AsyncMock

    service = FakeSlackIntegrationService()
    service.get_thread_binding = AsyncMock(return_value=SimpleNamespace(conversation_id="conv1") if bound else None)
    queue = AsyncMock()
    monkeypatch.setattr(http_dispatcher, "enqueue_outbox", _outbox_capture(queue))
    payload = _event_payload()
    payload["event"].update(type="message", channel_type="channel", channel="C123", thread_ts="1700000000.1")
    await SlackHttpDispatcher(integration_service=service).enqueue_event_callback(payload, "tenant_b")
    assert queue.await_count == int(bound)
    service.get_thread_binding.assert_awaited_once_with(
        tenant_id="tenant_b",
        slack_team_id="T123",
        slack_channel_id="C123",
        slack_thread_ts="1700000000.1",
    )
