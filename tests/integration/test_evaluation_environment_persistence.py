"""PostgreSQL proof for durable, conversation-isolated eval mock state."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation, EvaluationEnvironmentSession
from framework.database.postgresql import PostgreSQLDatabase
from framework.evals import dispatcher
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import (
    EvalEnvironmentContribution,
    eval_environment_registry,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.mark.asyncio
async def test_eval_environment_state_survives_process_cache_reset_and_serializes_concurrent_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    environment_name = f"persist_{uuid4().hex}"
    conversation_ids = [f"conv_{uuid4().hex[:16]}" for _ in range(3)]
    owner_user_id = f"eval-environment-test-{uuid4().hex}"
    register_builtin_eval_environments()
    registry_snapshot = eval_environment_registry.snapshot()
    environment_root = tmp_path / environment_name
    environment_root.mkdir()
    (environment_root / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "eval_environment": environment_name,
                "initial_state": {"status": "pending"},
                "interactions": [
                    {
                        "tool": "write_status",
                        "arguments": {"status": "changed"},
                        "result": {"ok": True},
                        "access": "write",
                        "data_updates": {"status": "changed"},
                    },
                    {
                        "tool": "read_status",
                        "arguments": {},
                        "result": {"status": "changed"},
                        "access": "read",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    contribution = EvalEnvironmentContribution(name=environment_name, environment_root=environment_root.resolve())
    eval_environment_registry.register(contribution)

    @asynccontextmanager
    async def test_async_session():
        async with database.async_session_factory() as session:
            yield session

    monkeypatch.setattr(dispatcher, "get_async_session", test_async_session)
    try:
        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                Conversation(
                    id=conversation_id,
                    owner_user_id=owner_user_id,
                    title="Eval state test",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=f"attempt_{uuid4().hex}",
                )
                for conversation_id in conversation_ids
            )

        first_conversation, second_conversation, concurrent_conversation = conversation_ids
        assert await dispatcher.dispatch_eval_environment_tool(
            eval_environment=environment_name,
            conversation_id=first_conversation,
            tool_name="write_status",
            arguments={"status": "changed"},
        ) == {"ok": True}

        # A new loaded environment cache models another API process after restart.
        dispatcher.reset_eval_environment_runtime_for_testing()
        assert await dispatcher.dispatch_eval_environment_tool(
            eval_environment=environment_name,
            conversation_id=second_conversation,
            tool_name="write_status",
            arguments={"status": "changed"},
        ) == {"ok": True}
        assert await dispatcher.dispatch_eval_environment_tool(
            eval_environment=environment_name,
            conversation_id=first_conversation,
            tool_name="read_status",
            arguments={},
        ) == {"status": "changed"}
        assert await dispatcher.eval_environment_state_snapshot(environment_name, first_conversation) == {
            "status": "changed"
        }
        assert await dispatcher.eval_environment_state_snapshot(environment_name, concurrent_conversation) == {
            "status": "pending"
        }

        outcomes = await asyncio.gather(
            *(
                dispatcher.dispatch_eval_environment_tool(
                    eval_environment=environment_name,
                    conversation_id=concurrent_conversation,
                    tool_name="write_status",
                    arguments={"status": "changed"},
                )
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        assert outcomes.count({"ok": True}) == 1
        errors = [outcome for outcome in outcomes if isinstance(outcome, dispatcher.EvalEnvironmentDispatchError)]
        assert len(errors) == 1
        assert errors[0].error_type == "EVAL_ENVIRONMENT_ORDER_MISMATCH"

        environment_file = environment_root / "ENVIRONMENT.json"
        environment_file.write_text(environment_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        dispatcher.reset_eval_environment_runtime_for_testing()
        with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
            await dispatcher.dispatch_eval_environment_tool(
                eval_environment=environment_name,
                conversation_id=first_conversation,
                tool_name="read_status",
                arguments={},
            )
        assert exc_info.value.error_type == "EVAL_ENVIRONMENT_SESSION_MISMATCH"

        async with database.async_session_factory() as session:
            persisted_sessions = await session.scalar(
                select(func.count())
                .select_from(EvaluationEnvironmentSession)
                .where(EvaluationEnvironmentSession.conversation_id.in_(conversation_ids))
            )
            assert persisted_sessions == 3

        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
        async with database.async_session_factory() as session:
            remaining_sessions = await session.scalar(
                select(func.count())
                .select_from(EvaluationEnvironmentSession)
                .where(EvaluationEnvironmentSession.conversation_id.in_(conversation_ids))
            )
            assert remaining_sessions == 0
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
        eval_environment_registry.restore(registry_snapshot)
        dispatcher.reset_eval_environment_runtime_for_testing()
        await database.close()
