from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred, bootstrap_tenant
from framework.knowledge.system_kbs import SystemKBSpec
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy


class _SeedResult:
    def all(self) -> list[tuple[str]]:
        return [("job-1",), ("job-2",)]


class _SeedSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.committed = False

    async def execute(self, statement: object, params: object) -> _SeedResult:
        self.calls.append((str(statement), params))
        return _SeedResult()

    async def commit(self) -> None:
        self.committed = True


class _SeedSessionContext:
    def __init__(self, session: _SeedSession) -> None:
        self.session = session

    async def __aenter__(self) -> _SeedSession:
        return self.session

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


class _SeedDatabase:
    def __init__(self, session: _SeedSession) -> None:
        self.session = session

    def async_session_factory(self) -> _SeedSessionContext:
        return _SeedSessionContext(self.session)


class _GuardrailCatalogDatabase:
    def __init__(self) -> None:
        self.upserts: list[tuple[object, str | None]] = []

    async def upsert_db_guardrails(self, definitions: list[tuple[object, str | None]]) -> None:
        self.upserts.extend(definitions)


def _llm_guardrail_definition(default_model: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        slug="pii_detection",
        label="PII detection",
        description="PII",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy="policy",
        default_model=default_model,
        default_config={},
        default_replacement_message="blocked",
        cadence="every_turn",
    )


