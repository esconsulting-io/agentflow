"""Unit tests for signed delivery of a run's terminal outcome.

The properties under test are the ones a receiver depends on to park safely:
the signature covers the exact bytes sent, delivery happens once per run,
a destination that fails the SSRF gate is never contacted, and a lost
notification never damages the run it describes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

from framework.database.base import ConversationRunData
from framework.execution import run_callback_registry as registry_mod
from framework.security.url_safety import (
    UnsafeUrlError,
    UrlHostResolutionError,
    UrlHostResolutionTimeoutError,
)
from framework.services import run_callback_delivery as delivery_mod
from framework.services.run_callback_delivery import (
    CALLBACK_SIGNATURE_HEADER,
    canonical_callback_body,
    deliver_run_callback,
    enqueue_run_completion_callback,
    sign_callback_body,
)
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service

_BODY = {"run_id": "run-1", "conversation_id": "conv-1", "message_id": "msg-1", "run_status": "completed"}
_SECRET = "s" * 32


@pytest.fixture(autouse=True)
def _encryption_key_without_stored_deliveries(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(registry_mod, "read_callback_delivery", AsyncMock(return_value=None))
    monkeypatch.setattr(delivery_mod, "read_callback_delivery", AsyncMock(return_value=None))
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()


def _payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "callback_url": "https://example.com/hook",
        "callback_secret_enc": get_encryption_service().encrypt(_SECRET, associated_data=b"run-1"),
        "body": dict(_BODY),
    }
    payload.update(overrides)
    return payload


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


async def _registered_outbox_payload(monkeypatch: pytest.MonkeyPatch, *, run_id: str = "run-1") -> dict[str, Any]:
    """Register a callback for *run_id* and return the outbox payload its terminal transition enqueues."""
    redis = _FakeRedis()
    redis.store[registry_mod._key(run_id)] = json.dumps(
        {
            "url": "https://example.com/hook",
            "secret_enc": get_encryption_service().encrypt(_SECRET, associated_data=run_id.encode()),
        }
    )
    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(return_value=redis))
    enqueue = AsyncMock(return_value="outbox-1")
    monkeypatch.setattr("framework.services.run_callback_delivery.enqueue_outbox", enqueue)

    assert await enqueue_run_completion_callback(
        run_id=run_id, conversation_id="conv-1", message_id="msg-1", run_status="completed"
    )
    _handler_name, payload = enqueue.await_args.args
    return payload


def _run(**overrides: Any) -> ConversationRunData:
    now = utc_now_aware()
    fields: dict[str, Any] = {
        "id": "run-1",
        "conversation_id": "conv-1",
        "message_id": "msg-1",
        "root_call_id": "root-1",
        "user_id": "user-1",
        "status": "completed",
        "started_at": now,
        "updated_at": now,
    }
    fields.update(overrides)
    return ConversationRunData(**fields)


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


async def test_a_registered_secret_reaches_the_outbox_encrypted_and_signs_with_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = await _registered_outbox_payload(monkeypatch)

    assert set(payload) == {"callback_url", "callback_secret_enc", "body"}
    assert _SECRET not in json.dumps(payload)

    calls, _closed = _fake_transport(monkeypatch, 200)
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))

    await deliver_run_callback(payload)

    assert len(calls) == 1
    expected = hmac.new(_SECRET.encode(), calls[0]["data"], hashlib.sha256).hexdigest()
    assert calls[0]["headers"][CALLBACK_SIGNATURE_HEADER] == f"sha256={expected}"


async def test_a_secret_bound_to_another_run_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ciphertext moved onto another run's delivery fails closed instead of signing it."""
    counted: list[str] = []
    payload = await _registered_outbox_payload(monkeypatch, run_id="run-2")
    payload["body"] = dict(_BODY)
    transport = AsyncMock()
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(delivery_mod, "_deliver", transport)
    monkeypatch.setattr(delivery_mod, "safe_increment", lambda name, *_args, **_kwargs: counted.append(name))

    await deliver_run_callback(payload)

    transport.assert_not_awaited()
    assert counted == ["run_callback.secret_undecryptable"]


