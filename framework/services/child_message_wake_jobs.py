"""Durable background jobs for child-to-parent message wakes."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.batch.job_store import JobMetadata, create_job_in_session
from framework.knowledge.scope_policy import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection

CHILD_MESSAGE_WAKE_OPERATION = "child_message_wake"


def child_message_wake_job_id(*, child_job_id: str, seq: int) -> str:
    digest = hashlib.sha256(f"{child_job_id}|{seq}".encode()).hexdigest()
    return f"child_message_wake_{digest[:32]}"


def child_message_wake_request_payload(
    *,
    conversation_id: str,
    child_job_id: str,
    sub_agent_name: str,
    child_call_id: str,
    message: str,
    wants_reply: bool,
    seq: int,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "operation": CHILD_MESSAGE_WAKE_OPERATION,
        "conversation_id": conversation_id,
        "child_job_id": child_job_id,
        "sub_agent_name": sub_agent_name,
        "child_call_id": child_call_id,
        "message": message,
        "wants_reply": wants_reply,
        "seq": seq,
    }
    if knowledge_base_scope is not None:
        payload[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = knowledge_base_scope.to_payload()
    return payload


async def enqueue_child_message_wake_job(
    *,
    session: Any,
    tenant_id: str,
    user_id: str,
    child_job_id: str,
    conversation_id: str,
    sub_agent_name: str,
    child_call_id: str,
    message: str,
    wants_reply: bool,
    seq: int,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> str:
    """Create the long-running parent wake in the outbox claim transaction."""
    job_id = child_message_wake_job_id(child_job_id=child_job_id, seq=seq)
    await create_job_in_session(
        session,
        job_id=job_id,
        user_id=user_id,
        items=[],
        metadata=JobMetadata(
            operation=CHILD_MESSAGE_WAKE_OPERATION,
            tenant_id=tenant_id,
            idempotency_key=f"{CHILD_MESSAGE_WAKE_OPERATION}:{child_job_id}:{seq}",
            config={
                key: value
                for key, value in child_message_wake_request_payload(
                    conversation_id=conversation_id,
                    child_job_id=child_job_id,
                    sub_agent_name=sub_agent_name,
                    child_call_id=child_call_id,
                    message=message,
                    wants_reply=wants_reply,
                    seq=seq,
                    knowledge_base_scope=knowledge_base_scope,
                ).items()
                if key != "operation"
            },
        ),
    )
    return job_id


__all__ = [
    "CHILD_MESSAGE_WAKE_OPERATION",
    "child_message_wake_job_id",
    "child_message_wake_request_payload",
    "enqueue_child_message_wake_job",
]
