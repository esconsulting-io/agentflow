"""Catalog-backed guardrail service tests.

These exercise the ``tenant_config_service`` guardrail accessors against the new
``guardrails`` catalog table (replacing the retired ``tenant_config.guardrails``
JSONB blob), using a fake DB that returns realistic catalog rows.
"""

from __future__ import annotations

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
    "policy",
    "default_policy",
    "replacement_message",
    "default_replacement_message",
    "model",
    "default_model",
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
    available_in_catalog: bool = True,
) -> dict[str, Any]:
    return {
        "id": f"id-{slug}",
        "slug": slug,
        "label": slug.replace("_", " ").title(),
        "description": f"{slug} description",
        "type": "policy_evaluator",
        "policy": policy,
        "model": model,
        "allowed_models": list(_ALLOWED),
        "replacement_message": replacement_message,
        "cadence": "every_turn",
        "enabled": enabled,
        "available_in_catalog": available_in_catalog,
        "is_custom": is_custom,
        "default_policy": default_policy if default_policy is not None else f"default {slug} policy",
        "default_model": default_model,
        "default_replacement_message": default_replacement_message,
        "default_enabled": default_enabled,
        "created_by_user_id": None,
        "updated_by_user_id": None,
        "created_at": None,
        "updated_at": None,
    }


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
        # RETURNING row exercises the row-sourced is_custom contract. ``None``
        # base row models an absent target so the service raises.
        if self._base_row is None:
            return SimpleNamespace(rowcount=0, fetchone=lambda: None)
        updated = dict(self._base_row)
        updated["policy"] = parameters["policy"]
        updated["model"] = parameters["model"]
        updated["replacement_message"] = parameters["replacement_message"]
        updated["enabled"] = parameters["enabled"]
        updated["is_custom"] = (
            parameters["policy"] != self._base_row["default_policy"]
            or parameters["model"] != self._base_row["default_model"]
            or parameters["replacement_message"] != self._base_row["default_replacement_message"]
            or parameters["enabled"] != self._base_row["default_enabled"]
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

    def async_session_factory(self) -> _RecordingSession:
        return self.session


@pytest.mark.asyncio
async def test_get_guardrail_settings_orders_by_fixed_ids_and_maps_row(monkeypatch) -> None:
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
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB(rows)))

    settings = await tenant_config_service.get_guardrail_settings()

    # Stable display order = GUARDRAIL_IDS = (pii, adherence, roost).
    assert [s["id"] for s in settings] == ["pii_detection", "adherence_detection", "roost_open_safety"]
    assert settings[0]["policy"] == "Custom PII policy"
    assert settings[0]["is_custom"] is True
    assert settings[0]["allowed_models"] == _ALLOWED
    assert settings[1]["enabled"] is False
    assert settings[2]["default_model"] == "openrouter/openai/gpt-oss-safeguard-20b"


@pytest.mark.asyncio
async def test_get_guardrail_runtime_settings_returns_only_enabled(monkeypatch) -> None:
    rows = [
        _row(
            "pii_detection",
            policy="P",
            model="openai/gpt-5.4-mini",
            replacement_message="Block P",
            enabled=False,
            is_custom=False,
        ),
        _row(
            "adherence_detection",
            policy="A",
            model="openai/gpt-5.4-mini",
            replacement_message="Block A",
            enabled=True,
            is_custom=False,
        ),
    ]
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB(rows)))

    settings = await tenant_config_service.get_guardrail_runtime_settings(("pii_detection", "adherence_detection"))

    assert settings == {
        "adherence_detection": {
            "policy": "A",
            "replacement_message": "Block A",
            "model": "openai/gpt-5.4-mini",
        }
    }


@pytest.mark.asyncio
async def test_get_guardrail_runtime_settings_missing_row_falls_back_to_registry_default(monkeypatch) -> None:
    # Empty catalog: the built-in must still resolve at its shipped default,
    # never silently dropped (fail-open regression guard).
    from framework.guardrails.definitions import load_guardrail_definitions

    definitions = {d.slug: d for d in load_guardrail_definitions()}
    pii = definitions["pii_detection"]
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB([])))

    settings = await tenant_config_service.get_guardrail_runtime_settings(("pii_detection",))

    assert pii.default_enabled is True
    assert settings == {
        "pii_detection": {
            "policy": pii.default_policy,
            "replacement_message": pii.default_replacement_message,
            "model": pii.default_model,
        }
    }


@pytest.mark.asyncio
async def test_get_guardrail_settings_lists_builtins_when_catalog_empty(monkeypatch) -> None:
    from framework.guardrails.definitions import load_guardrail_definitions

    definitions = {d.slug: d for d in load_guardrail_definitions()}
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB([])))

    settings = await tenant_config_service.get_guardrail_settings()

    # All three built-ins listed at their registry defaults, in fixed order.
    assert [s["id"] for s in settings] == ["pii_detection", "adherence_detection", "roost_open_safety"]
    for payload in settings:
        definition = definitions[payload["id"]]
        assert payload["is_custom"] is False
        assert payload["policy"] == definition.default_policy
        assert payload["model"] == definition.default_model
        assert payload["enabled"] is definition.default_enabled


@pytest.mark.asyncio
async def test_get_guardrail_settings_layers_present_row_over_default(monkeypatch) -> None:
    # A present row wins; a missing sibling still falls back to its default.
    from framework.guardrails.definitions import load_guardrail_definitions

    definitions = {d.slug: d for d in load_guardrail_definitions()}
    rows = [
        _row(
            "pii_detection",
            policy="Custom PII",
            model="openai/gpt-5.4-mini",
            replacement_message="Custom block",
            enabled=False,
            is_custom=True,
        )
    ]
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB(rows)))

    settings = await tenant_config_service.get_guardrail_settings()
    by_id = {s["id"]: s for s in settings}

    assert by_id["pii_detection"]["policy"] == "Custom PII"
    assert by_id["pii_detection"]["is_custom"] is True
    assert by_id["adherence_detection"]["policy"] == definitions["adherence_detection"].default_policy
    assert by_id["adherence_detection"]["is_custom"] is False


@pytest.mark.asyncio
async def test_catalog_hidden_disabled_row_is_not_resurrected_by_registry_default(monkeypatch) -> None:
    # An active but catalog-hidden row that the tenant DISABLED must stay
    # disabled at runtime, and its custom policy/model must be honored — the
    # registry-default fallback only applies to genuinely absent rows, never to
    # a hidden one (which would re-enforce a guardrail the tenant turned off).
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
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_FakeDB(rows)))

    runtime = await tenant_config_service.get_guardrail_runtime_settings(("pii_detection",))
    assert runtime == {}  # disabled row honored, not resurrected to a default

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
        enabled=True,
        updated_by="user-x",
    )

    assert "updated_by_user_id = :updated_by" in session.statements[0]
    assert session.parameters[0]["updated_by"] == "user-x"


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
async def test_set_guardrail_setting_default_values_revert_to_not_custom(monkeypatch) -> None:
    # Submitting exactly the row's ``default_*`` values reverts it to non-custom.
    row = _row(
        "adherence_detection",
        policy="a prior custom policy",
        model="openrouter/openai/gpt-oss-safeguard-20b",
        replacement_message="a prior custom block",
        enabled=False,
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
        enabled=True,
        updated_by="auth0|admin",
    )

    probe.assert_awaited_once_with(
        guardrail_id="pii_detection",
        model="openai/gpt-5.4-mini",
        tenant="syncly",
        policy="Flag sensitive information.",
    )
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
    db = _FakeDB([row])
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
