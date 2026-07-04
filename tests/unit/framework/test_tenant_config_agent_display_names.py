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


class _MissingRowSession:
    async def __aenter__(self) -> _MissingRowSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> _Result:
        return _Result(None)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_guardrails", [None, [], "invalid"])
async def test_get_guardrail_overrides_rejects_invalid_storage_shape(monkeypatch, raw_guardrails) -> None:
    async def fake_get_database():
        return SimpleNamespace(async_session_factory=lambda: _Session(raw_guardrails))

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)

    with pytest.raises(ValueError, match="tenant_config.guardrails"):
        await tenant_config_service.get_guardrail_overrides()


@pytest.mark.asyncio
async def test_get_guardrail_overrides_validates_exact_guardrail_ids(monkeypatch) -> None:
    async def fake_get_database():
        return SimpleNamespace(
            async_session_factory=lambda: _Session(
                {
                    "unknown": {
                        "policy": "Flag anything.",
                        "replacement_message": "Blocked.",
                        "model": "openai/gpt-5.4-mini",
                        "enabled": True,
                    }
                }
            )
        )

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)

    with pytest.raises(ValueError, match="Unsupported guardrail id"):
        await tenant_config_service.get_guardrail_overrides()


@pytest.mark.asyncio
async def test_get_guardrail_overrides_rejects_missing_singleton_row(monkeypatch) -> None:
    async def fake_get_database():
        return SimpleNamespace(async_session_factory=lambda: _MissingRowSession())

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)

    with pytest.raises(RuntimeError, match="tenant_config singleton row is missing"):
        await tenant_config_service.get_guardrail_overrides()


@pytest.mark.parametrize(
    "payload",
    [
        {"policy": "Flag anything.", "model": "openai/gpt-5.4-mini"},
        {"policy": "Flag anything.", "replacement_message": "Blocked."},
        {"replacement_message": "Blocked.", "model": "openai/gpt-5.4-mini"},
        {"policy": "Flag anything.", "replacement_message": "Blocked.", "model": "openai/gpt-5.4-mini"},
    ],
)
def test_validate_guardrail_overrides_requires_complete_setting(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"Missing tenant_config\.guardrails\.pii_detection fields"):
        tenant_config_service._validate_guardrail_overrides({"pii_detection": payload})


def test_guardrail_text_validation_preserves_exact_text() -> None:
    assert tenant_config_service._validate_guardrail_policy("  Keep this spacing.  ") == "  Keep this spacing.  "
    assert (
        tenant_config_service._validate_guardrail_replacement_message("  Blocked with spacing.  ")
        == "  Blocked with spacing.  "
    )


def test_guardrail_model_validation_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="model cannot include leading or trailing whitespace"):
        tenant_config_service._validate_guardrail_model(" openai/gpt-5.4-mini ")


@pytest.mark.asyncio
async def test_get_guardrail_settings_applies_policy_replacement_and_model_overrides(monkeypatch) -> None:
    monkeypatch.setattr(
        tenant_config_service,
        "get_guardrail_overrides",
        AsyncMock(
            return_value={
                "pii_detection": {
                    "policy": "Custom PII policy",
                    "replacement_message": "Custom PII block",
                    "model": "openai/gpt-5.4-mini",
                    "enabled": True,
                },
                "adherence_detection": {
                    "policy": "Custom adherence policy",
                    "replacement_message": "Custom adherence block",
                    "model": "openai/gpt-5.4-mini",
                    "enabled": False,
                },
            }
        ),
    )

    settings = await tenant_config_service.get_guardrail_settings()

    assert settings[0]["policy"] == "Custom PII policy"
    assert settings[0]["replacement_message"] == "Custom PII block"
    assert settings[0]["model"] == "openai/gpt-5.4-mini"
    assert settings[0]["enabled"] is True
    assert settings[0]["is_custom"] is True
    assert settings[1]["policy"] == "Custom adherence policy"
    assert settings[1]["replacement_message"] == "Custom adherence block"
    assert settings[1]["enabled"] is False
    assert settings[1]["is_custom"] is True
    assert settings[2]["id"] == "roost_open_safety"
    assert settings[2]["default_model"] == "openrouter/openai/gpt-oss-safeguard-20b"
    assert settings[2]["enabled"] is True


@pytest.mark.asyncio
async def test_get_guardrail_runtime_settings_returns_requested_guardrails(monkeypatch) -> None:
    monkeypatch.setattr(
        tenant_config_service,
        "get_guardrail_overrides",
        AsyncMock(
            return_value={
                "pii_detection": {
                    "policy": "Custom PII policy",
                    "replacement_message": "Custom PII block",
                    "model": "openai/gpt-5.4-mini",
                    "enabled": True,
                },
                "adherence_detection": {
                    "policy": "Custom adherence policy",
                    "replacement_message": "Custom adherence block",
                    "model": "openai/gpt-5.4-mini",
                    "enabled": True,
                },
            }
        ),
    )

    settings = await tenant_config_service.get_guardrail_runtime_settings(("pii_detection", "adherence_detection"))

    assert settings == {
        "pii_detection": {
            "policy": "Custom PII policy",
            "replacement_message": "Custom PII block",
            "model": "openai/gpt-5.4-mini",
        },
        "adherence_detection": {
            "policy": "Custom adherence policy",
            "replacement_message": "Custom adherence block",
            "model": "openai/gpt-5.4-mini",
        },
    }


