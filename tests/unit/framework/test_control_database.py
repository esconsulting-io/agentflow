from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest

from config import settings as config_settings
from framework import control_database

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_INSTALLATION_ID = "00000000-0000-4000-8000-000000000001"


def test_control_database_schema_head_matches_catalog_lineage() -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[3] / "catalog_migrations"))

    assert ScriptDirectory.from_config(config).get_current_head() == control_database.CONTROL_DATABASE_SCHEMA_HEAD


class _Versions:
    def __init__(self, revisions: list[str]) -> None:
        self._revisions = revisions

    def scalars(self) -> _Versions:
        return self

    def all(self) -> list[str]:
        return self._revisions


class _Connection:
    def __init__(self, revisions: list[str]) -> None:
        self._revisions = revisions

    async def scalar(self, _statement: object) -> str:
        return _INSTALLATION_ID

    async def execute(self, _statement: object) -> _Versions:
        return _Versions(self._revisions)


class _ConnectionContext:
    def __init__(self, connection: _Connection) -> None:
        self._connection = connection

    async def __aenter__(self) -> _Connection:
        return self._connection

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Engine:
    def __init__(self, revisions: list[str]) -> None:
        self._connection = _Connection(revisions)

    def connect(self) -> _ConnectionContext:
        return _ConnectionContext(self._connection)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("revisions", "expected"),
    [
        (["catalog_0004_provider_rate_cards"], True),
        (["catalog_0003_installation"], False),
        (["catalog_0004_provider_rate_cards", "unexpected_head"], False),
        ([], False),
    ],
)
async def test_control_database_health_requires_exact_catalog_head(
    monkeypatch: pytest.MonkeyPatch,
    revisions: list[str],
    expected: bool,
) -> None:
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://control/control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", _INSTALLATION_ID)
    monkeypatch.setattr(control_database, "ensure_control_database_identity", AsyncMock())
    monkeypatch.setattr(control_database, "control_database_engine", lambda: _Engine(revisions))

    assert await control_database.health_check_control_database() is expected


@pytest.mark.asyncio
async def test_control_database_health_preserves_unconfigured_local_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", None)
    connect = AsyncMock(side_effect=AssertionError("local mode must not connect to a control database"))
    monkeypatch.setattr(control_database, "ensure_control_database_identity", connect)

    assert await control_database.health_check_control_database() is True
    connect.assert_not_awaited()
