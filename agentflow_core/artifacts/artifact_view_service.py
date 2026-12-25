"""Short-lived, origin-bound view requests. No saved artifact content is changed."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Literal, TypedDict
from uuid import UUID, uuid4

from pydantic import JsonValue

from agentflow_core.artifacts.view_models import ViewCredential, ViewOutcome, ViewReceipt, ViewRegistration, ViewTarget
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_pool import get_blocking_redis, get_shared_redis
from agentflow_core.utils.redis_scripts import get_redis_script

# The viewer has this long to answer; the request itself expires after the same 25 seconds. A BLPOP wait must stay
# within redis_pool.BLOCKING_COMMAND_MAX_SECONDS.
_VIEW_RESPONSE_WAIT_SECONDS = 25


class ArtifactViewerRecord(TypedDict):
    """A registered viewer as stored in Redis: its registration plus the owning user and token hash."""

    conversation_id: str
    targets: list[JsonObject]
    user: str
    token_hash: str


class ArtifactViewCommand(TypedDict):
    """A view command as queued in Redis and streamed to the viewer: the target's identity plus the operation."""

    type: Literal["artifact_view_command"]
    command_id: str
    viewer_id: str
    conversation_id: str
    artifact_id: str
    kind: str
    component_id: str
    incarnation: str
    interaction_revision: int
    definition_hash: str
    current_view: dict[str, JsonValue] | None
    updated_at: str
    sequence: int
    operation: str
    arguments: dict[str, JsonValue]
    expires_at: float


def _key(tenant: str, kind: str, identity: str) -> str:
    # Hash, rather than normalize, tenant identity to preserve isolation exactly.
    scope = hashlib.sha256(tenant.encode()).hexdigest()
    return f"agentflow:artifact-view:{scope}:{kind}:{identity}"


async def view_redis() -> Any:
    redis = await get_shared_redis()
    if redis is None:
        raise RuntimeError("Artifact view coordination is unavailable.")
    return redis


async def register_viewer(tenant: str, user: str, registration: ViewRegistration) -> ViewCredential:
    redis = await view_redis()
    credential = ViewCredential(viewer_id=uuid4(), token=secrets.token_urlsafe(32))
    value = {
        **registration.model_dump(mode="json"),
        "user": user,
        "token_hash": hashlib.sha256(credential.token.encode()).hexdigest(),
    }
    await redis.set(_key(tenant, "viewer", str(credential.viewer_id)), json.dumps(value), ex=1800)
    return credential


async def get_viewer(tenant: str, user: str, viewer_id: str, conversation_id: str) -> ArtifactViewerRecord | None:
    redis = await view_redis()
    raw = await redis.get(_key(tenant, "viewer", viewer_id))
    if raw is None:
        return None
    viewer: ArtifactViewerRecord = json.loads(raw)
    if viewer["user"] != user or viewer["conversation_id"] != conversation_id:
        return None
    return viewer


async def acknowledge_view(tenant: str, user: str, command_id: UUID, receipt: ViewReceipt) -> bool:
    redis = await view_redis()
    request_key = _key(tenant, "request", str(command_id))
    raw = await redis.get(request_key)
    if raw is None:
        return False
    request = json.loads(raw)
    viewer = await get_viewer(tenant, user, str(receipt.viewer_id), request["conversation_id"])
    if (
        viewer is None
        or request["viewer_id"] != str(receipt.viewer_id)
        or not secrets.compare_digest(viewer["token_hash"], hashlib.sha256(receipt.token.encode()).hexdigest())
    ):
        raise PermissionError("View response does not belong to this viewer.")
    if time.time() > request["expires_at"]:
        return False
    # Only a live request may enqueue one outcome. The request and queue share a bounded lifetime.
    accepted = await get_redis_script(
        redis,
        "if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end "
        "if not redis.call('SET', KEYS[2], '1', 'NX', 'EX', 30) then return 0 end "
        "redis.call('LPUSH', KEYS[3], ARGV[1]); redis.call('EXPIRE', KEYS[3], 30); return 1",
    )(
        keys=[request_key, _key(tenant, "received", str(command_id)), _key(tenant, "response", str(command_id))],
        args=[receipt.outcome.model_dump_json()],
    )
    return bool(accepted)


async def create_view_request(
    tenant: str,
    viewer_id: str,
    conversation_id: str,
    target: ViewTarget,
    operation: str,
    arguments: dict[str, JsonValue],
) -> ArtifactViewCommand:
    redis = await view_redis()
    command_id = str(uuid4())
    sequence_key = _key(tenant, "sequence", f"{viewer_id}:{target.incarnation}")
    # One MULTI so a crash between INCR and EXPIRE cannot leave the sequence key without a TTL.
    async with redis.pipeline(transaction=True) as pipeline:
        pipeline.incr(sequence_key).expire(sequence_key, 1800)
        sequence, _ = await pipeline.execute()
    request = ArtifactViewCommand(
        type="artifact_view_command",
        command_id=command_id,
        viewer_id=viewer_id,
        conversation_id=conversation_id,
        artifact_id=target.artifact_id,
        kind=target.kind,
        component_id=target.component_id,
        incarnation=str(target.incarnation),
        interaction_revision=target.interaction_revision,
        definition_hash=target.definition_hash,
        current_view=target.current_view,
        updated_at=target.updated_at,
        sequence=sequence,
        operation=operation,
        arguments=arguments,
        expires_at=time.time() + 25,
    )
    await redis.set(_key(tenant, "request", command_id), json.dumps(request), ex=30)
    return request


async def wait_view_response(tenant: str, command_id: str) -> ViewOutcome:
    redis = await get_blocking_redis()
    if redis is None:
        raise RuntimeError("Artifact view coordination is unavailable.")
    response = await redis.blpop(_key(tenant, "response", command_id), timeout=_VIEW_RESPONSE_WAIT_SECONDS)
    if response is None:
        return ViewOutcome(status="unavailable")
    return ViewOutcome.model_validate_json(response[1])


async def discard_view_request(tenant: str, command_id: str) -> None:
    redis = await view_redis()
    await redis.delete(*(_key(tenant, kind, command_id) for kind in ("request", "response", "received")))


async def refresh_viewer(tenant: str, user: str, credential: ViewCredential, registration: ViewRegistration) -> bool:
    """Refresh mounted components without changing the originating turn's viewer identity."""
    viewer = await get_viewer(tenant, user, str(credential.viewer_id), registration.conversation_id)
    if viewer is None or not secrets.compare_digest(
        viewer["token_hash"], hashlib.sha256(credential.token.encode()).hexdigest()
    ):
        raise PermissionError("View refresh does not belong to this viewer.")
    viewer["targets"] = [target.model_dump(mode="json") for target in registration.targets]
    redis = await view_redis()
    return bool(
        await redis.set(_key(tenant, "viewer", str(credential.viewer_id)), json.dumps(viewer), ex=1800, xx=True)
    )
