"""Catalog-backed guardrail service tests.

These exercise the ``tenant_config_service`` guardrail accessors against the new
``guardrails`` catalog table (replacing the retired ``tenant_config.guardrails``
JSONB blob), using a fake DB that returns realistic catalog rows.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.guardrails.constants import GUARDRAIL_ALLOWED_MODELS
from framework.services import tenant_config_service

pytestmark = pytest.mark.unit

_ALLOWED = sorted(GUARDRAIL_ALLOWED_MODELS)

# The exact columns the ``UPDATE guardrails ... RETURNING`` clause in
# ``set_guardrail_setting`` returns. The recording session projects to these so a
# payload builder reading a non-returned column fails loudly, matching Postgres.
_GUARDRAIL_UPDATE_RETURNING_COLUMNS = (
    "slug",
    "label",
    "description",
    "stage",
    "execution_mode",
    "evaluator_type",
    "policy",
    "default_policy",
    "replacement_message",
    "default_replacement_message",
    "model",
    "default_model",
    "config",
    "default_config",
    "cadence",
    "enabled",
    "default_enabled",
    "available_in_catalog",
    "allowed_models",
    "is_custom",
)


def _row(
    slug: str,
    *,
    policy: str,
    model: str,
    replacement_message: str,
    enabled: bool,
    is_custom: bool,
    default_policy: str | None = None,
    default_model: str = "openai/gpt-5.4-mini",
    default_replacement_message: str = "Default block.",
    default_enabled: bool = True,
    cadence: str = "every_turn",
    default_cadence: str = "every_turn",
    available_in_catalog: bool = True,
    stage: str = "prompt",
    execution_mode: str = "background",
    evaluator_type: str = "llm",
    config: dict[str, object] | None = None,
    default_config: dict[str, object] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"id-{slug}",
        "slug": slug,
        "label": slug.replace("_", " ").title(),
        "description": f"{slug} description",
        "evaluator_type": evaluator_type,
        "stage": stage,
        "execution_mode": execution_mode,
        "policy": policy,
        "model": model,
        "allowed_models": list(_ALLOWED),
        "replacement_message": replacement_message,
        "cadence": cadence,
        "enabled": enabled,
        "available_in_catalog": available_in_catalog,
        "is_custom": is_custom,
        "default_policy": default_policy if default_policy is not None else f"default {slug} policy",
        "default_model": default_model,
        "default_replacement_message": default_replacement_message,
        "default_enabled": default_enabled,
        "default_cadence": default_cadence,
        "config": config or {},
        "default_config": default_config or {},
        "created_by_user_id": None,
        "updated_by_user_id": None,
        "created_at": None,
        "updated_at": None,
    }


def _complete_catalog_rows(*overrides: dict[str, Any]) -> list[dict[str, Any]]:
    from framework.guardrails.definitions import load_guardrail_definitions

    rows_by_slug = {row["slug"]: row for row in overrides}
    for definition in load_guardrail_definitions():
        if definition.slug in rows_by_slug:
            continue
        row = _row(
            definition.slug,
            policy=definition.default_policy or "",
            model=definition.default_model or "",
            replacement_message=definition.default_replacement_message,
            enabled=definition.default_enabled,
            is_custom=False,
            stage=definition.stage,
            execution_mode=definition.execution_mode,
            evaluator_type=definition.evaluator_type,
            config=dict(definition.default_config),
            default_config=dict(definition.default_config),
            cadence=definition.cadence,
            default_cadence=definition.cadence,
        )
        row.update(
            policy=definition.default_policy,
            default_policy=definition.default_policy,
            model=definition.default_model,
            default_model=definition.default_model,
            allowed_models=list(definition.allowed_models),
        )
        rows_by_slug[definition.slug] = row
    return list(rows_by_slug.values())


class _RecordingSession:
    def __init__(self, *, base_row: dict[str, Any] | None = None) -> None:
        self.statements: list[str] = []
        self.parameters: list[dict[str, object]] = []
        self.commits = 0
        self._base_row = base_row

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, statement: object, parameters: dict[str, object]) -> SimpleNamespace:
        self.statements.append(str(statement))
        self.parameters.append(parameters)
        # Emulate ``UPDATE guardrails SET ... RETURNING``: apply the submitted
        # values to the base row and recompute ``is_custom`` in the same way the
        # SQL does — against the row's own ``default_*`` columns — so the fetched
        # RETURNING row exercises the row-sourced contract. ``None``
        # base row models an absent target so the service raises.
        if self._base_row is None:
            return SimpleNamespace(rowcount=0, fetchone=lambda: None)
        updated = dict(self._base_row)
        updated["policy"] = parameters["policy"]
        updated["model"] = parameters["model"]
        updated["replacement_message"] = parameters["replacement_message"]
        updated["config"] = json.loads(parameters["config"])
        updated["cadence"] = parameters["cadence"]
        updated["is_custom"] = (
            parameters["policy"] != self._base_row["default_policy"]
            or parameters["model"] != self._base_row["default_model"]
            or parameters["replacement_message"] != self._base_row["default_replacement_message"]
            or updated["config"] != self._base_row["default_config"]
            or parameters["cadence"] != self._base_row["default_cadence"]
            or updated["enabled"] != self._base_row["default_enabled"]
        )
        # Project to exactly the columns named in the UPDATE ... RETURNING clause,
        # so a payload builder that reads a column the query does not return
        # raises KeyError here (real Postgres semantics) instead of silently
        # succeeding against a fully-populated fake row.
        returned = {key: updated[key] for key in _GUARDRAIL_UPDATE_RETURNING_COLUMNS}
        return SimpleNamespace(rowcount=1, fetchone=lambda: SimpleNamespace(_mapping=returned))

    async def commit(self) -> None:
        self.commits += 1


class _FakeDB:
    def __init__(self, rows: list[dict[str, Any]], *, session: _RecordingSession | None = None) -> None:
        self._rows = rows
        self.session = session or _RecordingSession()

    async def list_active_db_guardrails(self) -> list[dict[str, Any]]:
        # Catalog-visibility agnostic: returns active rows regardless of
        # available_in_catalog (mirrors the real DB method the service now uses).
        return list(self._rows)

    async def get_db_guardrail(self, *, slug: str) -> dict[str, Any] | None:
        return next((row for row in self._rows if row["slug"] == slug), None)

    def async_session_factory(self) -> _RecordingSession:
        return self.session


@pytest.mark.asyncio
async def test_get_guardrail_settings_orders_by_definition_and_maps_row(monkeypatch) -> None:
    rows = [
        _row(
            "roost_open_safety",
            policy="default roost policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
            replacement_message="Default block.",
            enabled=True,
            is_custom=False,
            default_model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
        _row(
            "pii_detection",
            policy="Custom PII policy",
            model="openai/gpt-5.4-mini",
            replacement_message="Custom PII block",
            enabled=True,
            is_custom=True,
        ),
        _row(
            "adherence_detection",
            policy="default adherence policy",
            model="openai/gpt-5.4-mini",
            replacement_message="Default block.",
            enabled=False,
            is_custom=False,
        ),
    ]
    rows = _complete_catalog_rows(*rows)
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB(rows)))

    settings = await tenant_config_service.get_guardrail_settings()

    assert [s["id"] for s in settings] == [
        "pii_detection",
        "adherence_detection",
        "roost_open_safety",
        "maximum_response_length",
    ]
    assert settings[0]["policy"] == "Custom PII policy"
    assert settings[0]["is_custom"] is True
    assert settings[0]["allowed_models"] == _ALLOWED
    assert settings[1]["enabled"] is False
    assert settings[2]["default_model"] == "openrouter/openai/gpt-oss-safeguard-20b"


@pytest.mark.asyncio
async def test_deterministic_response_guardrail_exposes_config_without_llm_fields(monkeypatch) -> None:
    row = _row(
        "maximum_response_length",
        policy="",
        model="",
        replacement_message="The response exceeded the configured maximum length.",
        enabled=True,
        is_custom=True,
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        config={"max_characters": 120},
        default_config={"max_characters": 2000},
    )
    row.update(policy=None, model=None, default_policy=None, default_model=None, allowed_models=[])
    monkeypatch.setattr(
        tenant_config_service,
        "get_database",
        AsyncMock(return_value=_FakeDB(_complete_catalog_rows(row))),
    )

    settings = await tenant_config_service.get_guardrail_settings()
    maximum_length = next(setting for setting in settings if setting["id"] == "maximum_response_length")

    assert maximum_length["stage"] == "response"
    assert maximum_length["execution_mode"] == "blocking"
    assert maximum_length["evaluator_type"] == "deterministic"
    assert maximum_length["policy"] is None
    assert maximum_length["model"] is None
    assert maximum_length["config"] == {"max_characters": 120}
    assert maximum_length["config_schema"]["required"] == ["max_characters"]


@pytest.mark.asyncio
async def test_get_guardrail_settings_rejects_incomplete_catalog(monkeypatch) -> None:
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB([])))

    with pytest.raises(RuntimeError, match="Missing guardrail catalog rows"):
        await tenant_config_service.get_guardrail_settings()


@pytest.mark.asyncio
async def test_catalog_hidden_disabled_row_remains_disabled(monkeypatch) -> None:
    rows = [
        _row(
            "pii_detection",
            policy="Tenant custom PII",
            model="openrouter/openai/gpt-oss-safeguard-20b",
            replacement_message="Tenant block",
            enabled=False,
            is_custom=True,
            available_in_catalog=False,
        )
    ]
    monkeypatch.setattr(
        tenant_config_service,
        "get_database",
        AsyncMock(return_value=_FakeDB(_complete_catalog_rows(*rows))),
    )

    settings = await tenant_config_service.get_guardrail_settings()
    pii = next(s for s in settings if s["id"] == "pii_detection")
    assert pii["enabled"] is False
    assert pii["policy"] == "Tenant custom PII"
    assert pii["model"] == "openrouter/openai/gpt-oss-safeguard-20b"
    assert pii["is_custom"] is True


@pytest.mark.asyncio
async def test_set_guardrail_setting_persists_updater(monkeypatch) -> None:
    row = _row(
        "pii_detection",
        policy="default pii policy",
        model="openai/gpt-5.4-mini",
        replacement_message="Default block.",
        enabled=True,
        is_custom=False,
        default_policy="default pii policy",
    )
    session = _RecordingSession(base_row=row)
    db = _FakeDB([row], session=session)
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    await tenant_config_service.set_guardrail_setting(
        "pii_detection",
        policy="Flag secrets.",
        replacement_message="Block secrets.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
        enabled=True,
        updated_by="user-x",
    )

    assert "updated_by_user_id = :updated_by" in session.statements[0]
    assert session.parameters[0]["updated_by"] == "user-x"


@pytest.mark.asyncio
async def test_set_guardrail_setting_ignores_legacy_enabled_during_cutover(
    monkeypatch,
) -> None:
    row = _row(
        "pii_detection",
        policy="default pii policy",
        model="openai/gpt-5.4-mini",
        replacement_message="Default block.",
        enabled=False,
        is_custom=True,
        default_policy="default pii policy",
    )
    session = _RecordingSession(base_row=row)
    monkeypatch.setattr(
        tenant_config_service,
        "get_database",
        AsyncMock(return_value=_FakeDB([row], session=session)),
    )
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())
    monkeypatch.setattr(
        tenant_config_service,
        "invalidate_tenant_cache",
        lambda _tenant=None: None,
    )

    result = await tenant_config_service.set_guardrail_setting(
        "pii_detection",
        policy="default pii policy",
        replacement_message="Default block.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
        enabled=True,
        updated_by="user-x",
    )

    assert "enabled" not in session.parameters[0]
    assert result["enabled"] is False
    assert result["is_custom"] is True


@pytest.mark.asyncio
async def test_set_guardrail_setting_marks_custom_from_row_defaults(monkeypatch) -> None:
    # A submission that differs from the row's ``default_*`` marks it custom, and
    # ``is_custom`` is computed in-statement from those columns (never a bound
    # parameter, never the in-process registry).
    row = _row(
        "pii_detection",
        policy="default pii policy",
        model="openai/gpt-5.4-mini",
        replacement_message="Default block.",
        enabled=True,
        is_custom=False,
        default_policy="default pii policy",
    )
    session = _RecordingSession(base_row=row)
    db = _FakeDB([row], session=session)
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    result = await tenant_config_service.set_guardrail_setting(
        "pii_detection",
        policy="Flag secrets.",
        replacement_message="Block secrets.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
        enabled=True,
        updated_by="auth0|admin",
    )

    assert len(session.statements) == 1
    assert "UPDATE guardrails" in session.statements[0]
    assert "tenant_config" not in session.statements[0]
    # is_custom derives from the row's own default_* in SQL, not a bound param.
    assert "IS DISTINCT FROM default_policy" in session.statements[0]
    params = session.parameters[0]
    assert "is_custom" not in params
    assert params["slug"] == "pii_detection"
    assert params["policy"] == "Flag secrets."
    assert result["is_custom"] is True
    # The response payload must carry every field it advertises, including the
    # columns the RETURNING clause has to project (regression: KeyError when
    # RETURNING omitted cadence/available_in_catalog against real Postgres).
    assert result["cadence"] == "every_turn"
    assert result["available_in_catalog"] is True
    assert session.commits == 1


@pytest.mark.asyncio
async def test_set_guardrail_setting_persists_cadence_and_marks_custom(monkeypatch) -> None:
    row = _row(
        "pii_detection",
        policy="default pii policy",
        model="openai/gpt-5.4-mini",
        replacement_message="Default block.",
        enabled=True,
        is_custom=False,
        default_policy="default pii policy",
    )
    session = _RecordingSession(base_row=row)
    monkeypatch.setattr(
        tenant_config_service,
        "get_database",
        AsyncMock(return_value=_FakeDB([row], session=session)),
    )
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    probe = AsyncMock()
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", probe)
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    result = await tenant_config_service.set_guardrail_setting(
        "pii_detection",
        policy="default pii policy",
        replacement_message="Default block.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="first_message",
        enabled=True,
        updated_by="auth0|admin",
    )

    assert session.parameters[0]["cadence"] == "first_message"
    assert result["cadence"] == "first_message"
    assert result["is_custom"] is True
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_guardrail_setting_default_values_revert_to_not_custom(monkeypatch) -> None:
    # Submitting exactly the row's ``default_*`` values reverts it to non-custom.
    row = _row(
        "adherence_detection",
        policy="a prior custom policy",
        model="openrouter/openai/gpt-oss-safeguard-20b",
        replacement_message="a prior custom block",
        enabled=True,
        is_custom=True,
        default_policy="row default policy",
        default_model="openai/gpt-5.4-mini",
        default_replacement_message="Default block.",
        default_enabled=True,
    )
    session = _RecordingSession(base_row=row)
    db = _FakeDB([row], session=session)
    probe = AsyncMock()
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", probe)
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    result = await tenant_config_service.set_guardrail_setting(
        "adherence_detection",
        policy="row default policy",
        replacement_message="Default block.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
        enabled=True,
        updated_by="auth0|admin",
    )

    assert result["is_custom"] is False
    probe.assert_awaited_once_with(
        guardrail_id="adherence_detection",
        model="openai/gpt-5.4-mini",
        tenant="syncly",
        policy="row default policy",
    )
    assert session.commits == 1


@pytest.mark.asyncio
async def test_set_guardrail_setting_idempotent_update_preserves_effective_values(monkeypatch) -> None:
    row = _row(
        "pii_detection",
        policy="Flag sensitive information.",
        model="openai/gpt-5.4-mini",
        replacement_message="Blocked PII.",
        enabled=True,
        is_custom=False,
        default_policy="Flag sensitive information.",
        default_model="openai/gpt-5.4-mini",
        default_replacement_message="Blocked PII.",
        default_enabled=True,
    )
    session = _RecordingSession(base_row=row)
    probe = AsyncMock()
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB([row], session=session)))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", probe)
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    result = await tenant_config_service.set_guardrail_setting(
        "pii_detection",
        policy="Flag sensitive information.",
        replacement_message="Blocked PII.",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
        enabled=True,
        updated_by="auth0|admin",
    )

    probe.assert_not_awaited()
    assert result["policy"] == "Flag sensitive information."
    assert result["replacement_message"] == "Blocked PII."
    assert result["model"] == "openai/gpt-5.4-mini"
    assert result["enabled"] is True
    assert result["is_custom"] is False
    assert session.commits == 1


@pytest.mark.asyncio
async def test_set_guardrail_setting_missing_row_raises(monkeypatch) -> None:
    db = _FakeDB([])
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", AsyncMock())

    with pytest.raises(RuntimeError, match="Guardrail catalog row"):
        await tenant_config_service.set_guardrail_setting(
            "pii_detection",
            policy="Flag secrets.",
            replacement_message="Block secrets.",
            model="openai/gpt-5.4-mini",
            config={},
            cadence="every_turn",
            enabled=True,
            updated_by="auth0|admin",
        )


@pytest.mark.asyncio
async def test_guardrail_setting_payload_exposes_available_in_catalog_and_cadence(monkeypatch) -> None:
    row = _row(
        "pii_detection",
        policy="p",
        model="openai/gpt-5.4-mini",
        replacement_message="r",
        enabled=True,
        is_custom=False,
        available_in_catalog=False,
    )
    db = _FakeDB(_complete_catalog_rows(row))
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))

    settings = await tenant_config_service.get_guardrail_settings()
    by_id = {item["id"]: item for item in settings}

    assert by_id["pii_detection"]["available_in_catalog"] is False
    assert by_id["pii_detection"]["cadence"] == "every_turn"


class _AvailabilityDB:
    def __init__(self, row: dict[str, object]) -> None:
        self._row = dict(row)
        self.calls: list[tuple[str, bool, str]] = []

    async def set_db_guardrail_available_in_catalog(
        self, slug: str, available: bool, *, updated_by: str
    ) -> dict[str, object] | None:
        self.calls.append((slug, available, updated_by))
        self._row["available_in_catalog"] = available
        self._row["updated_by_user_id"] = updated_by
        return dict(self._row)


@pytest.mark.asyncio
async def test_set_guardrail_available_in_catalog_flips_and_records_updater(monkeypatch) -> None:
    row = _row(
        "pii_detection",
        policy="p",
        model="openai/gpt-5.4-mini",
        replacement_message="r",
        enabled=True,
        is_custom=False,
        available_in_catalog=True,
    )
    db = _AvailabilityDB(row)
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    result = await tenant_config_service.set_guardrail_available_in_catalog(
        "pii_detection", available=False, updated_by="auth0|admin"
    )

    # The actor must reach the DB write for durable attribution.
    assert db.calls == [("pii_detection", False, "auth0|admin")]
    assert result["available_in_catalog"] is False


@pytest.mark.asyncio
async def test_set_guardrail_available_in_catalog_missing_row_raises(monkeypatch) -> None:
    class _MissingDB:
        async def set_db_guardrail_available_in_catalog(self, slug: str, available: bool, *, updated_by: str) -> None:
            return None

    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_MissingDB()))
    monkeypatch.setattr(tenant_config_service, "invalidate_tenant_cache", lambda _tenant=None: None)

    with pytest.raises(RuntimeError, match="Guardrail catalog row"):
        await tenant_config_service.set_guardrail_available_in_catalog(
            "pii_detection", available=False, updated_by="auth0|admin"
        )
