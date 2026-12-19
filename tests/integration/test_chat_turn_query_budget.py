"""A chat turn's database work stays bounded as the agent's catalog and the conversation grow."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
import re
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.utils.async_tasks import drain_background_tasks
from tests.integration.test_conversation_system_prompt_frozen import _Conversation, _newest_user_text

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CATALOG_SIZE = 25
# 177 when written, for a root turn that calls one sub-agent. Raise it only for a read or write the turn needs.
_TURN_STATEMENTS = 180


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


async def test_a_turn_runs_the_same_queries_for_a_larger_catalog_and_a_longer_conversation(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delegated chat turn (a root and one sub-agent) queries once per assigned skill, artifact type or
    earlier message, or when a change adds another full read of the conversation or of the agent's resources."""
    conversation = _Conversation(monkeypatch)
    await conversation.start()
    db = await get_database()
    engine = db.engine.sync_engine

    async def turn(text: str) -> Counter[str]:
        with _recorded_statements(engine) as counts:
            await conversation.send(text, conversation_id)
            await drain_background_tasks()
        return counts

    conversation_id = await conversation.send("Turn one.")
    await drain_background_tasks()
    small = await turn("Turn two.")
    suffix = uuid4().hex[:8]
    ids = await _assign_catalog(conversation.agent_id, suffix)
    try:
        await conversation.send("Turn three.", conversation_id)
        await drain_background_tasks()
        large = await turn("Turn four.")
        assert f"budget_{suffix}_00" in _newest_user_text(conversation.llm.root_calls[-1])  # The turn read the catalog.
        assert large == small
        assert large.total() <= _TURN_STATEMENTS
    finally:
        async with db.async_session_factory() as session, session.begin():
            for table in ("skills", "artifacts"):
                await session.execute(sa.text(f"DELETE FROM {table} WHERE id = ANY(:ids)"), {"ids": ids})
