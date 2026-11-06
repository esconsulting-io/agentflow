"""Persistence for per-conversation citation handles.

Round trips are bounded per call, never per citation:

- ``assign_citation_handles``: one transaction, two statements (a
  per-conversation advisory lock, then one insert-and-read), however many
  sources a result carries.
- ``load_admitted_citations``: one statement for the already-authorized
  invocation/page, never a lookup driven by guessed output.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.citations.authority import CitationAuthority
from framework.citations.handles import (
    Citation,
    CitationHandleContractError,
    CitationType,
    citation_from_json,
    citation_handle,
)
from framework.database.connection import get_async_session
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

UNREADABLE_CITATION_HANDLE_EVENT = "citation.handle.unreadable"

CitationSourceKey = tuple[CitationType, str]
ConversationHandleKey = tuple[str, int]

_ASSIGN_SQL = text("""
    WITH entries AS (
        SELECT entry.value->>'citation_type' AS citation_type,
               entry.value->>'source_identity' AS source_identity,
               entry.value->>'source_identity_digest' AS source_identity_digest,
               entry.value->'citation' AS citation,
               entry.position
        FROM jsonb_array_elements(CAST(:entries AS jsonb)) WITH ORDINALITY AS entry(value, position)
    ),
    existing AS (
        SELECT handle.citation_type, handle.source_identity, handle.source_identity_digest, handle.ordinal
        FROM conversation_citation_handles AS handle
        JOIN entries
          ON entries.citation_type = handle.citation_type
         AND entries.source_identity_digest = handle.source_identity_digest
        WHERE handle.conversation_id = :conversation_id
    ),
    inserted AS (
        INSERT INTO conversation_citation_handles
            (conversation_id, ordinal, citation_type, source_identity, source_identity_digest, citation)
        SELECT :conversation_id,
               base.max_ordinal + row_number() OVER (ORDER BY entries.position),
               entries.citation_type, entries.source_identity, entries.source_identity_digest, entries.citation
        FROM entries
        CROSS JOIN (
            SELECT COALESCE(MAX(ordinal), 0) AS max_ordinal
            FROM conversation_citation_handles
            WHERE conversation_id = :conversation_id
        ) AS base
        WHERE NOT EXISTS (
            SELECT 1 FROM existing
            WHERE existing.citation_type = entries.citation_type
              AND existing.source_identity_digest = entries.source_identity_digest
        )
        RETURNING citation_type, source_identity, source_identity_digest, ordinal
    )
    SELECT citation_type, source_identity, source_identity_digest, ordinal FROM existing
    UNION ALL
    SELECT citation_type, source_identity, source_identity_digest, ordinal FROM inserted
""")

_LOOKUP_SQL = text("""
    SELECT handle.conversation_id, handle.ordinal, handle.citation
    FROM conversation_citation_handles AS handle
    JOIN jsonb_to_recordset(CAST(:keys AS jsonb)) AS wanted(conversation_id text, ordinal bigint)
      ON wanted.conversation_id = handle.conversation_id
     AND wanted.ordinal = handle.ordinal
""")


def citation_source_key(citation: Citation) -> CitationSourceKey:
    return (citation.citation_type, citation.source_identity)


def _distinct_citations(citations: Iterable[Citation]) -> list[Citation]:
    by_key: dict[CitationSourceKey, Citation] = {}
    for citation in citations:
        by_key.setdefault(citation_source_key(citation), citation)
    return list(by_key.values())


def citation_identity_digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _entries_json(citations: Sequence[Citation]) -> str:
    return json.dumps(
        [
            {
                "citation_type": citation.citation_type,
                "source_identity": citation.source_identity,
                "source_identity_digest": citation_identity_digest(citation.source_identity),
                "citation": citation.to_json(),
            }
            for citation in citations
        ]
    )


async def assign_citation_handles(
    conversation_id: str,
    citations: Iterable[Citation],
) -> dict[CitationSourceKey, str]:
    """Give every source a handle in the conversation, reusing the handle a source already has.

    New sources are numbered after the conversation's highest handle in the
    order given. The advisory lock serializes concurrent assignment in one
    conversation (a parent and its sub-agents searching at once), so two
    sources never draw the same number.
    """
    if not isinstance(conversation_id, str) or not conversation_id or conversation_id != conversation_id.strip():
        raise ValueError("citation handles require an exact conversation_id")
    distinct = _distinct_citations(citations)
    if not distinct:
        return {}
    identities: dict[tuple[CitationType, str], str] = {}
    for citation in distinct:
        key = (citation.citation_type, citation_identity_digest(citation.source_identity))
        if key in identities and identities[key] != citation.source_identity:
            raise CitationHandleContractError("Citation source identity digest collision")
        identities[key] = citation.source_identity
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"conversation-citation-handles:{conversation_id}"},
        )
        rows = (
            await session.execute(
                _ASSIGN_SQL,
                {"conversation_id": conversation_id, "entries": _entries_json(distinct)},
            )
        ).all()
        handles = {}
        for row in rows:
            if identities[(row.citation_type, row.source_identity_digest)] != row.source_identity:
                raise CitationHandleContractError("Stored citation identity does not match its digest")
            handles[(row.citation_type, row.source_identity)] = citation_handle(int(row.ordinal))
        missing = [key for key in map(citation_source_key, distinct) if key not in handles]
        if missing:
            raise RuntimeError(f"citation handle assignment returned no handle for {len(missing)} source(s)")
        return handles


async def load_admitted_citations(
    authorities: Iterable[CitationAuthority],
    *,
    session: AsyncSession | None = None,
) -> dict[ConversationHandleKey, Citation]:
    """Read one batch admitted by trusted invocation/segment authority.

    Callers must retain the individual authority when rendering each response;
    the union used by this SQL batch does not grant one response another's keys.
    """
    wanted = sorted({(scope.conversation_id, ordinal) for scope in authorities for ordinal in scope.ordinals})
    if not wanted:
        return {}
    params = {"keys": json.dumps([{"conversation_id": cid, "ordinal": ordinal} for cid, ordinal in wanted])}
    if session is not None:
        from framework.database.connection import require_canonical_tenant_session

        await require_canonical_tenant_session(session)
        rows = (await session.execute(_LOOKUP_SQL, params)).all()
    else:
        async with get_async_session() as owned_session:
            rows = (await owned_session.execute(_LOOKUP_SQL, params)).all()
    citations: dict[ConversationHandleKey, Citation] = {}
    for row in rows:
        try:
            citations[(row.conversation_id, int(row.ordinal))] = citation_from_json(row.citation)
        except ValueError as exc:
            # A stored row this code cannot read names no source it can
            # render; its references resolve as unknown and are removed.
            logger.error(
                f"Stored citation handle c{row.ordinal} is unreadable",
                event=UNREADABLE_CITATION_HANDLE_EVENT,
                data={
                    "conversation_id": row.conversation_id,
                    "ordinal": int(row.ordinal),
                    "error_type": type(exc).__name__,
                },
                exc_info=False,
            )
    return citations
