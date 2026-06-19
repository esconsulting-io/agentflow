"""The by-agent usage rollup reserves the name ``System`` for platform/background
LLM work. Nothing in the schema enforces that reservation, so the user-facing
agent-creation path (``create_agent``, reached via ``SubAgentService``) must
reject a tenant agent named ``System`` (case-insensitive) — otherwise that
agent would absorb platform cost into its own bar through the rollup's
case-insensitive name join.

System bootstrap creates real system agents through ``upsert_agent``, a separate
method this guard does not touch.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME

pytestmark = pytest.mark.unit


class _RecordingSession:
    """Async-context session that records whether any row was staged/committed."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.committed = False

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.committed = True


class _Catalog(_AgentCatalogMixin):
    def __init__(self) -> None:
        self.session = _RecordingSession()

    def async_session_factory(self) -> _RecordingSession:
        return self.session


def _config(name: str) -> AgentConfig:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return AgentConfig(
        id="00000000-0000-4000-8000-000000000abc",
        name=name,
        display_name=name,
        description="probe",
        icon="users",
        is_system_agent=False,
        tool_count=0,
        sub_agent_count=0,
        created_at=now,
        updated_at=now,
        is_active=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", ["System", "system", "SYSTEM", "sYsTeM"])
async def test_create_agent_rejects_reserved_system_name(reserved):
    """A tenant cannot create an agent named ``System`` in any casing, and no
    row is staged or committed when the name is rejected."""
    catalog = _Catalog()
    with pytest.raises(ValueError, match="reserved"):
        await catalog.create_agent(_config(reserved))
    assert catalog.session.added == []
    assert catalog.session.committed is False


@pytest.mark.asyncio
async def test_reserved_name_matches_system_usage_bucket():
    """Pin the guard to the rollup's reserved bucket name so the two can't drift
    apart (the guard exists precisely to protect that bucket)."""
    assert SYSTEM_USAGE_AGENT_NAME == "System"
