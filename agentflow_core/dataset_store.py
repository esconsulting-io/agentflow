"""Resolve a ``cr_…`` id to the declared dataset its tool call produced.

The durable source is the ``tool_response`` conversation part, which persists
the full tool output and carries the cache id in
``extra_metadata.cached_tool_result.cache_id``; resolution therefore keeps
working after the ``cached_results`` row expires. ``cached_results`` is read
only for the short window before the outbox has applied that part.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import TYPE_CHECKING, Any, NamedTuple

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping

from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import resolved_tenant_name, tenant_session_scope
from agentflow_core.database.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.datasets import Dataset, DatasetContractError, parse_dataset, partial_period_labels
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.result_cache.registry import DatasetDeclaration, dataset_declaration
from agentflow_core.result_cache.sources import OUTBOX_READY_WAIT_SECONDS, get_sources
from agentflow_core.stored_tool_results import (
    complete_cached_result_value,
    historical_artifact_result_is_private,
    unique_active_result_source,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

# Rank before projecting large outputs: at most two candidates per alias, including
# revoked owners. Filtering revoked rows out would make stale-cache fallback unsafe.
_PART_COLUMNS = (
    "p.id, p.conversation_id, p.part_type, p.seq, p.output_data, p.tool_name, p.call_id, "
    "p.status, p.replaced_at, p.extra_metadata"
)
_BULK_DURABLE_SOURCE_SQL = sa.text(
    f"""
    WITH ranked AS (
      SELECT id, extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id' AS cache_id,
        row_number() OVER (
          PARTITION BY extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id'
          ORDER BY (replaced_at IS NULL) DESC, seq DESC, started_at DESC, id DESC
        ) AS rank
      FROM conversation_parts
      WHERE conversation_id = :conversation_id AND part_type = 'tool_response'
        AND extra_metadata ? '{CACHED_TOOL_RESULT_KEY}'
        AND (extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id') = ANY(:cache_ids)
    )
    SELECT ranked.cache_id, {_PART_COLUMNS}
    FROM ranked JOIN conversation_parts p USING (id)
    WHERE ranked.rank <= 2
    ORDER BY ranked.cache_id, ranked.rank
    """  # noqa: S608  # QRY-5[module-constant]: only module constants CACHED_TOOL_RESULT_KEY and _PART_COLUMNS
)
# A saved response (even revoked) takes precedence over an in-flight request.
# This is one batched provenance read, never one execution lookup per reference.
_BULK_PROVENANCE_SQL = sa.text(
    f"""
    WITH ranked AS (
      SELECT id, row_number() OVER (
        PARTITION BY call_id
        ORDER BY (part_type = 'tool_response') DESC, (replaced_at IS NULL) DESC,
          seq DESC, started_at DESC, id DESC
      ) AS rank
      FROM conversation_parts
      WHERE conversation_id = :conversation_id AND call_id = ANY(:call_ids)
        AND part_type IN ('tool_request', 'tool_response')
    )
    SELECT {_PART_COLUMNS}
    FROM ranked JOIN conversation_parts p USING (id)
    WHERE ranked.rank <= 2
    ORDER BY p.call_id, ranked.rank
    """  # noqa: S608  # QRY-5[module-constant]: only the module constant _PART_COLUMNS
)
_CACHE_ID_RE = re.compile(r"cr_[a-f0-9]{12}")


class DatasetUnavailableError(ValueError):
    """An issued result cannot be publicly materialized or satisfy its declared dataset contract."""

    def __init__(self, message: str, *, tool_name: str | None) -> None:
        super().__init__(message)
        self.tool_name = tool_name


class DatasetNotDeclaredError(DatasetUnavailableError):
    """The cached result exists but its tool declares no view-bindable dataset."""

    def __init__(self, cache_id: str, tool_name: str) -> None:
        super().__init__(
            f"{cache_id} came from {tool_name}, which declares no column schema, so no view can bind it",
            tool_name=tool_name,
        )


class DatasetSourceMismatchError(DatasetUnavailableError):
    """The stored output does not satisfy the tool's current dataset declaration.

    A changed declaration or an older stored representation can cause this mismatch.
    The check establishes schema incompatibility, not when or why the result became invalid.
    Re-running the tool supplies a result validated against its current declaration.
    """

    def __init__(self, cache_id: str, tool_name: str, reason: str) -> None:
        super().__init__(
            f"{cache_id} from {tool_name} does not match its current dataset schema ({reason}). "
            f"Re-run {tool_name} and bind the cache_id it returns.",
            tool_name=tool_name,
        )


@dataclass(frozen=True, slots=True)
class PartialPeriods:
    column: str
    values: list[str]


@dataclass(frozen=True, slots=True)
class ResolvedDataset:
    cache_id: str
    tool_name: str
    tool_call_id: str
    created_at: datetime
    dataset: Dataset
    truncated: bool
    # Period labels (in ``column``) the source tool reports as partial; None when it declares no periods.
    partial_periods: PartialPeriods | None
    # Caption the source tool declares for views of this dataset; None when it declares none.
    note: str | None
    # Interval levels of a declared forecast dataset; None for any other dataset.
    forecast_levels: list[int] | None


class PublicCachedSource(NamedTuple):
    """Completed visible natural output; a live legacy mapping may supply its actual cache date.

    Durable handles need not have timestamps for raw rendering. Dataset snapshots
    validate the saved timestamp separately, without inventing a legacy date.
    """

    part: ConversationPartData
    value: Any
    tool_name: str
    tool_call_id: str
    legacy_cached_at: datetime | None = None


async def resolve_dataset(conversation_id: str, cache_id: str) -> ResolvedDataset | None:
    """The single-reference path uses exactly the same authority policy as a bulk bind."""
    return (await resolve_datasets(conversation_id, [cache_id])).get(cache_id)


def _part_from_row(row: RowMapping) -> ConversationPartData:
    return ConversationPartData(**{key: value for key, value in row.items() if key != "cache_id"})


def _public_source(
    part: ConversationPartData, cache_id: str, *, legacy_cached_at: datetime | None = None
) -> PublicCachedSource:
    try:
        value, tool_name, call_id = complete_cached_result_value(part)
        if historical_artifact_result_is_private(value, part):
            raise ValueError("has no public completed output")
    except ValueError as exc:
        raise DatasetUnavailableError(f"{cache_id} {exc}", tool_name=part.tool_name) from exc
    return PublicCachedSource(part, value, tool_name, call_id, legacy_cached_at)


async def _execution_sources(
    conversation_id: str, call_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, list[ConversationPartData]]:
    async with tenant_session_scope(session) as session:
        rows = (
            (
                await session.execute(
                    _BULK_PROVENANCE_SQL,
                    {"conversation_id": conversation_id, "call_ids": list(dict.fromkeys(call_ids))},
                )
            )
            .mappings()
            .all()
        )
    parts: dict[str, list[ConversationPartData]] = {}
    for row in rows:
        part = _part_from_row(row)
        parts.setdefault(row["call_id"], []).append(part)
    return parts


async def resolve_public_cached_sources(
    conversation_id: str, cache_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, PublicCachedSource | DatasetUnavailableError]:
    """Select public completed sources with cardinality-independent database round trips.

    Only genuinely absent durable aliases may use live-cache execution provenance.
    The returned tool result may precede atomic request completion/response apply.
    One shared outbox wake/deadline covers the set, including requests still marked
    running. A cache copy is never published without completed visible output.
    """
    unique_ids = tuple(dict.fromkeys(cache_ids))
    if any(not isinstance(ref, str) or _CACHE_ID_RE.fullmatch(ref) is None for ref in unique_ids):
        raise ValueError("ref must be an exact cr_ dataset identifier")
    if not unique_ids or get_tenant_id() != resolved_tenant_name():
        return {}
    async with tenant_session_scope(session) as read_session:
        rows = (
            (
                await read_session.execute(
                    _BULK_DURABLE_SOURCE_SQL, {"conversation_id": conversation_id, "cache_ids": list(unique_ids)}
                )
            )
            .mappings()
            .all()
        )
    candidates: dict[str, list[ConversationPartData]] = {}
    for row in rows:
        candidates.setdefault(row["cache_id"], []).append(_part_from_row(row))
    sources: dict[str, PublicCachedSource | DatasetUnavailableError] = {}
    for cache_id, parts in candidates.items():
        try:
            part = unique_active_result_source(parts)
            sources[cache_id] = _public_source(part, cache_id)
        except ValueError as exc:
            sources[cache_id] = (
                exc
                if isinstance(exc, DatasetUnavailableError)
                else DatasetUnavailableError(f"{cache_id} {exc}", tool_name=parts[0].tool_name)
            )
    missing = [cache_id for cache_id in unique_ids if cache_id not in candidates]
    pending = await get_sources(conversation_id, missing) if missing else {}
    if pending:
        # Capture before querying so an outbox commit between query and wait is not lost.
        cursor = await capture_conversation_stream_wake_cursor(conversation_id)
        deadline = asyncio.get_running_loop().time() + OUTBOX_READY_WAIT_SECONDS
        while pending:
            recorded = await _execution_sources(
                conversation_id, [source.tool_call_id for source in pending.values()], session=session
            )
            waiting = {}
            for cache_id, source in pending.items():
                try:
                    parts = recorded.get(source.tool_call_id, [])
                    responses = [part for part in parts if part.part_type == "tool_response"]
                    owners = responses or parts
                    if not owners:
                        # A cache copy alone cannot authorize public result materialization.
                        raise DatasetUnavailableError(f"{cache_id} has no recorded source", tool_name=source.tool_name)
                    try:
                        part = unique_active_result_source(owners)
                    except ValueError as exc:
                        raise DatasetUnavailableError(f"{cache_id} {exc}", tool_name=source.tool_name) from exc
                    if part.tool_name != source.tool_name:
                        raise DatasetUnavailableError(
                            f"{cache_id} does not match its recorded source", tool_name=source.tool_name
                        )
                    if responses:
                        if CACHED_TOOL_RESULT_KEY in part.extra_metadata:
                            handle = part.extra_metadata[CACHED_TOOL_RESULT_KEY]
                            if not isinstance(handle, dict) or handle.get("cache_id") != cache_id:
                                raise DatasetUnavailableError(
                                    f"{cache_id} does not match its saved handle", tool_name=source.tool_name
                                )
                        sources[cache_id] = _public_source(part, cache_id, legacy_cached_at=source.cached_at)
                    elif part.status in {"queued", "running", "completed"}:
                        waiting[cache_id] = source
                    else:
                        raise DatasetUnavailableError(
                            f"{cache_id} has no completed output; retry this reference when ready",
                            tool_name=source.tool_name,
                        )
                except DatasetUnavailableError as exc:
                    sources[cache_id] = exc
            if not waiting:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                for cache_id, source in waiting.items():
                    sources[cache_id] = DatasetUnavailableError(
                        f"{cache_id} output is not ready; retry the same reference", tool_name=source.tool_name
                    )
                break
            # One final durable read covers notification loss at the existing deadline.
            with suppress(asyncio.TimeoutError):
                await wait_for_conversation_stream_change(cursor, timeout_seconds=remaining)
            cursor = await capture_conversation_stream_wake_cursor(conversation_id)
            pending = waiting
    return {cache_id: sources[cache_id] for cache_id in unique_ids if cache_id in sources}


async def resolve_datasets(conversation_id: str, cache_ids: Sequence[str]) -> dict[str, ResolvedDataset]:
    """Apply the strict declared dataset contract after shared public source selection."""
    sources = await resolve_public_cached_sources(conversation_id, cache_ids)
    resolved = {}
    for cache_id, source in sources.items():
        if isinstance(source, DatasetUnavailableError):
            raise source
        if source.legacy_cached_at is not None:
            created_at = source.legacy_cached_at
        else:
            try:
                handle = source.part.extra_metadata[CACHED_TOOL_RESULT_KEY]
                created_at = datetime.fromisoformat(handle["cached_at"])
                if created_at.tzinfo is None or created_at.utcoffset() is None:
                    raise ValueError("cached_at must include a timezone")
            except (KeyError, TypeError, ValueError) as exc:
                raise DatasetUnavailableError(
                    f"{cache_id} has invalid saved cache metadata", tool_name=source.part.tool_name
                ) from exc
        resolved[cache_id] = _resolve_source(
            (source.value, source.tool_name, source.tool_call_id, created_at), conversation_id, cache_id
        )
    return resolved


def _resolve_source(source: tuple[Any, str, str, datetime], conversation_id: str, cache_id: str) -> ResolvedDataset:
    output, tool_name, tool_call_id, created_at = source
    declaration = dataset_declaration(tool_name)
    if declaration is None:
        raise DatasetNotDeclaredError(cache_id, tool_name)
    try:
        return _dataset_from_source(output, declaration, cache_id, tool_name, tool_call_id, created_at)
    except DatasetContractError as exc:
        logger.warning(
            "Stored dataset source does not satisfy its tool's declaration",
            event="dataset.source_mismatch",
            data={"conversation_id": conversation_id, "cache_id": cache_id, "tool_name": tool_name, "reason": str(exc)},
        )
        raise DatasetSourceMismatchError(cache_id, tool_name, str(exc)) from exc


def _dataset_from_source(
    output: Any,
    declaration: DatasetDeclaration,
    cache_id: str,
    tool_name: str,
    tool_call_id: str,
    created_at: datetime,
) -> ResolvedDataset:
    truncated = False
    if declaration.truncated_key is not None:
        truncated = output.get(declaration.truncated_key) if isinstance(output, dict) else None
        if not isinstance(truncated, bool):
            raise DatasetContractError(f"Dataset {declaration.truncated_key!r} must be a boolean")
    partial_periods = (
        PartialPeriods(column=declaration.periods.column, values=partial_period_labels(output, declaration.periods))
        if declaration.periods is not None
        else None
    )
    note: str | None = None
    if declaration.note_key is not None:
        note = output.get(declaration.note_key) if isinstance(output, dict) else None
        if not isinstance(note, str):
            raise DatasetContractError(f"Dataset {declaration.note_key!r} must be a string")
    forecast_levels: list[int] | None = None
    if declaration.forecast_levels_key is not None:
        levels = output.get(declaration.forecast_levels_key) if isinstance(output, dict) else None
        if not isinstance(levels, list) or not all(type(level) is int for level in levels):
            raise DatasetContractError(f"Dataset {declaration.forecast_levels_key!r} must be a list of integers")
        forecast_levels = levels
    return ResolvedDataset(
        cache_id=cache_id,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        created_at=created_at.astimezone(timezone.utc),
        dataset=parse_dataset(output, items_key=declaration.items_key, columns_key=declaration.columns_key),
        truncated=truncated,
        partial_periods=partial_periods,
        note=note,
        forecast_levels=forecast_levels,
    )


__all__ = [
    "DatasetNotDeclaredError",
    "DatasetSourceMismatchError",
    "DatasetUnavailableError",
    "PartialPeriods",
    "ResolvedDataset",
    "PublicCachedSource",
    "resolve_dataset",
    "resolve_datasets",
    "resolve_public_cached_sources",
]
