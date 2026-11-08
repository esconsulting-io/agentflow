"""Resolve a ``cr_…`` id to the declared dataset its tool call produced.

The durable source is the ``tool_response`` conversation part, which persists
the full tool output and carries the cache id in
``extra_metadata.cached_tool_result.cache_id``; resolution therefore keeps
working after the ``cached_results`` row expires. ``cached_results`` is read
only for the short window before the outbox has applied that part.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa

from framework.database.connection import get_async_session
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import CACHED_TOOL_RESULT_KEY
from framework.tools.datasets import Dataset, DatasetContractError, parse_dataset, partial_period_labels
from framework.tools.result_cache import get_result_cache
from framework.tools.result_summarizers import DatasetDeclaration, dataset_declaration

logger = get_logger()

# Served by the partial expression index ``idx_cp_cached_result_lookup``: one bounded probe.
_DURABLE_SOURCE_SQL = sa.text(
    f"""
    SELECT output_data, tool_name, call_id, extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cached_at' AS cached_at
    FROM conversation_parts
    WHERE conversation_id = :conversation_id
      AND part_type = 'tool_response'
      AND extra_metadata ? '{CACHED_TOOL_RESULT_KEY}'
      AND (extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id') = :cache_id
    LIMIT 1
    """
)


class DatasetUnavailableError(ValueError):
    """A tool call in this conversation issued the cache id, but its stored output is not a bindable dataset."""

    def __init__(self, message: str, *, tool_name: str) -> None:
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

    Every dataset is validated against its declaration before it is cached, so a stored output that fails
    validation predates that declaration (for example, a result persisted as a client-bounded preview
    before full rows were retained). The rows cannot be recovered; the tool must be run again.
    """

    def __init__(self, cache_id: str, tool_name: str, reason: str) -> None:
        super().__init__(
            f"{cache_id} came from {tool_name} before its rows were stored as a bindable dataset ({reason}). "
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


async def _durable_source(conversation_id: str, cache_id: str) -> tuple[Any, str, str, datetime] | None:
    async with get_async_session() as session:
        row = (
            await session.execute(_DURABLE_SOURCE_SQL, {"conversation_id": conversation_id, "cache_id": cache_id})
        ).first()
    if row is None:
        return None
    return row.output_data, row.tool_name, row.call_id, datetime.fromisoformat(row.cached_at)


async def resolve_dataset(conversation_id: str, cache_id: str) -> ResolvedDataset | None:
    """Resolve ``cache_id`` within one conversation of the bound tenant.

    Returns ``None`` when no tool call in this conversation issued the id.
    Raises ``DatasetNotDeclaredError`` when the producing tool declares no
    dataset and ``DatasetSourceMismatchError`` when its stored output does not
    satisfy the declaration; both are ``DatasetUnavailableError``.
    """
    source = await _durable_source(conversation_id, cache_id)
    if source is None:
        pending = await get_result_cache().get_source(conversation_id, cache_id)
        if pending is None:
            return None
        source = (pending.data, pending.tool_name, pending.tool_call_id, pending.cached_at)
    return _resolve_source(source, conversation_id, cache_id)


_BULK_DURABLE_SOURCE_SQL = sa.text(
    f"""
    SELECT DISTINCT ON (extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id')
      extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id' AS cache_id,
      output_data, tool_name, call_id,
      extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cached_at' AS cached_at
    FROM conversation_parts
    WHERE conversation_id = :conversation_id
      AND part_type = 'tool_response'
      AND extra_metadata ? '{CACHED_TOOL_RESULT_KEY}'
      AND (extra_metadata -> '{CACHED_TOOL_RESULT_KEY}' ->> 'cache_id') = ANY(:cache_ids)
    """
)


async def resolve_datasets(conversation_id: str, cache_ids: Sequence[str]) -> dict[str, ResolvedDataset]:
    """Resolve many conversation datasets with one durable and at most one pending-cache read."""
    unique_ids = tuple(dict.fromkeys(cache_ids))
    if not unique_ids:
        return {}
    async with get_async_session() as session:
        rows = (
            await session.execute(
                _BULK_DURABLE_SOURCE_SQL, {"conversation_id": conversation_id, "cache_ids": list(unique_ids)}
            )
        ).all()
    sources = {
        row.cache_id: (row.output_data, row.tool_name, row.call_id, datetime.fromisoformat(row.cached_at))
        for row in rows
    }
    missing = [cache_id for cache_id in unique_ids if cache_id not in sources]
    if missing:
        sources.update(
            {
                cache_id: (source.data, source.tool_name, source.tool_call_id, source.cached_at)
                for cache_id, source in (await get_result_cache().get_sources(conversation_id, missing)).items()
            }
        )
    return {
        cache_id: _resolve_source(sources[cache_id], conversation_id, cache_id)
        for cache_id in unique_ids
        if cache_id in sources
    }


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
    "resolve_dataset",
]
