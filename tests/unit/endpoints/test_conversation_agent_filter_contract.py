"""Conversation list/count reads keep the agent filter's error contract on the metadata path."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
import pytest

import app.endpoints.conversations as conversations_endpoint
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.conversation_pages import ConversationPage
from framework.models.agent_models import AgentConfig
import framework.services.agent_catalog_service as catalog_service
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.unit

AGENT_ID = "11111111-1111-1111-1111-111111111111"
USER = authenticated_principal_fixture(user_id="agent-filter-reader", tenant_name="syncly")
LIST_ALL = {
    "request": Request({"type": "http", "headers": [], "query_string": b""}),
    "current_user": USER,
    "limit": 50,
    "cursor": None,
    "owner_user_id": None,
    "owner_user_ids": None,
    "agent_id": AGENT_ID,
    "created_from": None,
    "created_before": None,
    "topic_id": None,
    "feedback": None,
    "scope": "visible",
    "origin_type": None,
    "context_ref_system": None,
    "context_ref_type": None,
    "context_ref_id": None,
    "context_ref_relationship": None,
    "exclude_origin_type": None,
    "attention_status": None,
    "access_level": None,
    "unread": None,
}
COUNTS = {
    key: LIST_ALL[key]
    for key in (
        "current_user",
        "agent_id",
        "scope",
        "origin_type",
        "context_ref_system",
        "context_ref_type",
        "context_ref_id",
        "context_ref_relationship",
        "exclude_origin_type",
        "access_level",
        "unread",
    )
}


@pytest.fixture
def agent_row(monkeypatch):
    """Endpoint-owned session and the real agent lookup over one in-memory agent row."""

    @asynccontextmanager
    async def session_factory():
        yield AsyncMock()

    db = SimpleNamespace(async_session_factory=session_factory, get_agent=AsyncMock(return_value=None))
    monkeypatch.setattr(conversations_endpoint, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(catalog_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    for name in ("list_conversations", "count_conversations", "count_conversation_inbox"):
        monkeypatch.setattr(conversations_endpoint.ConversationService, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "list_conversation_page",
        AsyncMock(return_value=ConversationPage([], False)),
    )
    return db


@pytest.mark.asyncio
async def test_agent_filter_reports_invalid_agent_metadata_as_registry_unavailable(agent_row) -> None:
    """A malformed agent row stays a retryable 503, never a 400 with internal detail or a 500."""
    agent_row.get_agent.return_value = AgentConfig(
        id=AGENT_ID,
        name="Custom Helper",
        description="d",
        is_active=True,
        is_system_agent=False,
        metadata={"require_approval": "yes"},
    )

    with pytest.raises(AgentRegistryUnavailable):
        await conversations_endpoint.count_conversation_inbox(**COUNTS)
    with pytest.raises(AgentRegistryUnavailable):
        await conversations_endpoint.list_all_conversations(**LIST_ALL)
    with pytest.raises(AgentRegistryUnavailable):
        await conversations_endpoint.list_conversations(
            limit=50, offset=0, current_user=USER, agent_id=AGENT_ID, include_total=True, attention_status=None
        )


INVALID_FILTERS = [
    ({"context_ref_system": "x"}, 400),
    ({"created_from": date(2026, 2, 1), "created_before": date(2026, 1, 1)}, 422),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("invalid", "filter_status"), INVALID_FILTERS)
async def test_unknown_agent_filter_is_reported_before_other_filter_errors(agent_row, invalid, filter_status) -> None:
    """A request that is invalid twice keeps answering 404 for its unknown agent."""
    with pytest.raises(HTTPException) as raised:
        await conversations_endpoint.list_all_conversations(**{**LIST_ALL, **invalid})
    assert raised.value.status_code == 404
    assert raised.value.detail == f"Agent with ID '{AGENT_ID}' not found"
    if "context_ref_system" in invalid:
        with pytest.raises(HTTPException) as raised:
            await conversations_endpoint.count_conversation_inbox(**{**COUNTS, **invalid})
        assert raised.value.status_code == 404

    # Without an agent filter, or with a known agent, the filter error is unchanged.
    with pytest.raises(HTTPException) as raised:
        await conversations_endpoint.list_all_conversations(**{**LIST_ALL, **invalid, "agent_id": None})
    assert raised.value.status_code == filter_status
    agent_row.get_agent.return_value = AgentConfig(
        id=AGENT_ID, name="Custom Helper", description="d", is_system_agent=False
    )
    with pytest.raises(HTTPException) as raised:
        await conversations_endpoint.list_all_conversations(**{**LIST_ALL, **invalid})
    assert raised.value.status_code == filter_status


@pytest.mark.asyncio
async def test_valid_agent_filtered_read_validates_the_agent_once_on_the_read_lease(agent_row) -> None:
    agent_row.get_agent.return_value = AgentConfig(
        id=AGENT_ID, name="Custom Helper", description="d", is_system_agent=False
    )
    conversations_endpoint.ConversationService.count_conversations.return_value = 0

    await conversations_endpoint.list_all_conversations(**LIST_ALL)

    agent_row.get_agent.assert_awaited_once()
    assert agent_row.get_agent.await_args.kwargs["session"] is not None