async def test_a_secret_under_a_different_key_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _payload()
    monkeypatch.setenv("ENCRYPTION_KEY", "1" * 64)
    get_encryption_service.cache_clear()
    transport = AsyncMock()
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(delivery_mod, "_deliver", transport)

    await deliver_run_callback(payload)

    transport.assert_not_awaited()


async def test_plaintext_registration_is_refused_without_clearing_or_copying_it(monkeypatch):
    redis = _FakeRedis()
    original = json.dumps({"url": "https://example.com/hook", "secret": _SECRET})
    redis.store[registry_mod._key("run-1")] = original
    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(return_value=redis))
    enqueue = AsyncMock()
    monkeypatch.setattr("framework.services.run_callback_delivery.enqueue_outbox", enqueue)
    assert (
        await enqueue_run_completion_callback(
            run_id="run-1", conversation_id="conv-1", message_id="msg-1", run_status="completed"
        )
        is False
    )
    enqueue.assert_not_awaited()
    assert redis.store[registry_mod._key("run-1")] == original


@pytest.mark.parametrize("mixed", [False, True])
async def test_plaintext_outbox_payload_requires_review_and_is_never_sent(monkeypatch, mixed):
    transport = AsyncMock()
    monkeypatch.setattr(delivery_mod, "_deliver", transport)
    payload = _payload(callback_secret=_SECRET)
    if not mixed:
        del payload["callback_secret_enc"]
    original = dict(payload)
    with pytest.raises(delivery_mod.TerminalOutboxError, match="operator review") as error:
        await deliver_run_callback(payload)
    assert _SECRET not in str(error.value)
    assert payload == original
    transport.assert_not_awaited()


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


async def test_an_unresolvable_host_is_retried_rather_than_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS failing to answer is transient; dropping the delivery for it is not.

    This is the one rejection in the SSRF gate that says nothing about whether
    the destination is allowed. Swallowing it — as every other UnsafeUrlError
    is swallowed — means a momentary resolver blip silently costs a parked
    caller its entire deadline.
    """
    transport = AsyncMock()
    monkeypatch.setattr(
        delivery_mod,
        "assert_url_fetch_allowed",
        AsyncMock(side_effect=UrlHostResolutionError("URL host could not be resolved")),
    )
    monkeypatch.setattr(delivery_mod, "_deliver", transport)

    with pytest.raises(UrlHostResolutionError):
        await deliver_run_callback(_payload())

    transport.assert_not_awaited()


async def test_a_resolver_blip_at_connect_time_is_also_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """The destination is re-resolved when the socket opens, so it can fail there too."""
    monkeypatch.setattr(delivery_mod, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(
        delivery_mod,
        "_deliver",
        AsyncMock(side_effect=UrlHostResolutionTimeoutError("URL host resolution timed out")),
    )

    with pytest.raises(UrlHostResolutionError):
        await deliver_run_callback(_payload())


# --- _deliver's own response handling -----------------------------------
#
# Exercised against the real function rather than a stubbed ``_deliver``.
# Stubbing it only ever tested the handler's except clauses; the status
# classification itself — which is what decides retry vs. drop vs. success —
# was never executed.


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(request_info=None, history=(), status=self.status)

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse, calls: list[dict[str, Any]]) -> None:
        self._response = response
        self._calls = calls

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    def post(self, url: str, *, data: bytes, headers: dict[str, str], allow_redirects: bool) -> _FakeResponse:
        self._calls.append({"url": url, "data": data, "headers": headers, "allow_redirects": allow_redirects})
        return self._response


def _fake_transport(monkeypatch: pytest.MonkeyPatch, status: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Point ``_deliver`` at a fake aiohttp that answers with *status*."""
    calls: list[dict[str, Any]] = []
    closed: list[str] = []

    class _FakeResolver:
        async def close(self) -> None:
            closed.append("resolver")

    monkeypatch.setattr(delivery_mod, "PublicNetworkResolver", _FakeResolver)
    monkeypatch.setattr(
        delivery_mod,
        "aiohttp",
        SimpleNamespace(
            TCPConnector=lambda **_kwargs: object(),
            ClientTimeout=lambda **_kwargs: object(),
            ClientSession=lambda **_kwargs: _FakeSession(_FakeResponse(status), calls),
        ),
    )
    return calls, closed


