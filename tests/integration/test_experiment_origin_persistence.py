"""Real PostgreSQL coverage for the server-owned experiment conversation origin."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE, ConversationData
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.postgresql import PostgreSQLSessionPool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_experiment_origin_round_trips_through_conversations(requires_database) -> None:
    """The eval route's experiment origin survives the same database API used by chat."""
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    conversation_id = f"experiment-origin-{uuid4().hex}"
    origin_id = str(uuid4())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conversation = ConversationData(
        id=conversation_id,
        owner_user_id=f"eval-user-{uuid4().hex}",
        title=None,
        agent_id=None,
        created_at=now,
        updated_at=now,
        origin_type=EXPERIMENT_ORIGIN_TYPE,
        origin_id=origin_id,
        origin_metadata={"surface": "internal_eval"},
    )

    initialized = False
    created = False
    try:
        await database.initialize()
        initialized = True
        await ConversationStore(database).create_conversation(conversation, current_principal=get_auth_principal)
        created = True
        persisted = await ConversationStore(database).get_conversation(conversation_id)

        assert persisted is not None
        assert persisted.origin_type == EXPERIMENT_ORIGIN_TYPE
        assert persisted.origin_id == origin_id
        assert persisted.origin_metadata == {"surface": "internal_eval"}
    finally:
        if created:
            await ConversationStore(database).delete_conversation(conversation_id)
        if initialized:
            await database.close()
