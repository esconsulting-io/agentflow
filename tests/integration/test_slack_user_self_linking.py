from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.database.migration_models import SlackUserLink, SlackUserLinkOAuthState
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import slack_user_link_service as service_module
from framework.services.slack_user_link_service import (
    SlackUserLinkConflictError,
    SlackUserLinkService,
    SlackUserLinkStateError,
    _sha256_hex,
)
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _bind_database(service: SlackUserLinkService, database: PostgreSQLDatabase) -> None:
    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]


async def test_slack_user_link_state_and_identity_conflicts_are_concurrency_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    service_a = SlackUserLinkService()
    service_b = SlackUserLinkService()
    _bind_database(service_a, database)
    _bind_database(service_b, database)
    monkeypatch.setattr(
        service_module,
        "get_encryption_service",
        lambda: SimpleNamespace(decrypt=lambda value: "verifier" if value == "encrypted-verifier" else None),
    )

    suffix = uuid4().hex[:12].upper()
    state = f"state-{suffix}"
    team_id = f"T{suffix}"
    principal_a = canonical_test_user_id(f"auth0|alice-{suffix}")
    principal_b = canonical_test_user_id(f"auth0|bob-{suffix}")
    redirect_uri = f"https://app.example.com/slack/{suffix}"

    try:
        async with database.async_session_factory() as session:
            session.add(
                SlackUserLinkOAuthState(
                    state_hash=_sha256_hex(state),
                    tenant_id="tenant-a",
                    principal_id=principal_a,
                    expected_slack_team_id=team_id,
                    redirect_uri=redirect_uri,
                    nonce_hash="n" * 64,
                    encrypted_code_verifier="encrypted-verifier",
                    expires_at=utc_now_aware() + timedelta(days=1),
                )
            )
            await session.commit()

        with pytest.raises(SlackUserLinkStateError):
            await service_a._consume_state(
                tenant_id="tenant-b",
                principal_id=principal_a,
                state=state,
                redirect_uri=redirect_uri,
            )

        state_results = await asyncio.gather(
            service_a._consume_state(
                tenant_id="tenant-a",
                principal_id=principal_a,
                state=state,
                redirect_uri=redirect_uri,
            ),
            service_b._consume_state(
                tenant_id="tenant-a",
                principal_id=principal_a,
                state=state,
                redirect_uri=redirect_uri,
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in state_results) == 1
        assert sum(isinstance(result, SlackUserLinkStateError) for result in state_results) == 1

        link_results = await asyncio.gather(
            service_a._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_a,
                slack_team_id=team_id,
                slack_user_id=f"U{suffix}A",
            ),
            service_b._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_a,
                slack_team_id=team_id,
                slack_user_id=f"U{suffix}B",
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in link_results) == 1
        assert sum(isinstance(result, SlackUserLinkConflictError) for result in link_results) == 1

        with pytest.raises(SlackUserLinkConflictError):
            await service_a._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_b,
                slack_team_id=team_id,
                slack_user_id=next(
                    result.slack_user_id for result in link_results if not isinstance(result, Exception)
                ),
            )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                sa.delete(SlackUserLinkOAuthState).where(SlackUserLinkOAuthState.state_hash == _sha256_hex(state))
            )
            await session.execute(sa.delete(SlackUserLink).where(SlackUserLink.slack_team_id == team_id))
            await session.commit()
        await database.close()