async def test_deliver_posts_the_signed_bytes_without_following_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, closed = _fake_transport(monkeypatch, 200)
    body = canonical_callback_body(dict(_BODY))

    await delivery_mod._deliver("https://example.com/hook", _SECRET, body)

    assert len(calls) == 1
    assert calls[0]["data"] is body
    assert calls[0]["headers"][CALLBACK_SIGNATURE_HEADER] == sign_callback_body(_SECRET, body)
    # Following one would leave the SSRF guard behind and deliver somewhere the
    # caller never registered.
    assert calls[0]["allow_redirects"] is False
    assert closed == ["resolver"]


@pytest.mark.parametrize("redirect_status", [301, 302, 303, 307, 308])
async def test_deliver_treats_a_redirect_as_terminal(
    monkeypatch: pytest.MonkeyPatch,
    redirect_status: int,
) -> None:
    _fake_transport(monkeypatch, redirect_status)

    with pytest.raises(UnsafeUrlError):
        await delivery_mod._deliver("https://example.com/hook", _SECRET, b"{}")


@pytest.mark.parametrize("client_error", [400, 401, 403, 404, 410, 422])
async def test_deliver_treats_a_permanent_client_error_as_terminal(
    monkeypatch: pytest.MonkeyPatch,
    client_error: int,
) -> None:
    """These never become 2xx by waiting, and the outbox has no attempt ceiling.

    Retrying one means an immortal row holding this run's signing secret.
    """
    _fake_transport(monkeypatch, client_error)

    with pytest.raises(delivery_mod.PermanentCallbackRejection):
        await delivery_mod._deliver("https://example.com/hook", _SECRET, b"{}")


@pytest.mark.parametrize("retryable_status", [408, 429, 500, 502, 503])
async def test_deliver_lets_a_retryable_status_propagate(
    monkeypatch: pytest.MonkeyPatch,
    retryable_status: int,
) -> None:
    """408 and 429 are explicitly 'try again', and 5xx may well succeed next time."""
    _fake_transport(monkeypatch, retryable_status)

    with pytest.raises(Exception) as excinfo:
        await delivery_mod._deliver("https://example.com/hook", _SECRET, b"{}")

    assert not isinstance(excinfo.value, delivery_mod.PermanentCallbackRejection)


async def test_deliver_does_not_count_a_304_as_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    """``raise_for_status`` passes 304, so it would have been treated as success."""
    _fake_transport(monkeypatch, 304)

    with pytest.raises(RuntimeError, match="Unexpected callback response status 304"):
        await delivery_mod._deliver("https://example.com/hook", _SECRET, b"{}")


async def test_deliver_accepts_any_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_transport(monkeypatch, 204)

    await delivery_mod._deliver("https://example.com/hook", _SECRET, b"{}")


async def test_enqueue_is_a_no_op_when_no_callback_was_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueue = AsyncMock()
    monkeypatch.setattr(delivery_mod, "register_outbox_handler", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "framework.services.run_callback_delivery.read_legacy_run_callback", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("framework.services.run_callback_delivery.enqueue_outbox", enqueue)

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
        "framework.services.run_callback_delivery.read_legacy_run_callback",
        AsyncMock(return_value={"url": "https://example.com/hook", "secret_enc": "ciphertext"}),
    )
    monkeypatch.setattr("framework.services.run_callback_delivery.enqueue_outbox", enqueue)
    cleared = AsyncMock()
    monkeypatch.setattr("framework.services.run_callback_delivery.clear_legacy_run_callback", cleared)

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


