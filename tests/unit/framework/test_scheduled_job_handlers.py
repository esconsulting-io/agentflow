"""Offline tests for scheduled job handlers.

Mocks the underlying tool and the account-iteration helper — no DB, no LLM,
no real API calls.
"""

from __future__ import annotations

from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest

from framework.knowledge.kb_persistence import WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL
from framework.workers import scheduled_job_handlers as handlers

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_TENANT_ID = "tenant-7"


class _FakeResult:
    def __init__(self, rowcount: int | None) -> None:
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, rowcounts: list[int | None]) -> None:
        self._rowcounts = rowcounts
        self.statements: list[tuple[str, dict[str, Any] | None]] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def begin(self) -> _FakeSession:
        return self

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        self.statements.append((str(statement), params))
        return _FakeResult(self._rowcounts.pop(0))


@pytest.fixture
def patch_generator(monkeypatch):
    """Patch the recommendation generator the handler imports lazily.

    The handler does ``from tools.research.account_research.account_recommendations
    import generate_recommendations_for_account`` at call time and invokes it with
    a positional ``account_id``, so patch that exact symbol at the source module.
    """
    calls: list[str] = []

    async def fake_generator(account_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        # The daily scheduled job is freshness-gated: it must NOT force regeneration,
        # so already-fresh accounts short-circuit without an LLM call.
        assert force_refresh is False
        calls.append(account_id)
        return {"account_id": account_id, "recommendations": []}

    import tools.research.account_research.account_recommendations as account_recommendations

    monkeypatch.setattr(account_recommendations, "generate_recommendations_for_account", fake_generator)
    return calls


@pytest.mark.asyncio
async def test_processes_explicit_account_batch(patch_generator):
    result = await handlers.handle_recommendation_generation(_TENANT_ID, {"account_ids": ["a1", "a2", "a3"]})

    # The mock generator must actually be invoked once per account — a wrong patch
    # target would leave this empty and the test must fail loudly rather than pass.
    assert len(patch_generator) == 3
    assert patch_generator == ["a1", "a2", "a3"]
    assert result == {
        "processed": 3,
        "failed": 0,
        "results": [
            {"account_id": "a1", "status": "ok"},
            {"account_id": "a2", "status": "ok"},
            {"account_id": "a3", "status": "ok"},
        ],
    }


@pytest.mark.parametrize(
    "config",
    [
        pytest.param({"batch_size": 25}, id="account-ids-absent"),
        pytest.param({"batch_size": 25, "account_ids": None}, id="account-ids-null"),
        pytest.param({"batch_size": 25, "account_ids": []}, id="account-ids-empty"),
    ],
)
@pytest.mark.asyncio
async def test_falls_back_to_active_account_ids(monkeypatch, patch_generator, config):
    async def fake_active_ids(limit: int) -> list[str]:
        assert limit == 25
        return ["b1", "b2"]

    monkeypatch.setattr(handlers, "_get_active_account_ids", fake_active_ids)

    result = await handlers.handle_recommendation_generation(_TENANT_ID, config)

    assert len(patch_generator) == 2
    assert patch_generator == ["b1", "b2"]
    assert result == {
        "processed": 2,
        "failed": 0,
        "results": [
            {"account_id": "b1", "status": "ok"},
            {"account_id": "b2", "status": "ok"},
        ],
    }


@pytest.mark.parametrize(
    "account_ids",
    [
        "",
        "account-1",
        {},
        [""],
        [" account-1"],
        ["account-1 "],
        ["account-1", "account-1"],
        [123],
    ],
)
@pytest.mark.asyncio
async def test_malformed_explicit_account_ids_do_not_broaden_to_tenant_enumeration(
    monkeypatch,
    patch_generator,
    account_ids,
):
    async def unexpected_enumeration(_limit: int) -> list[str]:
        raise AssertionError("malformed explicit account_ids must not enumerate tenant accounts")

    monkeypatch.setattr(handlers, "_get_active_account_ids", unexpected_enumeration)

    with pytest.raises(ValueError, match="account_ids"):
        await handlers.handle_recommendation_generation(_TENANT_ID, {"account_ids": account_ids})

    assert patch_generator == []


@pytest.mark.asyncio
async def test_defaults_to_wide_recommendation_batch(monkeypatch, patch_generator):
    """With no configured batch_size the recommendation job covers the wide
    RECOMMENDATION_BATCH_SIZE set (not the shared summary/news ACCOUNT_BATCH_SIZE),
    relying on the freshness gate to keep re-runs cheap."""
    seen_limit: list[int] = []

    async def fake_active_ids(limit: int) -> list[str]:
        seen_limit.append(limit)
        return ["c1"]

    monkeypatch.setattr(handlers, "_get_active_account_ids", fake_active_ids)

    await handlers.handle_recommendation_generation(_TENANT_ID, {})

    assert seen_limit == [handlers.RECOMMENDATION_BATCH_SIZE]
    assert handlers.RECOMMENDATION_BATCH_SIZE > handlers.ACCOUNT_BATCH_SIZE


@pytest.mark.asyncio
async def test_get_active_account_ids_reads_warehouse_records(monkeypatch):
    """Account enumeration goes through the warehouse GraphQL records path
    (most-recently-updated first) and extracts record ids. There is no local
    ``accounts`` table, so a raw SQL fallback would fail against tenant DBs."""
    captured: dict[str, Any] = {}

    async def fake_list_records_impl(object_type: str, **kwargs: Any) -> dict[str, Any]:
        captured["object_type"] = object_type
        captured.update(kwargs)
        return {
            "records": [
                {"id": "acc-1", "display_name": "One"},
                {"id": "acc-2", "display_name": "Two"},
                {"display_name": "missing id — dropped"},
            ],
            "has_more": False,
        }

    import tools.records.search as search

    monkeypatch.setattr(search, "_list_records_impl", fake_list_records_impl)

    account_ids = await handlers._get_active_account_ids(limit=200)

    # Records without an id are dropped rather than yielding a null account id.
    assert account_ids == ["acc-1", "acc-2"]
    assert captured["object_type"] == "accounts"
    assert captured["sort_field"] == "updatedAt"
    assert captured["sort_order"] == "desc"
    # A single page is capped at the records endpoint's 100 max, never the full 200.
    assert captured["limit"] == 100
    assert captured["offset"] == 0


@pytest.mark.asyncio
async def test_get_active_account_ids_pages_beyond_the_100_record_cap(monkeypatch):
    """The records endpoint caps a page at 100, so a 200-wide enumeration must page
    through (offset-advanced) and accumulate — not request 200 in one call."""
    calls: list[dict[str, Any]] = []

    async def fake_list_records_impl(object_type: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        offset = kwargs["offset"]
        start = offset + 1
        records = [{"id": f"acc-{start + i}"} for i in range(100)]
        # Deliberately omit `has_more` (mirrors a response with no numeric `total`):
        # a full page must keep paging, driven by page fullness, not `has_more`.
        return {"records": records}

    import tools.records.search as search

    monkeypatch.setattr(search, "_list_records_impl", fake_list_records_impl)

    account_ids = await handlers._get_active_account_ids(limit=handlers.RECOMMENDATION_BATCH_SIZE)

    assert len(account_ids) == 200
    assert account_ids[0] == "acc-1"
    assert account_ids[-1] == "acc-200"
    assert [c["limit"] for c in calls] == [100, 100]
    assert [c["offset"] for c in calls] == [0, 100]


@pytest.mark.asyncio
async def test_get_active_account_ids_propagates_enumeration_failure(monkeypatch):
    """A warehouse/GraphQL failure during enumeration surfaces (fail-loud) so the
    job is recorded as failed — it must not be swallowed into a silent 0-processed."""

    async def fake_list_records_impl(object_type: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("warehouse unavailable")

    import tools.records.search as search

    monkeypatch.setattr(search, "_list_records_impl", fake_list_records_impl)

    with pytest.raises(RuntimeError, match="warehouse unavailable"):
        await handlers._get_active_account_ids(limit=50)


@pytest.mark.asyncio
async def test_no_accounts_returns_empty_result(monkeypatch):
    async def fake_active_ids(limit: int) -> list[str]:
        return []

    monkeypatch.setattr(handlers, "_get_active_account_ids", fake_active_ids)

    result = await handlers.handle_recommendation_generation(_TENANT_ID, {})

    assert result == {"processed": 0, "results": []}


@pytest.mark.asyncio
async def test_per_account_tool_error_does_not_cascade(monkeypatch):
    """A ToolError on one account is recorded, not propagated — the generator
    raises ToolError for every failure path, so the loop must contain it."""
    from framework.exceptions import ToolError

    calls: list[str] = []

    async def flaky_generator(account_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        calls.append(account_id)
        if account_id == "boom":
            raise ToolError("generator failed", tool_name="generate_account_recommendations", error_type="LLM_ERROR")
        return {"account_id": account_id, "recommendations": []}

    import tools.research.account_research.account_recommendations as account_recommendations

    monkeypatch.setattr(account_recommendations, "generate_recommendations_for_account", flaky_generator)

    result = await handlers.handle_recommendation_generation(_TENANT_ID, {"account_ids": ["ok1", "boom", "ok2"]})

    assert calls == ["ok1", "boom", "ok2"]
    assert result["processed"] == 3
    assert result["failed"] == 1
    statuses = {r["account_id"]: r["status"] for r in result["results"]}
    assert statuses == {"ok1": "ok", "boom": "error", "ok2": "ok"}
    boom = next(r for r in result["results"] if r["account_id"] == "boom")
    assert "generator failed" in boom["error"]


@pytest.mark.asyncio
async def test_all_accounts_failed_raises(monkeypatch):
    """When every account fails the handler raises so the scheduled-job runner
    records a failure instead of marking the run successful."""
    from framework.exceptions import ToolError

    calls: list[str] = []

    async def always_fails(account_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        calls.append(account_id)
        raise ToolError("generator failed", tool_name="generate_account_recommendations", error_type="LLM_ERROR")

    import tools.research.account_research.account_recommendations as account_recommendations

    monkeypatch.setattr(account_recommendations, "generate_recommendations_for_account", always_fails)

    with pytest.raises(RuntimeError, match="failed for all 2 accounts"):
        await handlers.handle_recommendation_generation(_TENANT_ID, {"account_ids": ["x1", "x2"]})

    assert calls == ["x1", "x2"]


@pytest.mark.asyncio
async def test_kb_processing_reaper_fails_stranded_kbs(monkeypatch):
    """Each stranded KB id is loaded and marked failed via the single-source helper."""
    stranded_ids = ["kb-1", "kb-2"]

    async def fake_get_stranded(threshold_seconds: int):  # noqa: ANN202
        assert threshold_seconds == 1800
        return [
            handlers._StrandedWebsiteIngestion(
                kb_id=kb_id,
                kb_name=f"name-{kb_id}",
                is_active=True,
                processing_status="processing",
                has_documents=True,
            )
            for kb_id in stranded_ids
        ]

    loaded: list[str] = []

    async def fake_load(kb_id: str):
        loaded.append(kb_id)
        return object()

    saved: list[tuple[Any, str, str]] = []

    async def fake_save_best_effort(kb, status, error):  # noqa: ANN001
        saved.append((kb, status, error))
        return True

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    import framework.knowledge.kb_lookup as kb_lookup
    import framework.knowledge.kb_persistence as kb_persistence

    monkeypatch.setattr(kb_lookup, "load_knowledge_base_without_initialization", fake_load)
    monkeypatch.setattr(kb_persistence, "save_website_processing_status_best_effort", fake_save_best_effort)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert loaded == stranded_ids
    assert [s[1] for s in saved] == ["failed", "failed"]
    assert all("marked failed by reaper" in s[2] for s in saved)
    assert result == {
        "reaped": 2,
        "results": [
            {"kb_id": "kb-1", "status": "failed"},
            {"kb_id": "kb-2", "status": "failed"},
        ],
    }


@pytest.mark.asyncio
async def test_kb_processing_reaper_deletes_stale_unpublished_ingestion(monkeypatch):
    async def fake_get_stranded(_threshold_seconds: int):  # noqa: ANN202
        return [
            handlers._StrandedWebsiteIngestion(
                kb_id="kb-provisional",
                kb_name="provisional source",
                is_active=False,
                processing_status="cleanup_pending",
                has_documents=False,
            )
        ]

    deleted: list[tuple[str, str]] = []

    async def fake_delete(*, kb_id: str, kb_name: str):  # noqa: ANN202
        deleted.append((kb_id, kb_name))
        return SimpleNamespace(verified=True)

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    import framework.knowledge.kb_lifecycle as kb_lifecycle

    monkeypatch.setattr(kb_lifecycle, "delete_kb_resources_by_identity", fake_delete)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert deleted == [("kb-provisional", "provisional source")]
    assert result == {
        "reaped": 1,
        "results": [{"kb_id": "kb-provisional", "status": "deleted"}],
    }


@pytest.mark.asyncio
async def test_kb_processing_reaper_claims_stale_processing_before_deletion(monkeypatch):
    observed_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)

    async def fake_get_stranded(_threshold_seconds: int):  # noqa: ANN202
        return [
            handlers._StrandedWebsiteIngestion(
                kb_id="kb-provisional",
                kb_name="provisional source",
                is_active=False,
                processing_status="processing",
                has_documents=False,
                updated_at=observed_at,
            )
        ]

    claims: list[tuple[str, str, datetime | None]] = []

    async def fake_claim(kb_id: str, *, expected_status: str, expected_updated_at):  # noqa: ANN001, ANN202
        claims.append((kb_id, expected_status, expected_updated_at))
        return True

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    import framework.knowledge.kb_persistence as kb_persistence

    monkeypatch.setattr(kb_persistence, "claim_stale_provisional_website_ingestion", fake_claim)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert claims == [("kb-provisional", "processing", observed_at)]
    assert result == {
        "reaped": 0,
        "results": [{"kb_id": "kb-provisional", "status": "cleanup_pending"}],
    }


@pytest.mark.parametrize(
    ("processing_status", "publication_protocol"),
    [
        ("publish_pending", None),
        ("processing", WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL),
    ],
)
@pytest.mark.asyncio
async def test_kb_processing_reaper_publishes_completed_unpublished_index(
    monkeypatch,
    processing_status: str,
    publication_protocol: str | None,
):
    kb = SimpleNamespace(
        id="kb-publish",
        name="publish me",
        source_config={"website": {"processing_status": processing_status}},
    )
    observed_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)

    async def fake_get_stranded(_threshold_seconds: int):  # noqa: ANN202
        return [
            handlers._StrandedWebsiteIngestion(
                kb_id="kb-publish",
                kb_name="publish me",
                is_active=False,
                processing_status=processing_status,
                has_documents=True,
                updated_at=observed_at,
                provisional_publication_protocol=publication_protocol,
            )
        ]

    async def fake_load(kb_id: str):  # noqa: ANN202
        assert kb_id == "kb-publish"
        return kb

    publications: list[tuple[str, str, datetime | None, str | None]] = []

    async def fake_publish(  # noqa: ANN202
        kb_id: str,
        *,
        expected_status: str,
        expected_updated_at,
        required_protocol: str | None,
    ):
        publications.append((kb_id, expected_status, expected_updated_at, required_protocol))
        return True

    finalized: list[str] = []

    async def fake_register(_kb) -> None:  # noqa: ANN001
        finalized.append("register")

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    import framework.knowledge.creation_runtime as creation_runtime
    import framework.knowledge.kb_lookup as kb_lookup
    import framework.knowledge.kb_persistence as kb_persistence

    monkeypatch.setattr(kb_lookup, "load_provisional_knowledge_base_without_initialization", fake_load)
    monkeypatch.setattr(kb_persistence, "publish_provisional_website_ingestion", fake_publish)
    monkeypatch.setattr(creation_runtime, "register_kb_in_registry", fake_register)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert publications == [
        (
            "kb-publish",
            processing_status,
            observed_at,
            WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL if processing_status == "processing" else None,
        )
    ]
    assert finalized == ["register"]
    assert result == {
        "reaped": 1,
        "results": [{"kb_id": "kb-publish", "status": "published"}],
    }


@pytest.mark.asyncio
async def test_kb_processing_reaper_discovers_active_and_provisional_ingestions(monkeypatch):
    statements: list[tuple[str, dict[str, Any] | None]] = []
    observed_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)

    class _RowsResult:
        def fetchall(self):  # noqa: ANN201
            return [
                SimpleNamespace(
                    id="kb-active",
                    name="published",
                    is_active=True,
                    processing_status="processing",
                    has_documents=True,
                    updated_at=observed_at,
                    provisional_publication_protocol=WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
                ),
                SimpleNamespace(
                    id="kb-provisional",
                    name="provisional",
                    is_active=False,
                    processing_status="cleanup_pending",
                    has_documents=False,
                    updated_at=observed_at,
                    provisional_publication_protocol=None,
                ),
            ]

    class _Session:
        async def __aenter__(self):  # noqa: ANN204
            return self

        async def __aexit__(self, *_args):  # noqa: ANN204
            return False

        async def execute(self, statement, params=None):  # noqa: ANN001, ANN201
            statements.append((str(statement), params))
            return _RowsResult()

    monkeypatch.setattr(handlers, "get_async_session", _Session)

    result = await handlers._get_stranded_website_ingestions(1800)

    assert result == [
        handlers._StrandedWebsiteIngestion(
            kb_id="kb-active",
            kb_name="published",
            is_active=True,
            processing_status="processing",
            has_documents=True,
            updated_at=observed_at,
            provisional_publication_protocol=WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
        ),
        handlers._StrandedWebsiteIngestion(
            kb_id="kb-provisional",
            kb_name="provisional",
            is_active=False,
            processing_status="cleanup_pending",
            has_documents=False,
            updated_at=observed_at,
            provisional_publication_protocol=None,
        ),
    ]
    assert len(statements) == 1
    sql, params = statements[0]
    assert "SELECT id, name, is_active" in sql
    assert "cleanup_pending" in sql
    assert "publish_pending" in sql
    assert "WHERE is_active = true" not in sql
    assert params == {"threshold": 1800}


@pytest.mark.asyncio
async def test_kb_processing_reaper_isolates_provisional_cleanup_failure(monkeypatch):
    async def fake_get_stranded(_threshold_seconds: int):  # noqa: ANN202
        return [
            handlers._StrandedWebsiteIngestion(
                kb_id="kb-provisional",
                kb_name="provisional source",
                is_active=False,
                processing_status="cleanup_pending",
                has_documents=False,
            )
        ]

    async def fake_delete(*, kb_id: str, kb_name: str):  # noqa: ANN202, ARG001
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    import framework.knowledge.kb_lifecycle as kb_lifecycle

    monkeypatch.setattr(kb_lifecycle, "delete_kb_resources_by_identity", fake_delete)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert result == {
        "reaped": 0,
        "results": [{"kb_id": "kb-provisional", "status": "cleanup_failed"}],
    }


@pytest.mark.asyncio
async def test_kb_processing_reaper_no_stranded_returns_empty(monkeypatch):
    async def fake_get_stranded(threshold_seconds: int) -> list[str]:
        return []

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {})

    assert result == {"reaped": 0, "results": []}


@pytest.mark.asyncio
async def test_kb_processing_reaper_honors_config_threshold_override(monkeypatch):
    async def fake_get_stranded(threshold_seconds: int) -> list[str]:
        assert threshold_seconds == 60
        return []

    monkeypatch.setattr(handlers, "_get_stranded_website_ingestions", fake_get_stranded)

    result = await handlers.handle_kb_processing_reaper(_TENANT_ID, {"stale_threshold_seconds": 60})

    assert result == {"reaped": 0, "results": []}


def test_recommendation_generation_handler_registered():
    from framework.workers import scheduled_job_worker

    scheduled_job_worker._HANDLERS.clear()
    handlers.register_all_handlers()
    assert "recommendation_generation" in scheduled_job_worker._HANDLERS
    assert scheduled_job_worker._HANDLERS["recommendation_generation"] is handlers.handle_recommendation_generation


@pytest.mark.asyncio
async def test_extension_scheduled_job_specs_and_handlers_compose_deterministically():
    from framework.extensions import register_extension_scheduled_job
    from framework.extensions.contributions import extension_contribution_registry
    from framework.workers import scheduled_job_worker

    async def z_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    async def a_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker._HANDLERS)
    scheduled_job_worker._HANDLERS.clear()
    try:
        register_extension_scheduled_job("z_customer_refresh", schedule="0 9 * * *", timezone="UTC", handler=z_handler)
        register_extension_scheduled_job("a_customer_refresh", schedule="0 8 * * *", timezone="UTC", handler=a_handler)

        specs = handlers.get_scheduled_job_specs()
        handlers.register_all_handlers()

        assert [spec["job_type"] for spec in specs[-2:]] == ["a_customer_refresh", "z_customer_refresh"]
        assert scheduled_job_worker._HANDLERS["a_customer_refresh"] is a_handler
        assert scheduled_job_worker._HANDLERS["z_customer_refresh"] is z_handler
        assert await scheduled_job_worker._HANDLERS["a_customer_refresh"]("tenant-a", {}) == {"processed": 0}
    finally:
        scheduled_job_worker._HANDLERS.clear()
        scheduled_job_worker._HANDLERS.update(handler_snapshot)
        extension_contribution_registry.restore(snapshot)


