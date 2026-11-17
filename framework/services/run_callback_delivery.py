"""HMAC-signed delivery of a run's terminal outcome to its caller.

Registered as an outbox handler rather than posted inline from the terminal
transition, for three reasons:

* **Durability.** The failure this whole feature exists to solve is a caller
  waiting forever on a run whose result never arrived. Posting inline
  reintroduces it one layer up: a process that dies between finalising the run
  and completing the POST loses the delivery, and a caller that has stopped
  polling would wait indefinitely. An outbox row commits before the POST is
  attempted, so the delivery survives the process that created it.
* **Retries.** The outbox worker already owns claim, backoff, and re-drive.
* **Layering.** The terminal transition lives in a data-access service. Making
  it perform authenticated network I/O to an operator-supplied host, inside
  the transaction path, would be the wrong place to discover that the host is
  slow.

The signature covers the exact bytes on the wire, so the receiver verifies
against the body it read rather than against a re-serialization of it — two
JSON encoders that disagree on key order or spacing would otherwise produce a
valid-but-unverifiable delivery.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import aiohttp

from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    UrlHostResolutionError,
    assert_url_fetch_allowed,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.services.outbox_service import register_outbox_handler
from framework.utils.validation import require_non_empty_str

logger = get_logger()

RUN_CALLBACK_HANDLER = "deliver_run_callback"


class PermanentCallbackRejection(Exception):
    """The receiver refused this delivery in a way that retrying cannot fix."""


CALLBACK_TIMEOUT_SECONDS = 10.0
CALLBACK_SIGNATURE_HEADER = "X-AgentFlow-Signature"
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

# 4xx statuses that will not become 2xx by waiting. The outbox has no
# max-attempts and no dead-letter, so anything that propagates from here is
# retried until it succeeds — hourly, forever. For a permanently-rejected
# delivery that means one immortal row per run, each holding a signing
# secret. 408 and 429 are excluded because they are explicitly "try again".
_PERMANENT_CLIENT_ERRORS = frozenset({400, 401, 403, 404, 405, 409, 410, 413, 414, 415, 422, 451})


def canonical_callback_body(payload: dict[str, Any]) -> bytes:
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
            aiohttp.ClientSession(connector=connector, timeout=timeout) as session,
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


async def deliver_run_callback(payload: dict[str, Any]) -> None:
    """Outbox handler: POST a run's terminal outcome to its registered callback.

    Raises to let the outbox worker retry on a transient delivery failure.
    Returns without delivering when the destination is not safe to reach — a
    URL that resolves somewhere it should not is not going to become safe on
    the next attempt. A host DNS simply failed to answer for is the opposite
    case and is re-raised, so the outbox retries it.
    """
    from framework.execution.run_callback_registry import (
        CallbackSecretUndecryptableError,
        decrypt_run_callback_secret,
    )

    url = require_non_empty_str(payload.get("callback_url"), "callback_url")
    body_payload = payload.get("body")
    if not isinstance(body_payload, dict):
        raise ValueError("Run callback payload must carry a 'body' object")
    if "callback_secret_enc" in payload:
        secret_enc = require_non_empty_str(payload.get("callback_secret_enc"), "callback_secret_enc")
        run_id = require_non_empty_str(body_payload.get("run_id"), "body.run_id")
        try:
            secret = decrypt_run_callback_secret(run_id, secret_enc)
        except CallbackSecretUndecryptableError:
            # Dropped rather than retried: the ciphertext will not decrypt on
            # the next attempt either, and sending without the right secret
            # would be an unsigned or wrongly signed callback.
            logger.error(
                "Run callback secret does not decrypt; delivery dropped",
                event="run_callback.secret_undecryptable",
                data={"run_id": run_id},
            )
            safe_increment("run_callback.secret_undecryptable")
            return
    else:
        # Rows without ``callback_secret_enc`` carry the secret in plain text under ``callback_secret``; they are
        # still delivered.
        secret = require_non_empty_str(payload.get("callback_secret"), "callback_secret")

    try:
        safe_url = await assert_url_fetch_allowed(url)
    except UrlHostResolutionError:
        # Deliberately not swallowed with its sibling below. DNS not answering
        # says nothing about whether the destination is allowed — it is the one
        # rejection here that is usually gone by the next attempt. Dropping the
        # delivery for it would mean a momentary resolver blip silently costs a
        # parked caller its entire deadline, which is the worst failure this
        # feature has. Let the outbox retry it.
        safe_increment("run_callback.url_unresolved")
        raise
    except UnsafeUrlError as exc:
        # Counted, not just logged. This is a total, permanent, silent failure
        # of the feature — the row is deleted rather than retried, and the
        # receiver sees nothing at all, so every parked caller waits out its
        # deadline. The most likely cause is the most natural misconfiguration:
        # pointing the callback at an internal ALB or service-discovery name,
        # which resolves RFC1918 and is rejected here. A log line is not enough
        # when the affected environment may not ship logs.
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
        # retries hourly forever while holding this run's signing secret.
        logger.error(
            "Run callback permanently rejected",
            event="run_callback.permanently_rejected",
            data={"run_id": body_payload.get("run_id"), "error": str(exc)},
        )
        safe_increment("run_callback.permanently_rejected")
        return
    except UrlHostResolutionError:
        # Same split as above, for the connect-time resolver: the destination
        # is re-resolved through PublicNetworkResolver when the socket opens,
        # so a blip can land here rather than at the pre-flight check.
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


register_outbox_handler(RUN_CALLBACK_HANDLER, deliver_run_callback)


async def enqueue_run_completion_callback(
    *,
    run_id: str,
    conversation_id: str,
    message_id: str | None,
    run_status: str,
) -> bool:
    """Queue delivery of a terminal notification for *run_id*, if one was requested.

    Returns whether a delivery was enqueued. Call this only from a caller that
    *won* the terminal transition — every terminal path here is a
    compare-and-set that hands the updated row to exactly one caller, so the
    CAS is what makes delivery once-per-run without a separate guard.

    The body deliberately carries identifiers and status, not the answer. The
    receiver already has a way to read a finished turn — replaying the same
    ``message_id`` against the chat endpoint returns the terminal payload — so
    a notification lets it reuse that path verbatim instead of parsing a second
    representation of the same result that could drift from it. It also keeps
    conversation content out of both the callback body and the outbox row,
    and leaves the answer behind the receiver's normal authenticated read
    rather than pushing it to whatever URL was registered.
    """
    from framework.execution.run_callback_registry import clear_run_callback, read_run_callback
    from framework.services.outbox_service import enqueue_outbox

    callback = await read_run_callback(run_id)
    if callback is None:
        return False

    # Validated only once a callback is known to be registered, not on the way
    # in. ``conversation_runs.message_id`` is legitimately null for runs the
    # framework starts itself (goal follow-ups and the like), and those never
    # register a callback — checking earlier would reject a perfectly normal
    # run. Once we are about to deliver, though, it is load-bearing: receivers
    # correlate the callback back to whatever they parked using this value, so
    # a null here breaks correlation at the receiver rather than here. Raise
    # instead of shipping ``"message_id": null`` and letting them discover it.
    delivered_message_id = require_non_empty_str(message_id, "message_id")

    if "secret_enc" in callback:
        secret_field = {"callback_secret_enc": callback["secret_enc"]}
    else:
        # Registry entries without ``secret_enc`` carry the secret in plain text; they are still delivered.
        secret_field = {"callback_secret": callback["secret"]}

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
    await clear_run_callback(run_id)
    return True