async def test_enqueue_refuses_to_deliver_a_null_message_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Receivers correlate on message_id, so a null breaks correlation at the receiver.

    Failing here names the problem at its source instead of shipping
    ``"message_id": null`` and leaving the consumer to work out why nothing
    matches the instance it parked.
    """
    enqueue = AsyncMock()
    monkeypatch.setattr(
        "framework.services.run_callback_delivery.read_legacy_run_callback",
        AsyncMock(return_value={"url": "https://example.com/hook", "secret_enc": "ciphertext"}),
    )
    monkeypatch.setattr("framework.services.run_callback_delivery.enqueue_outbox", enqueue)

    with pytest.raises(ValueError, match="message_id"):
        await enqueue_run_completion_callback(
            run_id="run-1", conversation_id="conv-1", message_id=None, run_status="completed"
        )

    enqueue.assert_not_awaited()


async def test_enqueue_ignores_a_null_message_id_when_no_callback_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs the framework starts itself have no message_id and never register one.

    The contract applies to what gets delivered, so checking it before the
    registry lookup would reject a perfectly normal goal follow-up run.
    """
    monkeypatch.setattr(
        "framework.services.run_callback_delivery.read_legacy_run_callback", AsyncMock(return_value=None)
    )

    assert (
        await enqueue_run_completion_callback(
            run_id="run-1", conversation_id="conv-1", message_id=None, run_status="completed"
        )
        is False
    )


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


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "cancelled"])
async def test_a_terminal_run_enqueues_its_delivery(
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: str,
) -> None:
    """The positive path: reaching a terminal status must queue the callback.

    Every other test around ``_notify_run_terminal`` asserts that it stays
    *silent* — a lost compare-and-set, a still-running run, an enqueue that
    raised. All of those keep passing if the enqueue call is deleted outright,
    which is the one mutation that breaks the whole feature. This is the test
    that fails for it.

    Parametrised over all three terminal statuses because a receiver parks on
    the run finishing, not on it succeeding: silently skipping ``failed`` or
    ``cancelled`` would leave it parked forever on exactly the runs it most
    needs to hear about.
    """
    from framework.services import conversation_service as service_mod

    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr(service_mod, "enqueue_run_completion_callback", enqueue)

    await service_mod._notify_run_terminal(_run(status=terminal_status))

    enqueue.assert_awaited_once_with(
        run_id="run-1",
        conversation_id="conv-1",
        message_id="msg-1",
        run_status=terminal_status,
    )


async def test_notify_is_silent_when_the_compare_and_set_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that did not win the transition must not deliver.

    ``None`` means the run was already terminal, so another caller owns the
    notification. This is what keeps delivery once-per-run.
    """
    from framework.services import conversation_service as service_mod

    enqueue = AsyncMock()
    monkeypatch.setattr(service_mod, "enqueue_run_completion_callback", enqueue)

    await service_mod._notify_run_terminal(None)

    enqueue.assert_not_awaited()


async def test_notify_is_silent_for_a_run_that_is_not_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import conversation_service as service_mod

    enqueue = AsyncMock()
    monkeypatch.setattr(service_mod, "enqueue_run_completion_callback", enqueue)

    await service_mod._notify_run_terminal(_run(status="running"))

    enqueue.assert_not_awaited()


async def test_a_failed_notification_does_not_fail_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's outcome is already committed; losing the wake is the lesser harm."""
    from framework.services import conversation_service as service_mod

    enqueue = AsyncMock(side_effect=RuntimeError("outbox unavailable"))
    monkeypatch.setattr(service_mod, "enqueue_run_completion_callback", enqueue)

    await service_mod._notify_run_terminal(_run())

    # Assert the attempt happened, not merely that nothing propagated. Without
    # this the test passes just as happily when no enqueue is ever attempted,
    # which is the failure it is supposed to rule out.
    enqueue.assert_awaited_once()


# --- Endpoint wiring ----------------------------------------------------
#
# The request model and the registry were both covered; the step that connects
# them was not. That gap is why the direct sub-agent surface accepted the
# fields and registered nothing for as long as it did.


def _callback_request(**overrides: Any):
    from app.endpoints.shared import BaseAgentRequest

    payload: dict[str, Any] = {
        "message": "hello",
        "message_id": "msg-1",
        "stream": False,
        "callback_url": "https://example.com/hook",
        "callback_secret": _SECRET,
    }
    payload.update(overrides)
    return BaseAgentRequest(**payload)


