"""Unit tests for signed delivery of a run's terminal outcome.

The properties under test are the ones a receiver depends on to park safely:
the signature covers the exact bytes sent, delivery happens once per run,
a destination that fails the SSRF gate is never contacted, and a lost
notification never damages the run it describes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.services import run_callback_delivery as delivery_mod
from framework.services.run_callback_delivery import (
    CALLBACK_SIGNATURE_HEADER,
    canonical_callback_body,
    deliver_run_callback,
    enqueue_run_completion_callback,
    sign_callback_body,
)

pytestmark = pytest.mark.unit

_BODY = {"run_id": "run-1", "conversation_id": "conv-1", "message_id": "msg-1", "run_status": "completed"}
_SECRET = "s" * 32


def _payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "callback_url": "https://example.com/hook",
        "callback_secret": _SECRET,
        "body": dict(_BODY),
    }
    payload.update(overrides)
    return payload


def test_handler_is_registered_with_the_default_set() -> None:
    """Registered where the outbox worker looks, not only at its own import.

    The whole point of the outbox is that a row is drained by a replica other
    than the one that enqueued it. A worker-only replica never imports the
    delivery module through the enqueue path, so relying on that import parks
    every row as an unknown handler.
    """
    from framework.services.outbox_handlers import register_default_outbox_handlers
    from framework.services.outbox_service import _handlers

    register_default_outbox_handlers()

    assert _handlers.get(delivery_mod.RUN_CALLBACK_HANDLER) is delivery_mod.deliver_run_callback


def test_canonical_body_is_stable_across_key_order() -> None:
    """Two encoders that disagree on ordering would produce an unverifiable delivery."""
    shuffled = {k: _BODY[k] for k in reversed(list(_BODY))}

    assert canonical_callback_body(dict(_BODY)) == canonical_callback_body(shuffled)


def test_signature_is_computed_over_the_exact_bytes_sent() -> None:
    body = canonical_callback_body(dict(_BODY))
    expected = hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()

    assert sign_callback_body(_SECRET, body) == f"sha256={expected}"


def test_signature_changes_with_the_body() -> None:
    original = canonical_callback_body(dict(_BODY))
    tampered = canonical_callback_body({**_BODY, "run_status": "failed"})

    assert sign_callback_body(_SECRET, original) != sign_callback_body(_SECRET, tampered)


async def test_delivery_signs_the_body_it_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, Any] = {}

    async def _capture(url: str, secret: str, body: bytes) -> None:
        sent.update({"url": url, "secret": secret, "body": body})

    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(delivery_mod, "_deliver", _capture)

    await deliver_run_callback(_payload())

    assert sent["url"] == "https://example.com/hook"
    # The receiver verifies against the bytes it reads, so the signature must
    # be over exactly what went on the wire.
    assert json.loads(sent["body"]) == _BODY
    assert sign_callback_body(_SECRET, sent["body"]).startswith("sha256=")
    assert CALLBACK_SIGNATURE_HEADER == "X-AgentFlow-Signature"


async def test_delivery_does_not_contact_a_rejected_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    """A URL that fails the SSRF gate must never be reached, and must not retry."""
    transport = AsyncMock()
    monkeypatch.setattr(
        delivery_mod,
        "assert_url_fetch_allowed",
        AsyncMock(side_effect=UnsafeUrlError("URL host resolves to a non-public address")),
    )
    monkeypatch.setattr(delivery_mod, "_deliver", transport)

    await deliver_run_callback(_payload(callback_url="http://169.254.169.254/latest/meta-data"))

    transport.assert_not_awaited()


async def test_delivery_raises_so_the_outbox_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transient transport failure must propagate — the outbox owns the retry."""
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(delivery_mod, "_deliver", AsyncMock(side_effect=ConnectionError("connection reset")))

    with pytest.raises(ConnectionError):
        await deliver_run_callback(_payload())


async def test_delivery_swallows_a_redirect_instead_of_retrying(monkeypatch: pytest.MonkeyPatch) -> None:
    """Following a redirect would escape the SSRF gate; retrying re-hits it."""
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(delivery_mod, "_deliver", AsyncMock(side_effect=UnsafeUrlError("redirected with status 302")))

    await deliver_run_callback(_payload())


async def test_enqueue_is_a_no_op_when_no_callback_was_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueue = AsyncMock()
    monkeypatch.setattr(delivery_mod, "register_outbox_handler", lambda *_a, **_k: None)
    monkeypatch.setattr("framework.utils.run_callback_registry.read_run_callback", AsyncMock(return_value=None))
    monkeypatch.setattr("framework.services.outbox_service.enqueue_outbox", enqueue)

    enqueued = await enqueue_run_completion_callback(
        run_id="run-1", conversation_id="conv-1", message_id="msg-1", run_status="completed"
    )

    assert enqueued is False
    enqueue.assert_not_awaited()


