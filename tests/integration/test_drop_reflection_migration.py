"""Revision 0381 keeps stored Agent Lab settings and evaluation comparisons usable after reflection is removed."""

from __future__ import annotations

from collections.abc import Callable
import importlib
import json
from typing import Any
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from app.endpoints.shared import AgentRuntimeOverrides
from framework.database.migration_models import Agent, EvaluationCandidateAttempt, EvaluationQuestion, EvaluationRun
from framework.models.agent_lab_recommendations import AgentLabStoredProposal
from framework.services import evaluation_config_integrity as integrity
from migrations import model_retirement
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

_OWNER = canonical_test_user_id("reflection-removal")


def _proposal(proposal_id: str, changes: list[dict], runtime_overrides: dict) -> dict:
    return {
        "proposal": {
            "id": proposal_id,
            "title": "Stored title",
            "hypothesis": "Stored hypothesis.",
            "changes": changes,
            "effective_config": {"runtime_overrides": runtime_overrides},
            "expected_tradeoffs": "Stored tradeoffs.",
        },
        "status": "recommended",
        "revision": 0,
    }


_REFLECTION_CHANGE = {"path": "enable_reflection", "operation": "set", "value": True, "rationale": "Critique it."}
_TEMPERATURE_CHANGE = {"path": "temperature", "operation": "set", "value": 0.2, "rationale": "Steadier answers."}


