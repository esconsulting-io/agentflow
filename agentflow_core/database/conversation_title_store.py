"""Durable title ownership and user-message refresh checkpoints."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import visible_root_message_sql

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

TITLE_STATE_KEY = "title_generation"
DEFAULT_TITLE = "New Conversation"


class TitleState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["auto", "manual"] = "auto"
    last_user_seq: int = Field(default=-1, ge=-1)
    pending_token: str | None = None
    pending_until: float = Field(default=0, ge=0)


def validate_title_metadata(metadata: Mapping[str, Any] | None) -> None:
    if metadata is not None and TITLE_STATE_KEY in metadata:
        raise ValueError(f"metadata cannot include reserved title metadata key: {TITLE_STATE_KEY}")


async def read_state(
    conversation_id: str, *, session: "AsyncSession | None" = None
) -> tuple[str | None, TitleState] | None:
    async with tenant_session_scope(session) as read_session:
        row = (
            (
                await read_session.execute(
                    text("SELECT title, extra_metadata->'title_generation' AS state FROM conversations WHERE id=:id"),
                    {"id": conversation_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        return None
    # Missing state is the released legacy contract; malformed persisted state is an error.
    state = TitleState(mode="manual") if row["state"] is None else TitleState.model_validate(row["state"])
    return row["title"], state


_HUMAN_USER_SQL = f"""{visible_root_message_sql("p")}
    AND p.part_type='user'
    AND p.enrichment_data->'automated' IS DISTINCT FROM 'true'::jsonb
    AND p.enrichment_data->'regenerated' IS DISTINCT FROM 'true'::jsonb"""


async def refresh_seed(
    conversation_id: str,
    *,
    after_seq: int,
    through_seq: int,
    interval: int,
    session: "AsyncSession | None" = None,
) -> str | None:
    """Two bounded queries, with at most six messages returned regardless of chat length."""
    async with tenant_session_scope(session) as read_session:
        count = await read_session.scalar(
            text(f"""
            SELECT count(*) FROM (
                SELECT 1 FROM conversation_parts p
                WHERE p.conversation_id=:id AND p.seq>:after AND p.seq<=:through AND {_HUMAN_USER_SQL}
                LIMIT :interval
            ) eligible
        """),  # noqa: S608  # QRY-5[module-constant]: _HUMAN_USER_SQL is a module constant (visible_root_message_sql("p") + fixed predicates)
            {"id": conversation_id, "after": after_seq, "through": through_seq, "interval": interval},
        )
        if count != interval:
            return None
        messages = (
            (
                await read_session.execute(
                    text(f"""
            SELECT left(p.content, 900) AS content FROM conversation_parts p
            WHERE p.conversation_id=:id AND p.seq<=:through AND {_HUMAN_USER_SQL}
                AND length(trim(p.content))>0
            ORDER BY p.seq DESC LIMIT 6
        """),  # noqa: S608  # QRY-5[module-constant]: _HUMAN_USER_SQL is a module constant (visible_root_message_sql("p") + fixed predicates)
                    {"id": conversation_id, "through": through_seq},
                )
            )
            .scalars()
            .all()
        )
    return "Recent user messages, oldest to newest:\n" + "\n\n".join(reversed(messages)) if messages else None


async def write_generated_title(
    conversation_id: str,
    title: str,
    *,
    user_seq: int | None = None,
    claim_token: str | None = None,
    session: "AsyncSession | None" = None,
) -> bool:
    """A rename or a newer refresh wins even if this model request finishes later.

    A caller that passes ``session`` commits the write and notifies the conversation stream after its commit.
    """
    async with tenant_write_scope(session) as write_session:
        result = await write_session.execute(
            text("""
            UPDATE conversations SET title=:title, updated_at=now(),
                extra_metadata=extra_metadata || jsonb_build_object('title_generation',
                    jsonb_build_object('mode','auto','last_user_seq',
                        COALESCE(CAST(:seq AS bigint),
                            (extra_metadata->'title_generation'->>'last_user_seq')::bigint, -1)))
            WHERE id=:id
                AND COALESCE(extra_metadata->'title_generation'->>'mode', 'manual')='auto'
                AND (CAST(:seq AS bigint) IS NULL OR
                    COALESCE((extra_metadata->'title_generation'->>'last_user_seq')::bigint, -1)<CAST(:seq AS bigint))
            AND (CAST(:token AS text) IS NULL OR extra_metadata->'title_generation'->>'pending_token'=:token)
            RETURNING id
        """),
            {"id": conversation_id, "title": title, "seq": user_seq, "token": claim_token},
        )
        changed = result.scalar_one_or_none() is not None
    if changed and session is None:
        await notify_conversation_stream_changed(conversation_id)
    return changed


async def claim_refresh(conversation_id: str, *, after_seq: int) -> str | None:
    return await _claim_refresh(conversation_id, after_seq=after_seq)


async def claim_initial_title(conversation_id: str) -> str | None:
    """Claim an automatic placeholder without a separate state read."""
    return await _claim_refresh(conversation_id, after_seq=None)


async def _claim_refresh(
    conversation_id: str, *, after_seq: int | None, session: "AsyncSession | None" = None
) -> str | None:
    """A caller that passes ``session`` commits the claim and notifies the conversation stream after its commit."""
    token = uuid4().hex
    async with tenant_write_scope(session) as write_session:
        result = await write_session.execute(
            text("""
            UPDATE conversations SET extra_metadata=extra_metadata || jsonb_build_object('title_generation',
                (extra_metadata->'title_generation') || jsonb_build_object(
                    'pending_token', CAST(:token AS text), 'pending_until', extract(epoch from now())+180)),
                updated_at=now()
            WHERE id=:id AND extra_metadata->'title_generation'->>'mode'='auto'
                AND (
                    (CAST(:after AS bigint) IS NOT NULL
                        AND (extra_metadata->'title_generation'->>'last_user_seq')::bigint=:after)
                    OR (CAST(:after AS bigint) IS NULL AND (title IS NULL OR title IN ('', :placeholder)))
                )
                AND COALESCE((extra_metadata->'title_generation'->>'pending_until')::double precision,0)
                    <extract(epoch from now())
            RETURNING id
        """),
            {"id": conversation_id, "after": after_seq, "token": token, "placeholder": DEFAULT_TITLE},
        )
        claimed = result.scalar_one_or_none() is not None
    if claimed and session is None:
        await notify_conversation_stream_changed(conversation_id)
    return token if claimed else None


async def release_refresh(conversation_id: str, token: str, *, session: "AsyncSession | None" = None) -> None:
    """A caller that passes ``session`` commits the release and notifies the conversation stream after its commit."""
    async with tenant_write_scope(session) as write_session:
        result = await write_session.execute(
            text("""
            UPDATE conversations SET extra_metadata=extra_metadata || jsonb_build_object('title_generation',
                (extra_metadata->'title_generation') - 'pending_token' - 'pending_until'),
                updated_at=now()
            WHERE id=:id AND extra_metadata->'title_generation'->>'pending_token'=:token
            RETURNING id
        """),
            {"id": conversation_id, "token": token},
        )
        changed = result.scalar_one_or_none() is not None
    if changed and session is None:
        await notify_conversation_stream_changed(conversation_id)


async def reset_auto_title(conversation_id: str, *, session: "AsyncSession | None" = None) -> bool:
    """Reset an automatic placeholder without converting manual or legacy titles.

    A caller that passes ``session`` commits the reset and notifies the conversation stream after its commit.
    """
    async with tenant_write_scope(session) as write_session:
        result = await write_session.execute(
            text("""
            UPDATE conversations SET title=:title, updated_at=now()
            WHERE id=:id AND extra_metadata->'title_generation'->>'mode'='auto'
                AND (extra_metadata->'title_generation'->>'last_user_seq')::bigint=-1
            RETURNING id
            """),
            {"id": conversation_id, "title": DEFAULT_TITLE},
        )
        changed = result.scalar_one_or_none() is not None
    if changed and session is None:
        await notify_conversation_stream_changed(conversation_id)
    return changed
