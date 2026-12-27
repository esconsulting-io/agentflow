"""Run-bound HMAC notifications delivered from the persistence outbox.

The terminal run CAS commits the delivery intent. This handler validates the
public destination, signs the exact canonical JSON bytes and posts without
following redirects. Transient transport failures consume its finite outbox
budget; exhaustion retains the encrypted intent for review. Plaintext payloads
are quarantined rather than delivered. Permanent remote rejection stops retry.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import json

import aiohttp

from agentflow_core.database.outbox_contract import TerminalOutboxError
from agentflow_core.execution.run_callback_registry import (
    CallbackSecretUndecryptableError,
    clear_legacy_run_callback,
    decrypt_run_callback_secret,
    read_callback_delivery,
    read_legacy_run_callback,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.outbox_service import (
    OutboxRetryPolicy,
    enqueue_outbox,
    register_outbox_handler,
    schedule_outbox_apply,
)
from agentflow_core.security.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    UrlHostResolutionError,
    assert_url_fetch_allowed,
)
from agentflow_core.utils.http_client import create_http_session
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import require_trimmed_str

logger = get_logger()

RUN_CALLBACK_HANDLER = "deliver_run_callback"


class PermanentCallbackRejection(Exception):
    """The receiver refused this delivery in a way that retrying cannot fix."""


CALLBACK_TIMEOUT_SECONDS = 10.0
CALLBACK_SIGNATURE_HEADER = "X-AgentFlow-Signature"
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

# These permanent 4xx responses stop delivery immediately. Transport errors,
# 408 and 429 consume the callback's finite retry budget, then park with the
# original encrypted intent retained for operator review.
_PERMANENT_CLIENT_ERRORS = frozenset({400, 401, 403, 404, 405, 409, 410, 413, 414, 415, 422, 451})


def canonical_callback_body(payload: Mapping[str, object]) -> bytes:
    """Serialize a callback body deterministically.

    Sorted keys and no incidental whitespace so the sender and any receiver
    that re-derives the signature agree byte for byte.
    """
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign_callback_body(secret: str, body: bytes) -> str:
    """Return the ``sha256=<hex>`` signature for *body* under *secret*."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def _deliver(url: str, secret: str, body: bytes) -> None:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "AgentFlow-Run-Callback",
        CALLBACK_SIGNATURE_HEADER: sign_callback_body(secret, body),
    }
    # Resolver, connector and session are built once per delivery rather than
    # per attempt: aiohttp does not close a user-supplied resolver when the
    # connector closes, so we own that lifecycle explicitly.
    resolver = PublicNetworkResolver()
    try:
        connector = aiohttp.TCPConnector(resolver=resolver)
        timeout = aiohttp.ClientTimeout(total=CALLBACK_TIMEOUT_SECONDS)
        async with (
            create_http_session(connector=connector, timeout=timeout) as session,
            session.post(url, data=body, headers=headers, allow_redirects=False) as response,
        ):
            if response.status in _REDIRECT_STATUSES:
                # Following a redirect would leave the SSRF guard behind, and
                # the destination is not what the caller registered. Retrying
                # re-hits the same redirect, so treat it as terminal
                # configuration rather than a transient fault.
                raise UnsafeUrlError(f"Callback URL redirected with status {response.status}")
            if response.status in _PERMANENT_CLIENT_ERRORS:
                raise PermanentCallbackRejection(f"Callback rejected with status {response.status}")
            if not 200 <= response.status < 300:
                # Anything else — 5xx, an unexpected 3xx, a 429 — is worth
                # another attempt, so let it propagate to the outbox. Note this
                # replaces `raise_for_status`, which treats 2xx-adjacent codes
                # like 304 as success and would have counted them delivered.
                response.raise_for_status()
                raise RuntimeError(f"Unexpected callback response status {response.status}")
    finally:
        await resolver.close()


