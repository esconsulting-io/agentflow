"""Typed inputs and results for live conversation cursor pages."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from agentflow_core.database.base import ConversationData


@dataclass(frozen=True, slots=True)
class ConversationPagePosition:
    updated_at: datetime
    id: str


@dataclass(frozen=True, slots=True)
class ConversationPageFilters:
    user_id: str | None = None
    owner_user_id: str | None = None
    owner_user_ids: tuple[str, ...] | None = None
    agent_id: str | None = None
    feedback: str | None = None
    topic_id: str | None = None
    created_from: date | None = None
    created_before: date | None = None
    origin_type: str | None = None
    metadata_contains: dict[str, Any] | None = None
    context_ref_filter: dict[str, str] | None = None
    exclude_origin_type: str | None = None
    title_query: str | None = None
    attention_status: str | None = None
    attention_user_id: str | None = None
    access_level: str | None = None
    unread: bool | None = None
    viewer_user_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationPage:
    conversations: list[ConversationData]
    has_more: bool
