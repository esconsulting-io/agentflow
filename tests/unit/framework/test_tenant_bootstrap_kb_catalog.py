from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import _bootstrap_tenant_contents
from framework.knowledge.system_kbs import SystemKBSpec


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
        self.upserts: list[dict[str, object]] = []
        self.assign_guardrails_if_absent_in_session = AsyncMock()

    def async_session_factory(self) -> _SeedSessionContext:
        return _GuardrailSessionContext()

    async def upsert_db_guardrail(self, **kwargs: object) -> None:
        self.upserts.append(kwargs)


class _GuardrailSession:
    async def execute(self, _statement: object) -> object:
        return SimpleNamespace(fetchall=lambda: [SimpleNamespace(id="agent-1")])

    async def commit(self) -> None:
        return None


class _GuardrailSessionContext:
    async def __aenter__(self) -> _GuardrailSession:
        return _GuardrailSession()

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


def _llm_guardrail_definition(default_model: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        slug="pii_detection",
        assigned_by_default=True,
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


@pytest.mark.asyncio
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

    monkeypatch.setattr(tenant_bootstrap.AgentFactory, "ensure_implementations_registered", lambda: None)
    monkeypatch.setattr(tenant_bootstrap, "_upsert_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_delete_orphaned_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_relationships", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_tenant_tools", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_resource_catalog", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(tenant_bootstrap, "_initialize_budget_policies", AsyncMock())
    monkeypatch.setattr(tenant_bootstrap, "_sync_guardrail_catalog", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_sub_agent_counts", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_prompt_defaults", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_seed_scheduled_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[source_spec]))
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "syncly")

    async def sync_catalog(received_db: object, *, specs: list[SystemKBSpec]) -> dict[str, int]:
        observed["db"] = received_db
        observed["specs"] = specs
        return {
            "kbs_upserted": 1,
            "kbs_deactivated": 0,
            "kb_assignments_created": 1,
            "kb_assignments_pruned": 0,
            "skipped_locked": 0,
        }

    async def fail_reindex(*_args: object, **_kwargs: object) -> dict[str, int]:
        raise AssertionError("bootstrap_tenant must not reindex system KB sources")

    monkeypatch.setattr("framework.knowledge.system_kbs.sync_system_kb_catalog", sync_catalog)
    monkeypatch.setattr("framework.knowledge.system_kbs.reindex_system_kb_sources", fail_reindex)

    result = await _bootstrap_tenant_contents(db)

    assert result.kbs_synced == 1
    assert not any("catalog converger" in warning for warning in result.warnings)
    assert observed == {"db": db, "specs": [source_spec]}


