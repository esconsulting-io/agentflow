"""``agentflow_core/migrations/model_retirement_v2.py`` retires models on a schema migrated to head (after 0480).

The frozen ``migrations/model_retirement.py`` reads ``llm_configurations.deleted_at``, which 0480 replaced with
``archived_at``; these tests run its successor against the current schema so a later retirement revision can rely on it.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.migration_models import Agent
from agentflow_core.migrations import model_retirement_v2
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database]

RETIRED = "openai/model-retired-after-0480"
REPLACEMENT = "openai/gpt-5.4"
KEPT = "openai/gpt-5.4-mini"
_RETIREMENT = model_retirement_v2.ModelRetirement(
    replacements={RETIRED: REPLACEMENT},
    accepted_reasoning_modes={REPLACEMENT: ("omitted",)},
    supported_efforts={REPLACEMENT: ("low",)},
    provider="openai",
)
_INSERT_CONFIG = sa.text(
    "INSERT INTO llm_configurations (uuid, provider, allowed_models, created_by_user_id, updated_by_user_id, "
    "archived_at) VALUES (:uuid, :provider, CAST(:allowed AS jsonb), 'retirement-test', 'retirement-test', "
    "CASE WHEN :archived THEN now() END)"
)


def _run(monkeypatch: pytest.MonkeyPatch, db: Any, step: Callable[[], None]) -> None:
    engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            monkeypatch.setattr(model_retirement_v2, "op", Operations(MigrationContext.configure(connection)))
            step()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_retirement_moves_saved_choices_and_only_live_provider_configurations_gain_the_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the successor helper cannot run on the head schema (it reads a dropped lifecycle column), when an
    agent's saved choice is not moved to the replacement without its sampling parameters, when a live configuration of
    the retirement's provider does not gain the replacement, when an archived configuration or one of another provider
    gains it, or when a saved selection keeps the retired id."""
    agent_id = f"agent_{uuid.uuid4().hex}"
    configs = {name: str(uuid.uuid4()) for name in ("live", "archived", "other_provider")}
    async with disposable_guardrail_tenant("model-retirement-v2") as (_tenant, db):
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.text("DELETE FROM llm_configurations"))
            for name, provider, allowed, archived in (
                ("live", "openai", [KEPT, RETIRED], False),
                ("archived", "openai", [RETIRED], True),
                ("other_provider", "anthropic", [RETIRED], False),
            ):
                await session.execute(
                    _INSERT_CONFIG,
                    {"uuid": configs[name], "provider": provider, "allowed": json.dumps(allowed), "archived": archived},
                )
            session.add(
                Agent(
                    id=agent_id,
                    name=agent_id,
                    is_system_agent=False,
                    llm_config={"model": RETIRED, "temperature": 0.3, "max_tokens": 4096},
                )
            )

        _run(monkeypatch, db, lambda: model_retirement_v2.retire_models(_RETIREMENT))

        async with db.async_session_factory() as session:
            allowed = {
                row.uuid: row.allowed_models
                for row in await session.execute(sa.text("SELECT uuid, allowed_models FROM llm_configurations"))
            }
            llm_config = await session.scalar(sa.text("SELECT llm_config FROM agents WHERE id = :id"), {"id": agent_id})

    assert allowed == {configs["live"]: [KEPT, REPLACEMENT], configs["archived"]: [], configs["other_provider"]: []}
    assert llm_config == {"model": REPLACEMENT, "max_tokens": 4096}