def test_extension_scheduled_jobs_cannot_replace_builtins(monkeypatch: pytest.MonkeyPatch):
    from framework.bootstrap.startup import Application
    from framework.extensions import ExtensionContributionError, register_extension_scheduled_job
    from framework.extensions.contributions import extension_contribution_registry
    from framework.workers import scheduled_job_worker

    async def replacement(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker._HANDLERS)
    try:
        register_extension_scheduled_job(
            "kb_processing_reaper", schedule="0 8 * * *", timezone="UTC", handler=replacement
        )

        with pytest.raises(ExtensionContributionError, match="collide.*kb_processing_reaper"):
            handlers.get_scheduled_job_specs()
        with pytest.raises(ExtensionContributionError, match="collide.*kb_processing_reaper"):
            handlers.register_all_handlers()

        tool_defaults = import_module("agents.tool_defaults")
        integration_manifests = import_module("framework.integrations.manifests")
        integration_probes = import_module("framework.integrations.probes")
        artifact_defaults = import_module("framework.artifacts.defaults")
        monkeypatch.setattr(tool_defaults, "validate_system_agent_tool_defaults", lambda _tools: None)
        monkeypatch.setattr(integration_manifests, "validate_integration_manifest_agent_bindings", lambda _agents: None)
        monkeypatch.setattr(integration_probes, "validate_integration_probe_bindings", lambda: None)
        monkeypatch.setattr(artifact_defaults, "load_artifact_defaults", lambda **_kwargs: [])
        with pytest.raises(ExtensionContributionError, match="collide.*kb_processing_reaper"):
            Application._validate_composed_registries({})
    finally:
        scheduled_job_worker._HANDLERS.clear()
        scheduled_job_worker._HANDLERS.update(handler_snapshot)
        extension_contribution_registry.restore(snapshot)


