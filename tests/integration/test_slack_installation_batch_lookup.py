from __future__ import annotations

import contextlib
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, event

from framework.database.connection import parse_database_url
from framework.database.migration_models import SlackInstallation
from framework.database.postgresql import PostgreSQLDatabase
from framework.services.slack_integration_service import (
    SlackInstallationDisabledError,
    SlackIntegrationService,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_enabled_slack_installation_tokens_use_one_query_and_exclude_disabled_rows() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex[:12].upper()
    enabled_team_ids = [f"TA{suffix}", f"TB{suffix}"]
    disabled_team_id = f"TD{suffix}"
    all_team_ids = [*enabled_team_ids, disabled_team_id]
    service = SlackIntegrationService()
    service._encryption = SimpleNamespace(
        decrypt=lambda value: {
            "cipher-bot-a": "xoxb-team-a",
            "cipher-bot-b": "xoxb-team-b",
            "cipher-bot-disabled": "xoxb-disabled",
        }[value]
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield database

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]
    slack_select_count = 0

    def count_slack_selects(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
        nonlocal slack_select_count
        if statement.lstrip().upper().startswith("SELECT") and "slack_installations" in statement:
            slack_select_count += 1

    assert database.engine is not None
    event.listen(database.engine.sync_engine, "before_cursor_execute", count_slack_selects)
    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    SlackInstallation(
                        slack_team_id=enabled_team_ids[0],
                        encrypted_bot_token="cipher-bot-a",
                        is_enabled=True,
                    ),
                    SlackInstallation(
                        slack_team_id=enabled_team_ids[1],
                        encrypted_bot_token="cipher-bot-b",
                        is_enabled=True,
                    ),
                    SlackInstallation(
                        slack_team_id=disabled_team_id,
                        encrypted_bot_token="cipher-bot-disabled",
                        is_enabled=False,
                    ),
                ]
            )
            await session.commit()

        tokens_by_team = await service.get_enabled_installation_tokens_by_team(
            tenant_id="tenant-a",
            slack_team_ids=[enabled_team_ids[1], enabled_team_ids[0], enabled_team_ids[1]],
        )

        assert {team_id: tokens.bot_token for team_id, tokens in tokens_by_team.items()} == {
            enabled_team_ids[0]: "xoxb-team-a",
            enabled_team_ids[1]: "xoxb-team-b",
        }
        assert slack_select_count == 1

        with pytest.raises(SlackInstallationDisabledError, match=disabled_team_id):
            await service.get_enabled_installation_tokens_by_team(
                tenant_id="tenant-a",
                slack_team_ids=[enabled_team_ids[0], disabled_team_id],
            )
        assert slack_select_count == 2
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", count_slack_selects)
        async with database.async_session_factory() as session:
            await session.execute(delete(SlackInstallation).where(SlackInstallation.slack_team_id.in_(all_team_ids)))
            await session.commit()
        await database.close()
