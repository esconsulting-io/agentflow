"""Serve Agent Lab sessions through the conversation access check and conversation store."""

from unittest.mock import AsyncMock

import pytest

from agentflow_core.database.base import ConversationData


def serve_agent_lab_sessions(monkeypatch: pytest.MonkeyPatch, *conversations: ConversationData) -> AsyncMock:
    """Grant access and return each stored conversation by ID; unknown IDs read as missing.

    Returns the access check so tests can assert the access level an endpoint required.
    """
    stored = {conversation.id: conversation for conversation in conversations}
    require_access = AsyncMock()

    async def get_conversation(conversation_id: str) -> ConversationData | None:
        return stored.get(conversation_id)

    monkeypatch.setattr(
        "agentflow_core.app.endpoints.agent_lab_session_state.require_conversation_access", require_access
    )
    monkeypatch.setattr("agentflow_core.app.endpoints.agent_lab.ConversationService.get_conversation", get_conversation)
    return require_access