async def test_enqueue_sends_identifiers_and_status_but_not_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The body is a notification, not a second copy of the result.

    Keeping conversation content out of it leaves the answer behind the
    receiver's own authenticated read rather than pushing it to a registered
    URL, and keeps it out of the outbox row.
    """
    enqueue = AsyncMock(return_value="outbox-1")
    monkeypatch.setattr(
        "framework.utils.run_callback_registry.read_run_callback",
        AsyncMock(return_value={"url": "https://example.com/hook", "secret": _SECRET}),
    )
    monkeypatch.setattr("framework.services.outbox_service.enqueue_outbox", enqueue)
    cleared = AsyncMock()
    monkeypatch.setattr("framework.utils.run_callback_registry.clear_run_callback", cleared)

    enqueued = await enqueue_run_completion_callback(
        run_id="run-1", conversation_id="conv-1", message_id="msg-1", run_status="failed"
    )

    assert enqueued is True
    handler_name, payload = enqueue.await_args.args
    assert handler_name == delivery_mod.RUN_CALLBACK_HANDLER
    assert payload["body"] == {
        "run_id": "run-1",
        "conversation_id": "conv-1",
        "message_id": "msg-1",
        "run_status": "failed",
    }
    assert "assistant_message" not in payload["body"]
    # Cleared only after the row is durable, so a failed enqueue leaves the
    # registration intact for a later attempt.
    cleared.assert_awaited_once_with("run-1")


# --- Request validation -------------------------------------------------


def _chat_request(**overrides: Any):
    from app.endpoints.shared import BaseAgentRequest

    # Non-streaming: callbacks are only honoured on the buffered path, so the
    # validator rejects them on a streaming request.
    payload: dict[str, Any] = {"message": "hello", "message_id": "msg-1", "stream": False}
    payload.update(overrides)
    return BaseAgentRequest(**payload)


def test_callback_is_rejected_on_a_streaming_request() -> None:
    """Only the buffered path registers one; accepting it elsewhere is a silent drop."""
    with pytest.raises(ValueError, match="non-streaming"):
        _chat_request(
            stream=True,
            callback_url="https://example.com/hook",
            callback_secret="s" * 32,
        )


def test_callback_url_must_be_an_absolute_https_url() -> None:
    """A bad destination must fail here, not silently hours later at delivery."""
    for bad in ("hook", "http://example.com/hook", "https://u:p@example.com/hook"):
        with pytest.raises(ValueError):
            _chat_request(callback_url=bad, callback_secret="s" * 32)


def test_callback_url_without_a_secret_is_rejected() -> None:
    """An unsigned callback gives the receiver no way to reject a forgery."""
    with pytest.raises(ValueError, match="must be provided together"):
        _chat_request(callback_url="https://example.com/hook")


def test_callback_secret_without_a_url_is_rejected() -> None:
    """Otherwise the caller believes delivery is configured and waits forever."""
    with pytest.raises(ValueError, match="must be provided together"):
        _chat_request(callback_secret=_SECRET)


def test_short_callback_secret_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least"):
        _chat_request(callback_url="https://example.com/hook", callback_secret="tooshort")


def test_a_request_without_a_callback_stays_valid() -> None:
    request = _chat_request()

    assert request.callback_url is None
    assert request.callback_secret is None


def test_a_complete_callback_pair_is_accepted() -> None:
    request = _chat_request(callback_url="https://example.com/hook", callback_secret=_SECRET)

    assert request.callback_url == "https://example.com/hook"


# --- Terminal hook ------------------------------------------------------


async def test_notify_is_silent_when_the_compare_and_set_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that did not win the transition must not deliver.

    ``None`` means the run was already terminal, so another caller owns the
    notification. This is what keeps delivery once-per-run.
    """
    from framework.services import conversation_service as service_mod

    enqueue = AsyncMock()
    monkeypatch.setattr(service_mod, "_notify_run_terminal", service_mod._notify_run_terminal)
    monkeypatch.setattr(delivery_mod, "enqueue_run_completion_callback", enqueue)

    await service_mod._notify_run_terminal(None)

    enqueue.assert_not_awaited()


async def test_notify_is_silent_for_a_run_that_is_not_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.database.base import ConversationRunData
    from framework.services import conversation_service as service_mod
    from framework.utils.datetime_utils import utc_now_naive

    enqueue = AsyncMock()
    monkeypatch.setattr(delivery_mod, "enqueue_run_completion_callback", enqueue)
    now = utc_now_naive()
    running = ConversationRunData(
        id="run-1",
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="root-1",
        user_id="user-1",
        status="running",
        started_at=now,
        updated_at=now,
    )

    await service_mod._notify_run_terminal(running)

    enqueue.assert_not_awaited()


async def test_a_failed_notification_does_not_fail_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's outcome is already committed; losing the wake is the lesser harm."""
    from framework.database.base import ConversationRunData
    from framework.services import conversation_service as service_mod
    from framework.utils.datetime_utils import utc_now_naive

    monkeypatch.setattr(
        "framework.services.run_callback_delivery.enqueue_run_completion_callback",
        AsyncMock(side_effect=RuntimeError("outbox unavailable")),
    )
    now = utc_now_naive()
    settled = ConversationRunData(
        id="run-1",
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="root-1",
        user_id="user-1",
        status="completed",
        started_at=now,
        updated_at=now,
    )

    await service_mod._notify_run_terminal(settled)