@pytest.mark.asyncio
async def test_bootstrap_tenant_marks_skipped_catalog_convergence_deferred(monkeypatch: pytest.MonkeyPatch) -> None:
    db = object()
    monkeypatch.setattr(tenant_bootstrap.AgentFactory, "ensure_implementations_registered", lambda: None)
    monkeypatch.setattr(tenant_bootstrap, "_upsert_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_delete_orphaned_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_relationships", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_tenant_tools", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_resource_catalog", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(tenant_bootstrap, "_initialize_budget_policies", AsyncMock())
    monkeypatch.setattr(tenant_bootstrap, "_sync_guardrail_catalog", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_sub_agent_counts", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_prompt_defaults", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_seed_scheduled_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[]))
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "syncly")
    monkeypatch.setattr(
        "framework.knowledge.system_kbs.sync_system_kb_catalog",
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

    result = await _bootstrap_tenant_contents(db)

    assert result.kbs_synced == 0
    assert result.deferred is True
    assert result.errors == []
    assert result.warnings[-1] == "KB sync deferred because another catalog converger held the tenant lock"


@pytest.mark.parametrize(
    ("work", "deferred"),
    [
        pytest.param(None, False, id="already-converged"),
        pytest.param(False, True, id="another-owner-converging"),
    ],
)
@pytest.mark.asyncio
async def test_bootstrap_tenant_initializes_budget_policies_when_it_does_not_converge(
    monkeypatch: pytest.MonkeyPatch, work: bool | None, deferred: bool
) -> None:
    """Budget policy initialization runs on every bootstrap, as before readiness existed."""

    @asynccontextmanager
    async def catalog_convergence(_db: Any, **_selection: Any):
        yield work

    db = object()
    initialize = AsyncMock()
    monkeypatch.setattr("framework.bootstrap.catalog_readiness.catalog_convergence", catalog_convergence)
    monkeypatch.setattr(tenant_bootstrap, "_initialize_budget_policies", initialize)
    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", AsyncMock(side_effect=AssertionError))

    result = await tenant_bootstrap.bootstrap_tenant(db)

    assert result.deferred is deferred
    initialize.assert_awaited_once_with(db)

    initialize.side_effect = ValueError("inconsistent active policy")
    with pytest.raises(tenant_bootstrap.TenantBootstrapError, match="Budget policy initialization failed"):
        await tenant_bootstrap.bootstrap_tenant(db)


@pytest.mark.asyncio
async def test_load_tenant_system_kb_specs_rejects_async_seed_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load_seed_kb_kwargs(_tenant_name: str) -> list[dict]:
        return []

    async def apply_seed_kbs(_kwargs_list: list[dict]) -> None:
        raise AssertionError("async seed application must be rejected before the registry lock")

    monkeypatch.setattr("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", load_seed_kb_kwargs)
    monkeypatch.setattr("framework.bootstrap.seed_kbs.apply_seed_kbs", apply_seed_kbs)

    with pytest.raises(RuntimeError, match="apply_seed_kbs must remain synchronous and in-memory"):
        await tenant_bootstrap.load_tenant_system_kb_specs("syncly")


@pytest.mark.asyncio
async def test_guardrail_bootstrap_uses_enabled_model_for_unavailable_code_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_default = "openrouter/openai/gpt-oss-safeguard-20b"
    available_default = "openai/gpt-5.4-mini"
    definitions = [_llm_guardrail_definition(unavailable_default)]
    db = _GuardrailCatalogDatabase()

    class _ModelService:
        async def get_model_policy(self, _tenant: str) -> object:
            return object()

    monkeypatch.setattr("framework.guardrails.definitions.load_guardrail_definitions", lambda: definitions)
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.services.tenant_llm_service.get_tenant_llm_service", lambda: _ModelService())
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_available_guardrail_model_ids",
        lambda _policy: {available_default},
    )
    monkeypatch.setattr("framework.guardrails.seeding.seed_default_guardrails_for_agent", AsyncMock())

    await tenant_bootstrap._sync_guardrail_catalog(db)

    assert db.upserts[0]["default_model"] == available_default


@pytest.mark.asyncio
async def test_guardrail_bootstrap_preserves_declared_model_when_none_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definitions = [_llm_guardrail_definition("openai/gpt-5.4-mini")]
    db = _GuardrailCatalogDatabase()

    class _ModelService:
        async def get_model_policy(self, _tenant: str) -> object:
            return object()

    monkeypatch.setattr("framework.guardrails.definitions.load_guardrail_definitions", lambda: definitions)
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.services.tenant_llm_service.get_tenant_llm_service", lambda: _ModelService())
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_available_guardrail_model_ids",
        lambda _policy: set(),
    )
    seed = AsyncMock()
    monkeypatch.setattr("framework.guardrails.seeding.seed_default_guardrails_for_agent", seed)
    warning = Mock()
    monkeypatch.setattr(tenant_bootstrap.logger, "warning", warning)

    assert await tenant_bootstrap._sync_guardrail_catalog(db) == 1

    assert db.upserts[0]["default_model"] == "openai/gpt-5.4-mini"
    db.assign_guardrails_if_absent_in_session.assert_awaited_once()
    assert warning.call_args.kwargs["event"] == "tenant_bootstrap.guardrail_model_unavailable"


@pytest.mark.asyncio
async def test_seed_scheduled_jobs_bulk_inserts_composed_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _SeedSession()
    specs = (
        {"job_type": "core_job", "schedule": "0 1 * * *", "timezone": "UTC"},
        {"job_type": "extension_job", "schedule": "0 2 * * *", "timezone": "Asia/Dubai"},
    )

    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.workers.scheduled_job_handlers.get_scheduled_job_specs", lambda: specs)
    monkeypatch.setattr(
        "framework.utils.scheduled_job_time.calculate_next_run",
        lambda schedule, _timezone_name: datetime(2026, 8, 10, int(schedule.split()[1]), tzinfo=timezone.utc),
    )

    seeded = await tenant_bootstrap._seed_scheduled_jobs(_SeedDatabase(session))

    assert seeded == 2
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    assert "INSERT INTO scheduled_jobs" in sql
    assert "jsonb_to_recordset" in sql
    assert "RETURNING id" in sql
    assert isinstance(params, dict)
    assert params["tenant_id"] == "tenant-a"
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
