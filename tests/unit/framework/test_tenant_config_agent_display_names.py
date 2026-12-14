from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services import tenant_config_service
from framework.settings import tenant_config_store


class _Result:
    def __init__(self, row: tuple[object] | None, *, rowcount: int = 1) -> None:
        self._row = row
        self.rowcount = rowcount

    def first(self) -> tuple[object] | None:
        return self._row


class _Session:
    def __init__(self, raw_agent_display_names: object) -> None:
        self._raw_agent_display_names = raw_agent_display_names

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> _Result:
        return _Result((self._raw_agent_display_names,))


async def test_get_agent_display_name_overrides_ignores_malformed_entries(monkeypatch) -> None:
    async def fake_get_database():
        return SimpleNamespace(
            async_session_factory=lambda: _Session(
                {
                    "MainAgent": " Acme Copilot ",
                    "ResearchAgent": " ",
                    "RecordsAgent": None,
                    123: "Not an agent name",
                }
            )
        )

    monkeypatch.setattr(tenant_config_store, "get_database", fake_get_database)

    assert await tenant_config_store.get_agent_display_name_overrides() == {"MainAgent": "Acme Copilot"}


@pytest.mark.parametrize("agent_name", ["", " MainAgent", "MainAgent ", None])
async def test_set_agent_display_name_override_rejects_non_exact_agent_name(monkeypatch, agent_name) -> None:
    async def fail_get_database():
        raise AssertionError("invalid agent names should not hit the database")

    monkeypatch.setattr(tenant_config_service, "get_database", fail_get_database)

    with pytest.raises(ValueError, match="agent_name"):
        await tenant_config_service.set_agent_display_name_override(
            agent_name,
            "Acme Copilot",
            updated_by="auth0|admin",
        )
