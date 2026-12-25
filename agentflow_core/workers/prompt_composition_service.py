"""Background-only local estimates of retained request composition, never billing counters."""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import sqlalchemy as sa

from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.request_snapshots.llm_request_snapshot_service import (
    load_request_blobs,
    stored_message_hashes,
    stored_messages,
)
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()
BATCH_SIZE = 64


class PromptCompositionUnavailable(TypedDict):
    """A retained snapshot whose composition cannot be estimated honestly."""

    version: Literal[1]
    status: Literal["unavailable"]
    reason: str


class PromptCompositionAvailable(TypedDict):
    """Local token estimates for one retained request, split into marginal components."""

    version: Literal[1]
    status: Literal["available"]
    system_tokens: int
    tool_tokens: int
    conversation_tokens: int


PromptCompositionEstimate = PromptCompositionAvailable | PromptCompositionUnavailable


def _has_media(value: Any) -> bool:
    if isinstance(value, dict):
        kind = value.get("type", "")
        if isinstance(kind, str) and any(part in kind for part in ("image", "audio", "video")):
            return True
        return any(_has_media(item) for item in value.values())
    return isinstance(value, list) and any(_has_media(item) for item in value)


def estimate_prompt_composition(
    *, model: str, messages: list[dict], tools: list[dict] | None
) -> PromptCompositionEstimate:
    """Attribute message framing to conversation/runtime; tools are the marginal schema cost.

    Independent category counts would duplicate request framing. Instead take the
    system delta above an empty request and the tools delta above all messages.
    Media references omit pixels, so those snapshots cannot be estimated honestly.
    """
    if get_model_spec(model) is None:
        return {"version": 1, "status": "unavailable", "reason": "unknown_model"}
    if _has_media(messages):
        return {"version": 1, "status": "unavailable", "reason": "media_not_retained"}
    system = [message for message in messages if message["role"] in {"system", "developer"}]
    base = count_local_tokens(model=model, messages=[])
    system_tokens = count_local_tokens(model=model, messages=system) - base if system else 0
    message_tokens = count_local_tokens(model=model, messages=messages)
    tools_tokens = count_local_tokens(model=model, messages=messages, tools=tools) - message_tokens if tools else 0
    conversation_tokens = message_tokens - system_tokens
    if min(system_tokens, tools_tokens, conversation_tokens) < 0:
        raise ValueError("Local tokenizer produced inconsistent component counts")
    return {
        "version": 1,
        "status": "available",
        "system_tokens": system_tokens,
        "tool_tokens": tools_tokens,
        "conversation_tokens": conversation_tokens,
    }


def _estimate_batch(rows: list[dict], blobs: dict[bytes, bytes]) -> list[dict]:
    """Estimate each row from its compressed message and tool blobs (``blobs``, keyed by hash)."""
    updates = []
    for row in rows:
        if row["message_blob_hashes"] is None:
            updates.append(
                {
                    "key": row["usage_event_key"],
                    "composition": json.dumps({"version": 1, "status": "unavailable", "reason": "malformed_snapshot"}),
                }
            )
            continue
        try:
            decompressed = {
                blob_hash: gzip.decompress(blobs[blob_hash])
                for blob_hash in row["message_blob_hashes"]
                if blob_hash in blobs
            }
            messages = stored_messages(row, decompressed)
            tools_blob = blobs.get(bytes(row["tools_hash"])) if row["tools_hash"] is not None else None
            if (
                messages is None
                or (row["tools_hash"] is not None and tools_blob is None)
                or not isinstance(row["model"], str)
                or not row["model"]
            ):
                result = {"version": 1, "status": "unavailable", "reason": "incomplete_snapshot"}
            else:
                result = estimate_prompt_composition(
                    model=row["model"],
                    messages=messages,
                    tools=json.loads(gzip.decompress(tools_blob)) if tools_blob is not None else None,
                )
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            # A telemetry estimate must not poison the queue or expose prompt text through an exception.
            logger.warning(
                "Prompt composition estimate unavailable",
                event="usage.prompt_composition.unavailable",
                data={"usage_event_key": row["usage_event_key"], "error_type": type(exc).__name__},
            )
            result = {"version": 1, "status": "unavailable", "reason": "tokenizer_unavailable"}
        updates.append({"key": row["usage_event_key"], "composition": json.dumps(result)})
    return updates


