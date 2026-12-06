"""Durable, bounded integration offers shared by suggestions and tool failures."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any, Literal
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.database.migration_models import IntegrationActionRequest, visible_root_message_sql
from framework.exceptions import ToolError
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import runtime_model_policy_overlay
from framework.identity.principal import AuthenticatedPrincipal
from framework.integrations.states import resolve_integration_states
from framework.services.admin_audit_log_service import record_audit_event_in_session
from framework.services.execution_guard import acquire_locks
from framework.tools.runtime_context import ToolRuntimeContext

_TOPIC = re.compile(r"^[a-z]+( [a-z]+)?$")


def parse_action_request_id(value: str) -> uuid.UUID:
    if not isinstance(value, str) or not value.startswith("ia_"):
        raise ValueError("Invalid integration action request id")
    parsed = uuid.UUID(value[3:])
    if value != f"ia_{parsed}":
        raise ValueError("Invalid integration action request id")
    return parsed


def action_request_id(value: uuid.UUID) -> str:
    return f"ia_{value}"


@dataclass(frozen=True, slots=True)
class IntegrationOffer:
    payload: dict[str, Any] | None
    result: dict[str, Any]


async def offer_integrations(
    *,
    principal: AuthenticatedPrincipal,
    runtime: ToolRuntimeContext,
    entry_ids: Sequence[str],
    topic: str,
    trigger: Literal["user_asked", "proactive"],
    origin: Literal["suggestion", "tool_failure"],
) -> IntegrationOffer:
    conversation_id = runtime.conversation.conversation_id
    agent_id = runtime.identity.agent_id
    root_call_id = runtime.execution.root_call_id
    user_id = runtime.identity.user_id
    if (
        (runtime.client.automated or runtime.client.goal_unattended)
        and principal.principal_kind == "human"
        and user_id == principal.user_id
        and conversation_id is not None
        and agent_id is not None
    ):
        from framework.integrations.attention import record_unattended_integration_attention

        await record_unattended_integration_attention(
            principal=principal,
            runtime=runtime,
            entry_ids=entry_ids,
            include_installed_alternatives=origin == "tool_failure",
        )
    if (
        not runtime.client.interactive
        or runtime.client.automated
        or runtime.client.goal_unattended
        or principal.principal_kind != "human"
        or user_id is None
        or user_id != principal.user_id
        or conversation_id is None
        or agent_id is None
        or root_call_id is None
        or principal.runtime_budget_context is None
    ):
        raise ToolError(
            tool_name="suggest_integrations",
            error_type="INTEGRATION_SUGGESTION_UNAVAILABLE",
            is_retryable=False,
            message=(
                "Connect your account in Settings → Connections, then rerun this request. "
                "Interactive suggestions require a signed-in user and a persisted conversation."
            ),
        )
    if not isinstance(topic, str) or len(topic) > 24 or not _TOPIC.fullmatch(topic):
        raise ValueError("topic must be one or two lowercase words, at most 24 characters")
    if trigger not in {"user_asked", "proactive"} or origin not in {"suggestion", "tool_failure"}:
        raise ValueError("Invalid integration action trigger or origin")
    if not 1 <= len(entry_ids) <= 3 or len(set(entry_ids)) != len(entry_ids):
        raise ValueError("Select one to three unique integration directory ids")
    overlay = runtime_model_policy_overlay(principal)
    scope = RuntimeScopeSnapshot.capture(principal)
    action_context = {
        "model_policy_overlay": overlay.to_payload() if overlay is not None else None,
        "runtime_scope_snapshot": scope.to_payload() if scope is not None else None,
        "budget_context": principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
    }
    async with (await get_database()).async_session_factory() as session:
        await acquire_locks(session, [f"integration-suggestion:{conversation_id}"])
        states = await resolve_integration_states(
            session,
            principal=principal,
            agent_id=agent_id,
            entry_ids=entry_ids,
            include_installed_alternatives=origin == "tool_failure",
        )
        if topic in {state.entry.service for state in states} or topic in {
            state.display_name.lower() for state in states
        }:
            raise ValueError("topic must be a generic noun, not a provider name")
        history = (
            (
                await session.execute(
                    sa.text("""
                SELECT EXISTS (
                    SELECT 1 FROM integration_action_requests
                    WHERE conversation_id = :conversation_id AND root_call_id = :root_call_id AND origin = :origin
                ) AS same_turn,
                EXISTS (
                    SELECT 1 FROM integration_action_requests
                    WHERE conversation_id = :conversation_id AND trigger = 'proactive'
                ) AS proactive,
                (
                    SELECT COALESCE(jsonb_object_agg(latest.entry_id, latest.state), '{}'::jsonb)
                    FROM (
                        SELECT DISTINCT ON (entry->>'entry_id')
                            entry->>'entry_id' AS entry_id, entry->>'state' AS state
                        FROM integration_action_requests AS request
                        CROSS JOIN LATERAL jsonb_array_elements(request.entries) AS entry
                        WHERE request.conversation_id = :conversation_id AND request.user_id = :user_id
                          AND entry->>'entry_id' = ANY(:entry_ids)
                        ORDER BY entry->>'entry_id', request.created_at DESC, request.id DESC
                    ) AS latest
                ) AS last_states
                """),
                    {
                        "conversation_id": conversation_id,
                        "root_call_id": root_call_id,
                        "origin": origin,
                        "user_id": user_id,
                        "entry_ids": list(entry_ids),
                    },
                )
            )
            .mappings()
            .one()
        )
        if history["same_turn"]:
            return IntegrationOffer(
                None, {"status": "rate_limited", "message": "An integration card was already shown this turn."}
            )
        if trigger == "proactive" and history["proactive"]:
            return IntegrationOffer(
                None,
                {
                    "status": "rate_limited",
                    "message": "A proactive integration suggestion was already shown in this conversation.",
                },
            )
        last_states = history["last_states"]
        ready = [state.entry_id for state in states if state.state == "ready"]
        offered = [
            state for state in states if state.state != "ready" and last_states.get(state.entry_id) != state.state
        ]
        if not offered:
            return IntegrationOffer(
                None,
                {
                    "status": "ready" if ready else "already_offered",
                    "ready": ready,
                    "message": "Use the available tools." if ready else "These integrations were already offered.",
                },
            )
        original_user_seq = (
            await session.execute(
                sa.text(f"""
            SELECT max(part.seq) FROM conversation_parts AS part
            WHERE part.conversation_id = :conversation_id AND part.part_type = 'user'
              AND {visible_root_message_sql("part")}
        """),  # noqa: S608  # QRY-5: visible_root_message_sql('part') returns a fixed predicate for a literal alias
                {"conversation_id": conversation_id},
            )
        ).scalar_one()
        if original_user_seq is None:
            raise ValueError("Integration suggestions require a user message in the conversation")
        request_id = uuid.uuid4()
        entries = [state.to_wire() for state in offered]
        session.add(
            IntegrationActionRequest(
                id=request_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                user_id=user_id,
                call_id=runtime.execution.call_id,
                root_call_id=root_call_id,
                original_user_seq=original_user_seq,
                topic=topic,
                trigger=trigger,
                origin=origin,
                entries=entries,
                action_context=action_context,
            )
        )
        await record_audit_event_in_session(
            session,
            tenant_name=principal.tenant_name,
            actor_user_id=user_id,
            actor_principal_kind=principal.principal_kind,
            action="integration.suggestion_offered",
            resource_type="integration_action",
            resource_id=str(request_id),
            before=None,
            after={"entry_ids": [state.entry_id for state in offered], "origin": origin, "trigger": trigger},
        )
        await session.commit()
    payload = {
        "type": "integration_action",
        "id": action_request_id(request_id),
        "origin": origin,
        "topic": topic,
        "trigger": trigger,
        "conversation_id": conversation_id,
        "call_id": runtime.execution.call_id,
        "agent_id": agent_id,
        "entries": entries,
    }
    return IntegrationOffer(
        payload,
        {
            "status": "offered",
            "offered": [{"entry_id": state.entry_id, "state": state.state} for state in offered],
            "message": "Card shown. Access requires the user's action. After connecting, finish the original request.",
        },
    )


async def dismiss_integration_action(
    session: AsyncSession, *, request_id: str, principal: AuthenticatedPrincipal
) -> bool:
    result = await session.execute(
        sa.text("""
        UPDATE integration_action_requests SET dismissed_at = now()
        WHERE id = :id AND user_id = :user_id AND resolved_at IS NULL AND dismissed_at IS NULL
        RETURNING id
    """),
        {"id": parse_action_request_id(request_id), "user_id": principal.user_id},
    )
    row = result.scalar_one_or_none()
    if row is None:
        exists = (
            await session.execute(
                sa.text("SELECT id FROM integration_action_requests WHERE id = :id AND user_id = :user_id"),
                {"id": parse_action_request_id(request_id), "user_id": principal.user_id},
            )
        ).scalar_one_or_none()
        return exists is not None
    await record_audit_event_in_session(
        session,
        tenant_name=principal.tenant_name,
        actor_user_id=principal.user_id,
        actor_principal_kind=principal.principal_kind,
        action="integration.suggestion_dismissed",
        resource_type="integration_action",
        resource_id=str(row),
        before=None,
        after={"dismissed": True},
    )
    return True