def test_retention_resolvers_honor_defaults_and_reject_invalid(monkeypatch):
    class RetentionDays(int):
        pass

    monkeypatch.setattr(handlers, "LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", 30)
    monkeypatch.setattr(handlers, "AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", 21)

    assert handlers._resolve_snapshot_retention_days({}) == 30
    assert handlers._resolve_agent_lab_trace_phase_retention_days({}) == 21
    assert handlers._resolve_snapshot_retention_days({"retention_days": 14}) == 14
    assert handlers._resolve_agent_lab_trace_phase_retention_days({"retention_days": 14}) == 14
    assert handlers._resolve_agent_lab_trace_phase_retention_days({"retention_days": RetentionDays(14)}) == 14

    for invalid_value in (0, -1, True, "14"):
        with pytest.raises(ValueError, match="retention_days must be a positive integer"):
            handlers._resolve_agent_lab_trace_phase_retention_days({"retention_days": invalid_value})


@pytest.mark.asyncio
async def test_agent_lab_trace_phase_reaper_deletes_old_phase_rows_and_orphan_blobs(monkeypatch):
    fake_session = _FakeSession([2, 1, 3])

    monkeypatch.setattr(handlers, "get_async_session", lambda: fake_session)

    result = await handlers.handle_agent_lab_trace_phase_reaper(_TENANT_ID, {"retention_days": 14})

    assert result == {"deleted_parts": 2, "deleted_orphan_payloads": 1, "deleted_blobs": 3}
    assert len(fake_session.statements) == 3
    assert "DELETE FROM conversation_parts" in fake_session.statements[0][0]
    assert "origin_type = 'agent_lab'" not in fake_session.statements[0][0]
    assert "phase_request" in fake_session.statements[0][0]
    assert "phase_response" in fake_session.statements[0][0]
    assert fake_session.statements[0][1] == {"days": 14}
    assert "DELETE FROM agent_lab_trace_phase_payloads" in fake_session.statements[1][0]
    assert "DELETE FROM agent_lab_trace_phase_blobs" in fake_session.statements[2][0]