@pytest.mark.asyncio
async def test_get_guardrail_runtime_settings_skips_disabled_guardrails(monkeypatch) -> None:
    monkeypatch.setattr(
        tenant_config_service,
        "get_guardrail_overrides",
        AsyncMock(
            return_value={
                "pii_detection": {
                    "policy": "Custom PII policy",
                    "replacement_message": "Custom PII block",
                    "model": "openai/gpt-5.4-mini",
                    "enabled": False,
                }
            }
        ),
    )

    settings = await tenant_config_service.get_guardrail_runtime_settings(("pii_detection", "adherence_detection"))

    assert settings == {
        "adherence_detection": {
            "policy": tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_policy"],
            "replacement_message": tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"][
                "default_replacement_message"
            ],
            "model": tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_model"],
        }
    }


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


@pytest.mark.asyncio
async def test_set_guardrail_setting_rejects_missing_singleton_row(monkeypatch) -> None:
    session = _RecordingSession(rowcount=0)

    async def fake_get_database():
        return SimpleNamespace(async_session_factory=lambda: session)

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())

    with pytest.raises(RuntimeError, match="tenant_config singleton row is missing"):
        await tenant_config_service.set_guardrail_setting(
            "pii_detection",
            policy="Flag secrets.",
            replacement_message="Block secrets.",
            model="openai/gpt-5.4-mini",
            enabled=True,
            updated_by="auth0|admin",
        )

    assert session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "guardrail_id",
        "policy",
        "replacement_message",
        "model",
        "enabled",
        "expected_sql_fragment",
        "expected_parameters",
    ),
    [
        (
            "pii_detection",
            "Flag secrets.",
            "Block secrets.",
            "openai/gpt-5.4-mini",
            True,
            "guardrails = tenant_config.guardrails || jsonb_build_object",
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "guardrail_id": "pii_detection",
                "payload": (
                    '{"policy": "Flag secrets.", "replacement_message": "Block secrets.", '
                    '"model": "openai/gpt-5.4-mini", "enabled": true}'
                ),
                "updated_by": "auth0|admin",
            },
        ),
        (
            "adherence_detection",
            tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_policy"],
            "Custom adherence block.",
            "openai/gpt-5.4-mini",
            True,
            "guardrails = tenant_config.guardrails || jsonb_build_object",
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "guardrail_id": "adherence_detection",
                "payload": (
                    '{"policy": "'
                    + tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_policy"]
                    + '", "replacement_message": "Custom adherence block.", '
                    '"model": "openai/gpt-5.4-mini", "enabled": true}'
                ),
                "updated_by": "auth0|admin",
            },
        ),
        (
            "adherence_detection",
            tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_policy"],
            tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_replacement_message"],
            tenant_config_service._GUARDRAIL_DEFINITIONS["adherence_detection"]["default_model"],
            True,
            "guardrails = tenant_config.guardrails - CAST(:guardrail_id AS text)",
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "guardrail_id": "adherence_detection",
                "updated_by": "auth0|admin",
            },
        ),
        (
            "pii_detection",
            tenant_config_service._GUARDRAIL_DEFINITIONS["pii_detection"]["default_policy"],
            tenant_config_service._GUARDRAIL_DEFINITIONS["pii_detection"]["default_replacement_message"],
            tenant_config_service._GUARDRAIL_DEFINITIONS["pii_detection"]["default_model"],
            False,
            "guardrails = tenant_config.guardrails || jsonb_build_object",
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "guardrail_id": "pii_detection",
                "payload": (
                    '{"policy": "'
                    + tenant_config_service._GUARDRAIL_DEFINITIONS["pii_detection"]["default_policy"]
                    + '", "replacement_message": "'
                    + tenant_config_service._GUARDRAIL_DEFINITIONS["pii_detection"]["default_replacement_message"]
                    + '", "model": "openai/gpt-5.4-mini", "enabled": false}'
                ),
                "updated_by": "auth0|admin",
            },
        ),
    ],
)
async def test_set_guardrail_setting_uses_exact_jsonb_column(
    monkeypatch,
    guardrail_id: str,
    policy: str,
    replacement_message: str,
    model: str,
    enabled: bool,
    expected_sql_fragment: str,
    expected_parameters: dict[str, object],
) -> None:
    session = _RecordingSession()

    async def fake_get_database():
        return SimpleNamespace(async_session_factory=lambda: session)

    monkeypatch.setattr(tenant_config_service, "get_database", fake_get_database)
    monkeypatch.setattr(tenant_config_service, "get_guardrail_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())

    await tenant_config_service.set_guardrail_setting(
        guardrail_id,
        policy=policy,
        replacement_message=replacement_message,
        model=model,
        enabled=enabled,
        updated_by="auth0|admin",
    )

    assert len(session.statements) == 1
    assert expected_sql_fragment in session.statements[0]
    assert "INSERT INTO tenant_config" not in session.statements[0]
    assert "COALESCE(tenant_config.guardrails" not in session.statements[0]
    assert session.parameters == [expected_parameters]
    assert session.commits == 1
