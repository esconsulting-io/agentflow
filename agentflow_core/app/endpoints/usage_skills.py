"""Skill-usage report rows, their SQL and their keyset cursor (``GET /admin/usage/metrics/skills``).

Rows rank by calls, then by a stable digest of the skill name and file (unnamed rows last). The cursor carries the
last row's rank key and the window start the first page resolved, so later pages neither skip nor repeat rows and do
not drift as a relative ``range`` slides. The digest keeps the cursor short however long a recorded name or path is.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import status
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.api_errors import ApiError
from agentflow_core.billing.usage_cache_metrics import UsageRange
from agentflow_core.error_codes import ErrorCode
from agentflow_core.listing_cursor import decode_keyset_cursor, encode_keyset_cursor


class SkillUsageRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_name: str | None
    file_path: str | None
    calls: int
    successful_reads: int
    failed_calls: int
    listings: int
    searches: int
    other_calls: int


class SkillUsageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range: UsageRange
    since: str
    rows: list[SkillUsageRow]
    has_more: bool
    next_cursor: str | None = None


_ORDER = "calls:desc,skill_null:asc,skill_key:asc,file_null:asc,file_key:asc"
_FIELDS = ("since", "calls", "skill_null", "skill_key", "file_null", "file_key")


@dataclass(frozen=True)
class SkillUsagePosition:
    """The rank key of a page's last row, plus the window start the first page resolved."""

    since: datetime
    calls: int
    skill_null: int
    skill_key: str
    file_null: int
    file_key: str

    def encode(self, *, context: str) -> str:
        values = {field: str(getattr(self, field)) for field in _FIELDS}
        values["since"] = self.since.isoformat()
        return encode_keyset_cursor(values, context=context, order=_ORDER)

    def params(self) -> dict[str, object]:
        return {
            "after_neg_calls": -self.calls,
            "after_skill_null": self.skill_null,
            "after_skill_key": self.skill_key,
            "after_file_null": self.file_null,
            "after_file_key": self.file_key,
        }


def decode_skill_usage_cursor(cursor: str, *, context: str) -> SkillUsagePosition:
    try:
        values = decode_keyset_cursor(cursor, context=context, order=_ORDER, fields=_FIELDS)
        since = datetime.fromisoformat(values["since"])
        flags = (int(values["skill_null"]), int(values["file_null"]))
        if since.tzinfo is None or any(flag not in (0, 1) for flag in flags):
            raise ValueError("invalid skill-usage position")
        return SkillUsagePosition(
            since=since.astimezone(timezone.utc),
            calls=int(values["calls"]),
            skill_null=flags[0],
            skill_key=values["skill_key"],
            file_null=flags[1],
            file_key=values["file_key"],
        )
    except ValueError as exc:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched skill-usage cursor."
        ) from exc


def skill_usage_page(
    rows: Sequence[Mapping[str, Any]], *, range_: UsageRange, since: datetime, limit: int, cursor_context: str
) -> SkillUsageResponse:
    """Trim the look-ahead row; the last returned row is the next page's position."""
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = SkillUsagePosition(
            since=since,
            calls=int(last["calls"]),
            skill_null=int(last["skill_null"]),
            skill_key=str(last["skill_key"]),
            file_null=int(last["file_null"]),
            file_key=str(last["file_key"]),
        ).encode(context=cursor_context)
    return SkillUsageResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        rows=[SkillUsageRow(**{field: row[field] for field in SkillUsageRow.model_fields}) for row in page],
        has_more=next_cursor is not None,
        next_cursor=next_cursor,
    )
