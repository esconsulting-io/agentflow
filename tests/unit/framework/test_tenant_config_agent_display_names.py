from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.services import tenant_config_service

pytestmark = pytest.mark.unit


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


class _RecordingSession:
    def __init__(self, *, rowcount: int = 1) -> None:
        self.statements: list[str] = []
        self.parameters: list[dict[str, object]] = []
        self.commits = 0
        self._rowcount = rowcount

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, statement: object, parameters: dict[str, object]) -> _Result:
        self.statements.append(str(statement))
        self.parameters.append(parameters)
        return _Result(None, rowcount=self._rowcount)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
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

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)

    assert await tenant_config_service.get_agent_display_name_overrides() == {"MainAgent": "Acme Copilot"}


def test_guardrail_text_validation_preserves_exact_text() -> None:
    assert tenant_config_service._validate_guardrail_policy("  Keep this spacing.  ") == "  Keep this spacing.  "
    assert (
        tenant_config_service._validate_guardrail_replacement_message("  Blocked with spacing.  ")
        == "  Blocked with spacing.  "
    )


def test_guardrail_model_validation_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="model cannot include leading or trailing whitespace"):
        tenant_config_service._validate_guardrail_model(
            " openai/gpt-5.4-mini ",
            ("openai/gpt-5.4-mini",),
        )


@pytest.mark.asyncio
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("display_name", "expected_sql_fragment", "expected_sql_fragment_count", "expected_parameters"),
    [
        (
            "Acme Copilot",
            "jsonb_build_object(CAST(:key AS text), CAST(:value AS text))",
            2,
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "key": "MainAgent",
                "value": "Acme Copilot",
                "updated_by": "auth0|admin",
            },
        ),
        (
            None,
            "COALESCE(tenant_config.agent_display_names, '{}'::jsonb) - CAST(:key AS text)",
            1,
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "key": "MainAgent",
                "updated_by": "auth0|admin",
            },
        ),
    ],
)
async def test_set_agent_display_name_override_casts_jsonb_text_parameters(
    monkeypatch,
    display_name: str | None,
    expected_sql_fragment: str,
    expected_sql_fragment_count: int,
    expected_parameters: dict[str, object],
) -> None:
    session = _RecordingSession()

    async def fake_get_database():
        return SimpleNamespace(async_session_factory=lambda: session)

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)
    monkeypatch.setattr(tenant_config_service, "get_agent_display_name_overrides", AsyncMock(return_value={}))

    await tenant_config_service.set_agent_display_name_override(
        "MainAgent",
        display_name,
        updated_by="auth0|admin",
    )

    assert len(session.statements) == 1
    assert expected_sql_fragment in session.statements[0]
    assert session.statements[0].count(expected_sql_fragment) == expected_sql_fragment_count
    assert session.parameters == [expected_parameters]
    assert session.commits == 1