@pytest.mark.asyncio
async def test_stored_agent_lab_settings_drop_the_reflection_choice_and_still_validate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stored Agent Lab candidate, recommendation or message keeps an ``enable_reflection`` choice that
    the current settings models reject, when a recommendation that only toggled reflection survives, or when another
    stored choice is lost."""
    migration = importlib.import_module("migrations.versions.0381_drop_reflection")
    conversation_id = f"conv_{uuid.uuid4().hex}"
    part_id = f"part_{uuid.uuid4().hex}"
    session_metadata = {
        "agent_lab": {
            "candidates": [
                {
                    "id": "candidate-1",
                    "runtime_defaults": {"temperature": 0.5, "enable_reflection": False},
                    "runtime_overrides": {"enable_reflection": True, "max_tokens": 400},
                }
            ],
            "source_seed": {"source_runtime_defaults": {"enable_reflection": False}},
            "auto": {
                "mode": "auto",
                "proposals": [
                    _proposal("reflection-only", [_REFLECTION_CHANGE], {"enable_reflection": True}),
                    _proposal("no-changes", [], {}),
                    _proposal(
                        "mixed",
                        [_REFLECTION_CHANGE, _TEMPERATURE_CHANGE],
                        {"enable_reflection": True, "temperature": 0.2},
                    ),
                ],
            },
        }
    }
    message_metadata = {
        "agent_lab_event": "message",
        "responses": [
            {
                "candidate_id": "candidate-1",
                "message_id": "message-1",
                "runtime_overrides": {"enable_reflection": True, "temperature": 0.3},
                "effective_config": {"runtime_overrides": {"enable_reflection": True}},
            }
        ],
    }
    async with disposable_guardrail_tenant("drop-reflection") as (_tenant, db):
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO conversations (id, title, owner_user_id, origin_type, extra_metadata) "
                    "VALUES (:id, 'Agent Lab', :owner, 'agent_lab', CAST(:metadata AS jsonb))"
                ),
                {"id": conversation_id, "owner": _OWNER, "metadata": json.dumps(session_metadata)},
            )
            await session.execute(
                sa.text(
                    "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, extra_metadata) "
                    "VALUES (:id, :conversation_id, 'agent_text', 1, '', CAST(:metadata AS jsonb))"
                ),
                {"id": part_id, "conversation_id": conversation_id, "metadata": json.dumps(message_metadata)},
            )
            await session.commit()

        engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                migration.upgrade()
        finally:
            engine.dispose()

        async with db.async_session_factory() as session:
            lab = (
                await session.scalar(
                    sa.text("SELECT extra_metadata FROM conversations WHERE id = :id"), {"id": conversation_id}
                )
            )["agent_lab"]
            message = await session.scalar(
                sa.text("SELECT extra_metadata FROM conversation_parts WHERE id = :id"), {"id": part_id}
            )
            agent_columns = set(
                (
                    await session.execute(
                        sa.text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'agents' AND column_name LIKE '%reflection%'"
                        )
                    )
                ).scalars()
            )
            await session.execute(
                sa.text("DELETE FROM conversation_parts WHERE conversation_id = :id"), {"id": conversation_id}
            )
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.commit()

    candidate = lab["candidates"][0]
    assert candidate["runtime_defaults"] == {"temperature": 0.5}
    assert candidate["runtime_overrides"] == {"max_tokens": 400}
    assert lab["source_seed"]["source_runtime_defaults"] == {}
    for overrides in (candidate["runtime_defaults"], candidate["runtime_overrides"]):
        AgentRuntimeOverrides.model_validate(overrides)
    untouched, stored = lab["auto"]["proposals"]
    assert untouched == _proposal("no-changes", [], {})
    proposal = AgentLabStoredProposal.model_validate(stored).proposal
    assert proposal.id == "mixed"
    assert [change.path.value for change in proposal.changes] == ["temperature"]
    assert proposal.effective_config.runtime_overrides == {"temperature": 0.2}
    (response,) = message["responses"]
    assert response["runtime_overrides"] == {"temperature": 0.3}
    assert response["effective_config"]["runtime_overrides"] == {}
    assert agent_columns == set()


def _run_migration(monkeypatch: pytest.MonkeyPatch, migration: Any, db: Any, step: Callable[[], None]) -> None:
    engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            monkeypatch.setattr(migration, "op", operations)
            monkeypatch.setattr(model_retirement, "op", operations)
            step()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_saved_comparisons_still_run_again_and_adopt_and_lab_sources_must_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a saved evaluation configuration written while the agent had reflection settings no longer matches
    the agent once 0381 drops them, so run again, adopt or Improve in Lab refuse it; when a Lab source fingerprint from
    before the drop is accepted instead of refused as changed; when the evaluation tables keep an
    ``enable_reflection`` choice; when the downgrade does not restore the columns; or when a later model retirement
    cannot run on the dropped schema."""
    migration = importlib.import_module("migrations.versions.0381_drop_reflection")
    agent_id = f"agent_{uuid.uuid4().hex}"
    run_id, question_id, attempt_id = (f"{kind}_{uuid.uuid4().hex}" for kind in ("run", "question", "attempt"))
    conversation_id = f"conv_{uuid.uuid4().hex}"
    async with disposable_guardrail_tenant("drop-reflection-evals") as (_tenant, db):
        _run_migration(monkeypatch, migration, db, migration.downgrade)
        async with db.async_session_factory() as session, session.begin():
            session.add(
                Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4"})
            )
        async with db.async_session_factory() as session, session.begin():
            restored = (
                await session.execute(
                    sa.text(
                        "SELECT enable_reflection, max_reflection_attempts, reflection_model, reflection_criteria "
                        "FROM agents WHERE id = :id"
                    ),
                    {"id": agent_id},
                )
            ).one()
            await session.execute(
                sa.text(
                    "UPDATE agents SET enable_reflection = true, reflection_model = 'openai/gpt-5.4', "
                    "reflection_criteria = 'Cite a source.' WHERE id = :id"
                ),
                {"id": agent_id},
            )
        saved = (await integrity.capture_configuration(agent_id, _OWNER)).model_dump(mode="json")
        source_fingerprint = await integrity.configuration_fingerprint(agent_id, _OWNER)
        assert saved["definition"]["agents"][0]["enable_reflection"] is True
        link = {"run_id": run_id, "attempt_id": attempt_id, "source_config_fingerprint": source_fingerprint}
        async with db.async_session_factory() as session, session.begin():
            session.add(
                EvaluationRun(
                    id=run_id,
                    owner_user_id=_OWNER,
                    judge_model_id="openai/gpt-5.4",
                    judge_reasoning={"mode": "omitted"},
                    judge_request_overrides={"max_tokens": 400, "enable_reflection": True},
                    agent_configuration=saved,
                    source_evaluation=link,
                )
            )
            await session.flush()
            session.add(EvaluationQuestion(id=question_id, run_id=run_id, position=0, turns=[]))
            await session.flush()
            session.add(
                EvaluationCandidateAttempt(
                    id=attempt_id,
                    question_id=question_id,
                    agent_id=agent_id,
                    candidate_position=0,
                    request_overrides={"temperature": 0.2, "enable_reflection": True},
                )
            )
            await session.execute(
                sa.text(
                    "INSERT INTO conversations (id, title, owner_user_id, origin_type, extra_metadata) "
                    "VALUES (:id, 'Improve evaluation', :owner, 'agent_lab', CAST(:metadata AS jsonb))"
                ),
                {
                    "id": conversation_id,
                    "owner": _OWNER,
                    "metadata": json.dumps({"agent_lab": {"evaluation_source": link}}),
                },
            )

        _run_migration(monkeypatch, migration, db, migration.upgrade)

        async with db.async_session_factory() as session:
            run = (
                await session.execute(
                    sa.text(
                        "SELECT judge_request_overrides, agent_configuration, source_evaluation "
                        "FROM evaluation_runs WHERE id = :id"
                    ),
                    {"id": run_id},
                )
            ).one()
            attempt_overrides = await session.scalar(
                sa.text("SELECT request_overrides FROM evaluation_candidate_attempts WHERE id = :id"),
                {"id": attempt_id},
            )
            session_source = (
                await session.scalar(
                    sa.text("SELECT extra_metadata FROM conversations WHERE id = :id"), {"id": conversation_id}
                )
            )["agent_lab"]["evaluation_source"]
        # Run again, adopt and Improve in Lab check the saved configuration; Lab continuation checks the source.
        await integrity.require_configuration_fingerprint(
            agent_id, _OWNER, run.agent_configuration["fingerprint"], snapshot=True
        )
        with pytest.raises(integrity.EvaluationConfigurationConflict, match="start a new comparison"):
            await integrity.require_configuration_fingerprint(
                agent_id, _OWNER, session_source["source_config_fingerprint"]
            )
        live = await integrity.capture_configuration(agent_id, _OWNER)
        # The frozen retirement steps select live provider configurations by ``deleted_at``, which 0480 replaced
        # with ``archived_at``; restore the column they read (the hash-locked helper cannot change).
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("ALTER TABLE llm_configurations ADD COLUMN IF NOT EXISTS deleted_at timestamp")
            )
        _run_migration(
            monkeypatch,
            migration,
            db,
            lambda: model_retirement.retire_models(
                model_retirement.ModelRetirement(
                    replacements={"openai/model-retired-after-0381": "openai/gpt-5.4"},
                    accepted_reasoning_modes={"openai/gpt-5.4": ("omitted",)},
                    supported_efforts={"openai/gpt-5.4": ("low",)},
                    provider="openai",
                )
            ),
        )
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.execute(sa.text("DELETE FROM evaluation_runs WHERE id = :id"), {"id": run_id})
            await session.execute(sa.text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})

    assert tuple(restored) == (False, 3, None, None)
    assert run.judge_request_overrides == {"max_tokens": 400}
    assert attempt_overrides == {"temperature": 0.2}
    assert "enable_reflection" not in run.agent_configuration["definition"]["agents"][0]
    assert run.agent_configuration["fingerprint"] != saved["fingerprint"]
    assert run.agent_configuration["definition"] == live.model_dump(mode="json")["definition"]
    assert session_source["source_config_fingerprint"] == source_fingerprint
    assert run.source_evaluation == link