async def _pending_composition_rows(
    *, session: AsyncSession | None = None
) -> tuple[list[dict[str, Any]], dict[bytes, bytes]]:
    """Read one indexed batch of snapshots still missing a composition estimate, with their compressed blobs."""
    async with tenant_session_scope(session) as read_session:
        rows = [
            dict(row)
            for row in (
                await read_session.execute(
                    sa.text("""
                SELECT usage_event_key, messages_hash, tools_hash, blob_hashes, request_manifest,
                       params->>'model' AS model
                FROM llm_request_snapshots WHERE prompt_composition IS NULL
                ORDER BY created_at DESC, usage_event_key DESC LIMIT :limit
                """),
                    {"limit": BATCH_SIZE},
                )
            )
            .mappings()
            .all()
        ]
        wanted: set[bytes] = set()
        for row in rows:
            try:
                row["message_blob_hashes"] = stored_message_hashes(row)
            except (KeyError, TypeError, ValueError) as exc:
                # One unreadable manifest is estimated as unavailable; it must not stall the batch every tick.
                logger.warning(
                    "Request snapshot manifest is malformed",
                    event="usage.prompt_composition.malformed_snapshot",
                    data={"usage_event_key": row["usage_event_key"], "error_type": type(exc).__name__},
                )
                row["message_blob_hashes"] = None
                continue
            wanted.update(row["message_blob_hashes"])
            if row["tools_hash"] is not None:
                wanted.add(bytes(row["tools_hash"]))
        blobs = await load_request_blobs(read_session, wanted)
    return rows, blobs


async def _store_compositions(updates: list[dict], *, session: AsyncSession | None = None) -> None:
    """Write estimates only where no estimate landed meanwhile (owned transaction, or the caller's)."""
    async with tenant_write_scope(session) as write_session:
        await write_session.execute(
            sa.text("""UPDATE llm_request_snapshots SET prompt_composition=CAST(:composition AS jsonb)
                       WHERE usage_event_key=:key AND prompt_composition IS NULL"""),
            updates,
        )


async def handle_prompt_composition(_tenant_id: str, _config: JsonObject) -> dict[str, int]:
    """One indexed bounded batch per tick; no blob reads or tokenization on HTTP paths."""
    rows, blobs = await _pending_composition_rows()
    updates = await asyncio.to_thread(_estimate_batch, rows, blobs)
    if updates:
        await _store_compositions(updates)
    return {"processed": len(updates)}


def prompt_composition_query(scope_sql: str) -> sa.TextClause:
    """One scalar-only aggregate; scope is the same extension-authorized predicate as spend.

    ``scope_sql`` is SQL text: pass only a code-built predicate whose values are bind placeholders
    (``reporting_scope_predicate``), never request-derived text.
    """
    return sa.text(
        """WITH events AS (
            SELECT created_at, usage_event_key, input_tokens, attribution_subject_key, budget_reporting_lineage
            FROM llm_usage_events e
            WHERE tenant_name=:tenant AND created_at>=:since AND created_at<:until
              AND NOT EXISTS (
                  SELECT 1 FROM llm_usage_events embedding
                  WHERE embedding.tenant_name=:tenant AND embedding.created_at>=:since
                    AND embedding.created_at<:until AND embedding.id=e.id
                    AND COALESCE(embedding.metadata->>'operation', '')='embedding'
              )
        ), scoped AS (SELECT * FROM events WHERE TRUE """  # noqa: S608  # QRY-5[sql-builder]: scope_sql is a code-built predicate with bind placeholders only
        + scope_sql
        + """), measured AS (
            SELECT e.created_at, e.input_tokens, s.usage_event_key AS snapshot_key,
                   s.prompt_composition AS composition,
                   s.prompt_composition->>'status'='available' AS available
            FROM scoped e LEFT JOIN llm_request_snapshots s USING (usage_event_key)
        )
        SELECT to_char(created_at AT TIME ZONE 'UTC','YYYY-MM-DD') AS date,
               COUNT(*) AS requests, COUNT(snapshot_key) AS captured_requests,
               COUNT(*) FILTER (WHERE available) AS estimated_requests,
               COUNT(*) FILTER (WHERE snapshot_key IS NOT NULL AND composition IS NULL) AS pending_requests,
               COALESCE(SUM(input_tokens),0)::bigint AS input_tokens,
               COALESCE(SUM(input_tokens) FILTER (WHERE available),0)::bigint AS covered_input_tokens,
               COALESCE(SUM((composition->>'system_tokens')::bigint) FILTER (WHERE available),0)::bigint
                   AS system_tokens,
               COALESCE(SUM((composition->>'tool_tokens')::bigint) FILTER (WHERE available),0)::bigint AS tool_tokens,
               COALESCE(SUM((composition->>'conversation_tokens')::bigint) FILTER (WHERE available),0)::bigint
                   AS conversation_tokens
        FROM measured GROUP BY 1 ORDER BY 1"""
    )