def _stub_bootstrap_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub every step except KB catalog sync, which each test supplies."""
    monkeypatch.setattr(tenant_bootstrap, "_assert_tenant_database", AsyncMock())
    monkeypatch.setattr(tenant_bootstrap, "_register_code_definitions", AsyncMock())
    monkeypatch.setattr(tenant_bootstrap, "_upsert_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_initialize_budget_policies", AsyncMock())
    monkeypatch.setattr(tenant_bootstrap, "_sync_relationships", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap.tool_registry, "sync_system_tools_to_db", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_platform_api_keys", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(tenant_bootstrap, "_sync_resource_catalog", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(tenant_bootstrap, "_sync_guardrail_catalog", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_sub_agent_counts", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_prompt_defaults", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_seed_scheduled_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "queue_memory_reembed_if_needed", AsyncMock(return_value=False))
    monkeypatch.setattr(tenant_bootstrap, "_report_reserved_attribution_name_collisions", AsyncMock(return_value=0))


async def test_bootstrap_tenant_syncs_system_kb_catalog_without_reindex(monkeypatch: pytest.MonkeyPatch) -> None:
    db = object()
    source_spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Source Playbook",
        description="Source-backed playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path="knowledge_bases/source_playbook.md",
        config={"source_type": "file"},
    )
    observed: dict[str, Any] = {}

    _stub_bootstrap_steps(monkeypatch)
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[source_spec]))
    monkeypatch.setattr(tenant_bootstrap, "get_current_tenant", lambda: "contoso")

    async def sync_catalog(received_db: object, *, specs: list[SystemKBSpec], tenant: str) -> dict[str, int]:
        observed["db"] = received_db
        observed["specs"] = specs
        observed["tenant"] = tenant
        return {
            "kbs_upserted": 1,
            "kbs_deactivated": 0,
            "kb_assignments_created": 1,
            "kb_assignments_pruned": 0,
            "skipped_locked": 0,
        }

    async def fail_reindex(*_args: object, **_kwargs: object) -> dict[str, int]:
        raise AssertionError("bootstrap_tenant must not reindex system KB sources")

    monkeypatch.setattr(tenant_bootstrap, "sync_system_kb_catalog", sync_catalog)
    monkeypatch.setattr("framework.knowledge.system_kbs.reindex_system_kb_sources", fail_reindex)

    result = await bootstrap_tenant(db)

    assert result.kbs_synced == 1
    assert observed == {"db": db, "specs": [source_spec], "tenant": "contoso"}


async def test_bootstrap_tenant_raises_deferred_when_catalog_convergence_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = object()
    _stub_bootstrap_steps(monkeypatch)
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[]))
    monkeypatch.setattr(tenant_bootstrap, "get_current_tenant", lambda: "contoso")
    monkeypatch.setattr(
        tenant_bootstrap,
        "sync_system_kb_catalog",
        AsyncMock(
            return_value={
                "kbs_upserted": 0,
                "kbs_deactivated": 0,
                "kb_assignments_created": 0,
                "kb_assignments_pruned": 0,
                "skipped_locked": 1,
            }
        ),
    )

    with pytest.raises(TenantBootstrapDeferred) as raised:
        await bootstrap_tenant(db)

    assert raised.value.tenant == "contoso"


async def test_bootstrap_tenant_survives_a_failing_reserved_name_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _stub_bootstrap_steps(monkeypatch)
    monkeypatch.setattr(tenant_bootstrap, "get_current_tenant", lambda: "contoso")
    monkeypatch.setattr(
        tenant_bootstrap,
        "_sync_knowledge_bases",
        AsyncMock(return_value={"kbs_upserted": 0, "skipped_locked": 0}),
    )
    monkeypatch.setattr(
        tenant_bootstrap,
        "_report_reserved_attribution_name_collisions",
        AsyncMock(side_effect=AttributeError("agents probe unavailable")),
    )

    result = await bootstrap_tenant(object())

    assert result.reserved_name_collisions is None
    assert "reserved-name collision report unavailable" in caplog.text
    assert "agents probe unavailable" not in caplog.text


async def test_guardrail_bootstrap_uses_waterfall_model_for_unavailable_declared_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definitions = [_llm_guardrail_definition("openrouter/openai/gpt-oss-safeguard-20b")]
    db = _GuardrailCatalogDatabase()
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}))
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.load_guardrail_definitions", lambda: definitions)

    await tenant_bootstrap._sync_guardrail_catalog(db, "tenant-a")

    assert db.upserts == [(definitions[0], "openai/gpt-5.4-mini")]


async def test_guardrail_bootstrap_skips_llm_guardrail_no_tenant_model_can_evaluate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definitions = [_llm_guardrail_definition(None)]
    db = _GuardrailCatalogDatabase()
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled=set()))
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.load_guardrail_definitions", lambda: definitions)
    warning = Mock()
    monkeypatch.setattr(tenant_bootstrap.logger, "warning", warning)

    assert await tenant_bootstrap._sync_guardrail_catalog(db, "tenant-a") == 0

    assert db.upserts == []
    assert warning.call_args.kwargs["event"] == "tenant_bootstrap.guardrail_model_unavailable"


async def test_seed_scheduled_jobs_bulk_inserts_composed_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _SeedSession()
    specs = (
        {"job_type": "core_job", "schedule": "0 1 * * *", "timezone": "UTC"},
        {"job_type": "extension_job", "schedule": "0 2 * * *", "timezone": "Asia/Dubai"},
    )

    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.get_scheduled_job_specs", lambda _tenant: specs)
    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.calculate_next_run",
        lambda schedule, _timezone_name: datetime(2026, 8, 10, int(schedule.split()[1]), tzinfo=timezone.utc),
    )

    seeded = await tenant_bootstrap._seed_scheduled_jobs(_SeedDatabase(session), "tenant-a")

    assert seeded == 2
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    assert "INSERT INTO scheduled_jobs" in sql
    assert "jsonb_to_recordset" in sql
    assert "RETURNING id" in sql
    assert isinstance(params, dict)
    assert "tenant_id" not in params and "tenant_id" not in sql
    assert json.loads(params["job_specs"]) == [
        {
            "job_type": "core_job",
            "schedule": "0 1 * * *",
            "timezone": "UTC",
            "next_run_at": "2026-08-10T01:00:00+00:00",
        },
        {
            "job_type": "extension_job",
            "schedule": "0 2 * * *",
            "timezone": "Asia/Dubai",
            "next_run_at": "2026-08-10T02:00:00+00:00",
        },
    ]
    assert session.committed is True