@pytest.mark.asyncio
async def test_agent_lab_trace_phase_reaper_rejects_missing_rowcount(monkeypatch):
    fake_session = _FakeSession([2, None, 3])

    monkeypatch.setattr(handlers, "get_async_session", lambda: fake_session)

    with pytest.raises(
        RuntimeError, match="agent_lab_trace_phase_reaper orphan payload delete did not report rowcount"
    ):
        await handlers.handle_agent_lab_trace_phase_reaper(_TENANT_ID, {"retention_days": 14})


@pytest.mark.asyncio
async def test_agent_lab_trace_phase_reaper_rejects_negative_rowcount(monkeypatch):
    fake_session = _FakeSession([2, -1, 3])

    monkeypatch.setattr(handlers, "get_async_session", lambda: fake_session)

    with pytest.raises(
        RuntimeError, match="agent_lab_trace_phase_reaper orphan payload delete reported negative rowcount"
    ):
        await handlers.handle_agent_lab_trace_phase_reaper(_TENANT_ID, {"retention_days": 14})


def test_default_scheduled_jobs_cover_all_registered_handlers():
    from framework.workers import scheduled_job_worker

    scheduled_job_worker._HANDLERS.clear()
    handlers.register_all_handlers()

    seeded_types = {spec["job_type"] for spec in handlers.get_scheduled_job_specs()}
    assert seeded_types == set(scheduled_job_worker._HANDLERS.keys())
