"""A chat turn's database work stays bounded as the agent's catalog and the conversation grow."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
import re
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import capture_conversation_stream_wake_cursor
from agentflow_core.settings.settings_service import get_settings_service
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.integration.test_conversation_system_prompt_frozen import (  # noqa: F401
    _TIMEZONE,
    _Conversation,
    _newest_user_text,
    conversation,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CATALOG_SIZE = 25
# 177 when written, for a root turn that calls one sub-agent. Raise it only for a read or write the turn needs.
_TURN_STATEMENTS = 180
_TURN_WAKES = 11


@contextmanager
def _recorded_statements(engine: sa.Engine) -> Iterator[Counter[str]]:
    """Statements sent while open, counted by SQL text with the length of IN lists removed."""
    counts: Counter[str] = Counter()

    def record(_conn, _cursor, statement, *_args) -> None:
        text = re.sub(r"\(\$\d+(::\w+)?(, \$\d+(::\w+)?)*\)", "(...)", " ".join(statement.split()))
        counts[re.sub(r"\$\d+", "$", text)] += 1

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield counts
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def _assign_catalog(agent_id: str, suffix: str) -> list[UUID]:
    """Give the agent ``_CATALOG_SIZE`` more skills and artifact types."""
    ids = [uuid4() for _ in range(_CATALOG_SIZE)]
    async with (await get_database()).async_session_factory() as session, session.begin():
        for index, ident in enumerate(ids):
            row = {"id": ident, "agent": agent_id, "name": f"budget_{suffix}_{index:02}"}
            for statement in (
                "INSERT INTO skills (id,name,description,body,archived_at) VALUES (:id,:name,'Fixture','Body',NULL)",
                "INSERT INTO artifacts (id,name,description,body,label,archived_at) "
                "VALUES (:id,:name,'Fixture','Body','Fixture',NULL)",
                "INSERT INTO agent_skills (agent_id,skill_id,archived_at) VALUES (:agent,:id,NULL)",
                "INSERT INTO agent_artifacts (agent_id,artifact_id,archived_at) VALUES (:agent,:id,NULL)",
            ):
                statement_row = {key: value for key, value in row.items() if f":{key}" in statement}
                await session.execute(sa.text(statement), statement_row)
    return ids


async def _store_timezone(user_id: str) -> None:
    """Store the timezone the turns send, as a user's first turn does in the background.

    That write clears the user's cached prompt blocks. Left to turn one it can also clear a sub-agent's blocks warmed by
    the same turn, and turn two then rebuilds them.
    """
    settings = await get_settings_service()
    stored = settings.capture_client_timezone(
        user_id, client_timezone=_TIMEZONE, user_settings=await settings.get_settings(user_id)
    )
    assert stored is not None
    await stored


async def test_a_turn_runs_the_same_queries_for_a_larger_catalog_and_a_longer_conversation(
    conversation: _Conversation,  # noqa: F811
) -> None:
    """Fails when a delegated chat turn (a root and one sub-agent) queries once per assigned skill, artifact type or
    earlier message, or when a change adds another full read of the conversation or of the agent's resources."""
    conversation.llm.delegates = True
    db = await get_database()
    engine = db.engine.sync_engine

    async def turn(text: str) -> tuple[Counter[str], int]:
        before = await capture_conversation_stream_wake_cursor(conversation_id)
        with _recorded_statements(engine) as counts:
            await conversation.send(text, conversation_id)
            await drain_background_tasks()
        after = await capture_conversation_stream_wake_cursor(conversation_id)
        return counts, after.local_generation - before.local_generation

    await _store_timezone(conversation.principal.user_id)
    conversation_id = await conversation.send("Turn one.")
    await drain_background_tasks()
    small, small_wakes = await turn("Turn two.")
    suffix = uuid4().hex[:8]
    ids = await _assign_catalog(conversation.agent_id, suffix)
    try:
        await conversation.send("Turn three.", conversation_id)
        await drain_background_tasks()
        large, large_wakes = await turn("Turn four.")
        assert f"budget_{suffix}_00" in _newest_user_text(conversation.llm.root_calls[-1])  # The turn read the catalog.
        assert large == small
        # Each wake is one Redis round trip.
        assert large_wakes == small_wakes
        assert 0 < large_wakes <= _TURN_WAKES, large_wakes
        assert large.total() <= _TURN_STATEMENTS
    finally:
        async with db.async_session_factory() as session, session.begin():
            for table in ("skills", "artifacts"):
                await session.execute(sa.text(f"DELETE FROM {table} WHERE id = ANY(:ids)"), {"ids": ids})