async def test_a_chat_turn_registers_its_callback_against_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import agent_start_service as execution_mod

    register = AsyncMock(return_value=True)
    monkeypatch.setattr(execution_mod, "register_run_callback", register)

    registered = await execution_mod._register_completion_callback(_callback_request(), "run-1")

    assert registered is True
    register.assert_awaited_once_with("run-1", url="https://example.com/hook", secret=_SECRET)


async def test_a_turn_without_a_callback_registers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import agent_start_service as execution_mod
    from app.endpoints.shared import BaseAgentRequest

    register = AsyncMock()
    monkeypatch.setattr(execution_mod, "register_run_callback", register)

    plain = BaseAgentRequest(message="hello", message_id="msg-1", stream=False)
    registered = await execution_mod._register_completion_callback(plain, "run-1")

    assert registered is False
    register.assert_not_awaited()


async def test_a_turn_with_no_run_row_refuses_the_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing to register against, so the caller must hear it now, not at its deadline."""
    from fastapi import HTTPException

    from app import agent_start_service as execution_mod

    register = AsyncMock()
    monkeypatch.setattr(execution_mod, "register_run_callback", register)

    with pytest.raises(HTTPException) as raised:
        await execution_mod._register_completion_callback(_callback_request(), None)

    assert raised.value.status_code == 503
    assert "run could not be recorded" in raised.value.detail
    register.assert_not_awaited()


async def test_a_failed_registration_refuses_the_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """A requested callback never degrades to a blocking answer."""
    from fastapi import HTTPException

    from app import agent_start_service as execution_mod

    monkeypatch.setattr(execution_mod, "register_run_callback", AsyncMock(return_value=False))

    with pytest.raises(HTTPException) as raised:
        await execution_mod._register_completion_callback(_callback_request(), "run-1")

    assert raised.value.status_code == 503
    assert "could not be registered" in raised.value.detail


def test_sub_agent_calls_reject_the_callback_fields() -> None:
    """This surface starts a run but never registers a callback for it.

    Inheriting the fields from BaseAgentRequest meant it accepted the pair,
    validated it, ran the turn, and delivered nothing — a caller parked on that
    callback would wait out its whole deadline. Rejecting is the honest answer
    until the surface actually registers one.
    """
    from app.endpoints.shared import SubAgentCallRequest

    for field, value in (("callback_url", "https://example.com/hook"), ("callback_secret", _SECRET)):
        with pytest.raises(ValueError, match="not supported for sub-agent calls"):
            SubAgentCallRequest(message="hello", message_id="msg-1", stream=False, **{field: value})

    # The surface itself still works without them.
    assert SubAgentCallRequest(message="hello", message_id="msg-1", stream=False).callback_url is None


# --- Accepted (202) response --------------------------------------------


def test_no_accepted_builder_when_nothing_was_registered() -> None:
    """No callback means the caller is still reading this response for the answer."""
    from app import agent_start_service as execution_mod

    assert (
        execution_mod._accepted_chat_response_builder(registered=False, conversation_id="conv-1", run_id="run-1")
        is None
    )


async def test_accepted_response_carries_the_ids_the_caller_needs() -> None:
    from app import agent_start_service as execution_mod

    builder = execution_mod._accepted_chat_response_builder(registered=True, conversation_id="conv-1", run_id="run-1")
    assert builder is not None

    response = await builder()

    assert response.model_dump() == {
        "conversation_id": "conv-1",
        "run_id": "run-1",
        "run_status": "running",
    }


@pytest.mark.parametrize("http_delivery", [False, True])
async def test_a_registered_callback_returns_accepted_run_without_waiting_for_the_run(
    monkeypatch: pytest.MonkeyPatch,
    http_delivery: bool,
) -> None:
    """Supplying a callback is the caller saying it will not hold the request open.

    The run must still complete detached: the shielded execution task owns run
    finalization, dedup-lock release, and error persistence, so returning early
    must hand off rather than abandon.
    """
    from app import agent_start_service as execution_mod
    from app.endpoints.detached_stream import agent_turn_http_response
    from framework.streaming.run_contract import CallbackChatAccepted

    started = asyncio.Event()
    finished = asyncio.Event()

    async def _fake_execution(**_kwargs: Any) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(0)
        finished.set()
        return {"status": "completed"}

    monkeypatch.setattr(execution_mod, "_execute_non_stream_run", _fake_execution)

    lifecycle = execution_mod._ExecutionLifecycle(tenant_name="tenant-1")
    lifecycle.run_id = "run-1"
    lifecycle.runtime_call_id = "root-1"

    response = await execution_mod._execute_prepared_run(
        delivery=agent_turn_http_response if http_delivery else None,
        lifecycle=lifecycle,
        conversation_id="conv-1",
        message_id="msg-1",
        user_id="user-1",
        tenant_name="tenant-1",
        agent_id="agent-1",
        stream=False,
        surface="chat",
        event_generator=None,
        schedule_memory=False,
        persist_error_on_failure=True,
        build_non_stream_response=AsyncMock(),
        detached_description="test detached chat",
        build_accepted_response=execution_mod._accepted_chat_response_builder(
            registered=True, conversation_id="conv-1", run_id="run-1"
        ),
    )

    if http_delivery:
        assert response.status_code == 202
        assert json.loads(response.body) == {"run_id": "run-1", "conversation_id": "conv-1", "run_status": "running"}
    else:
        assert response == CallbackChatAccepted(run_id="run-1", conversation_id="conv-1", run_status="running")
    # Handed off, so the request's own except ladder will not finalize the run
    # or free the dedup lease out from under the still-running turn.
    assert lifecycle.handed_off is True

    # The response came back before the execution task had even been scheduled
    # — that is the whole point — and the run still completes afterwards.
    assert not started.is_set()
    await asyncio.wait_for(finished.wait(), timeout=1)


async def test_the_accepted_path_wins_over_the_automated_in_progress_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An automated caller that also registered a callback is not reading this response."""
    from app import agent_start_service as execution_mod

    monkeypatch.setattr(execution_mod, "_execute_non_stream_run", AsyncMock(return_value={}))
    in_progress = AsyncMock(return_value={"run_status": "running", "from": "in_progress"})

    lifecycle = execution_mod._ExecutionLifecycle(tenant_name="tenant-1")
    lifecycle.run_id = "run-1"
    lifecycle.runtime_call_id = "root-1"

    response = await execution_mod._execute_prepared_run(
        lifecycle=lifecycle,
        conversation_id="conv-1",
        message_id="msg-1",
        user_id="user-1",
        tenant_name="tenant-1",
        agent_id="agent-1",
        stream=False,
        surface="chat",
        event_generator=None,
        schedule_memory=False,
        persist_error_on_failure=True,
        build_non_stream_response=AsyncMock(),
        detached_description="test detached chat",
        build_in_progress_response=in_progress,
        build_accepted_response=execution_mod._accepted_chat_response_builder(
            registered=True, conversation_id="conv-1", run_id="run-1"
        ),
    )

    assert response.run_id == "run-1" and response.run_status == "running"
    in_progress.assert_not_awaited()


async def test_a_turn_without_a_callback_still_blocks_for_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Today's behaviour must be untouched for every caller that did not opt in."""
    from app import agent_start_service as execution_mod

    monkeypatch.setattr(
        execution_mod,
        "_execute_non_stream_run",
        AsyncMock(return_value={"run_status": "completed", "message": "the answer"}),
    )

    lifecycle = execution_mod._ExecutionLifecycle(tenant_name="tenant-1")
    lifecycle.run_id = "run-1"
    lifecycle.runtime_call_id = "root-1"

    response = await execution_mod._execute_prepared_run(
        lifecycle=lifecycle,
        conversation_id="conv-1",
        message_id="msg-1",
        user_id="user-1",
        tenant_name="tenant-1",
        agent_id="agent-1",
        stream=False,
        surface="chat",
        event_generator=None,
        schedule_memory=False,
        persist_error_on_failure=True,
        build_non_stream_response=AsyncMock(),
        detached_description="test detached chat",
    )

    assert response == {"run_status": "completed", "message": "the answer"}