async def deliver_run_callback(payload: JsonObject) -> None:
    """Outbox handler: POST a run's terminal outcome to its registered callback.

    Raises to let the outbox worker retry on a transient delivery failure.
    Returns without delivering when the destination is not safe to reach — a
    URL that resolves somewhere it should not is not going to become safe on
    the next attempt. A host DNS simply failed to answer for is the opposite
    case and is re-raised, so the outbox retries it.
    """
    if "callback_secret" in payload:
        # Keep the original outbox row parked for authorized review. Never send,
        # log, silently drop or copy a legacy plaintext credential into new work.
        raise TerminalOutboxError("Legacy plaintext callback payload requires operator review")
    url = require_trimmed_str(payload.get("callback_url"), "callback_url")
    body_payload = payload.get("body")
    if not isinstance(body_payload, dict):
        raise ValueError("Run callback payload must carry a 'body' object")
    secret_enc = require_trimmed_str(payload.get("callback_secret_enc"), "callback_secret_enc")
    run_id = require_trimmed_str(body_payload.get("run_id"), "body.run_id")
    try:
        secret = decrypt_run_callback_secret(run_id, secret_enc)
    except CallbackSecretUndecryptableError:
        logger.error(
            "Run callback secret does not decrypt; delivery dropped",
            event="run_callback.secret_undecryptable",
            data={"run_id": run_id},
        )
        safe_increment("run_callback.secret_undecryptable")
        return

    try:
        safe_url = await assert_url_fetch_allowed(url)
    except UrlHostResolutionError:
        # DNS failures are transient at both validation and connect time.
        safe_increment("run_callback.url_unresolved")
        raise
    except UnsafeUrlError as exc:
        logger.error(
            "Run callback URL rejected",
            event="run_callback.url_rejected",
            data={"run_id": body_payload.get("run_id"), "error": str(exc)},
        )
        safe_increment("run_callback.url_rejected")
        return

    try:
        await _deliver(safe_url, secret, canonical_callback_body(body_payload))
    except PermanentCallbackRejection as exc:
        # Dropped rather than retried. The receiver has told us it will never
        # accept this delivery, and the alternative is an outbox row that
        # consumes the bounded retry budget without making delivery possible.
        logger.error(
            "Run callback permanently rejected",
            event="run_callback.permanently_rejected",
            data={"run_id": body_payload.get("run_id"), "error": str(exc)},
        )
        safe_increment("run_callback.permanently_rejected")
        return
    except UrlHostResolutionError:
        safe_increment("run_callback.url_unresolved")
        raise
    except UnsafeUrlError as exc:
        logger.error(
            "Run callback delivery rejected",
            event="run_callback.delivery_rejected",
            data={"run_id": body_payload.get("run_id"), "error": str(exc)},
        )
        safe_increment("run_callback.delivery_rejected")
        return

    safe_increment("run_callback.delivered")
    logger.info(
        "Run callback delivered",
        event="run_callback.delivered",
        data={
            "run_id": body_payload.get("run_id"),
            "conversation_id": body_payload.get("conversation_id"),
            "run_status": body_payload.get("run_status"),
        },
    )


register_outbox_handler(RUN_CALLBACK_HANDLER, deliver_run_callback, retry_policy=OutboxRetryPolicy(12, True))


async def enqueue_run_completion_callback(
    *,
    run_id: str,
    conversation_id: str,
    message_id: str | None,
    run_status: str,
) -> bool:
    """Wake an atomic durable delivery, or enqueue an older Redis registration.

    Modern registration/terminal CAS already committed the stable outbox UUID.
    A failed/missing inline wake does not affect worker retries. The legacy-only
    branch below retains its earlier crash gap until old registrations drain.

    The body deliberately carries identifiers and status, not the answer. The
    receiver already has a way to read a finished turn — replaying the same
    ``message_id`` against the chat endpoint returns the terminal payload — so
    a notification lets it reuse that path verbatim instead of parsing a second
    representation of the same result that could drift from it. It also keeps
    conversation content out of both the callback body and the outbox row,
    and leaves the answer behind the receiver's normal authenticated read
    rather than pushing it to whatever URL was registered.
    """
    delivery = await read_callback_delivery(run_id)
    if delivery is not None:
        outbox_id, payload = delivery
        if outbox_id is not None and payload is not None:
            schedule_outbox_apply(outbox_id, RUN_CALLBACK_HANDLER, payload)
        return outbox_id is not None

    callback = await read_legacy_run_callback(run_id)
    if callback is None:
        return False

    # Validated only once a callback is known to be registered, not on the way
    # in. ``conversation_runs.message_id`` is legitimately null for runs the
    # framework starts itself (background follow-ups and the like), and those never
    # register a callback — checking earlier would reject a perfectly normal
    # run. Once we are about to deliver, though, it is load-bearing: receivers
    # correlate the callback back to whatever they parked using this value, so
    # a null here breaks correlation at the receiver rather than here. Raise
    # instead of shipping ``"message_id": null`` and letting them discover it.
    delivered_message_id = require_trimmed_str(message_id, "message_id")

    secret_field = {"callback_secret_enc": require_trimmed_str(callback.get("secret_enc"), "secret_enc")}

    await enqueue_outbox(
        RUN_CALLBACK_HANDLER,
        {
            "callback_url": callback["url"],
            **secret_field,
            "body": {
                "run_id": run_id,
                "conversation_id": conversation_id,
                "message_id": delivered_message_id,
                "run_status": run_status,
            },
        },
    )
    # Cleared only once the outbox row is durable, so a failure above leaves the
    # registration intact for a later attempt rather than stranding the run.
    await clear_legacy_run_callback(run_id)
    return True
