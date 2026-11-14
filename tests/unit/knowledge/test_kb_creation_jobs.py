from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from framework.batch import job_store
from framework.budget.context import get_current_budget_context
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import get_auth_principal, get_tenant_id
from framework.knowledge import creation, creation_runtime
from framework.plugins.contracts import ScopeRef
from framework.services import ServiceRegistry
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


class _KB:
    def __init__(self) -> None:
        self._id = ""
        self.id = ""

        self.saved_is_active: bool | None = None

    async def save_to_database(self, *, is_active: bool | None = None, creation_ownership=None) -> None:
        self.saved_is_active = is_active
        self.id = self._id


@pytest.fixture(autouse=True)
def _generated_storage_boundary(monkeypatch):
    """Durable prefix leases are proved with real PostgreSQL in integration tests."""
    monkeypatch.setattr(creation, "claim_generated_resources", AsyncMock())

    async def run(work, _lease):
        return await work

    monkeypatch.setattr(creation, "run_with_generated_resource_heartbeat", run)


async def test_worker_uses_durable_stages_and_publishes_once(monkeypatch, tmp_path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("enterprise readiness")
    operation_id = str(uuid.uuid4())
    target_kb_id = uuid.uuid4()
    attempt_id = str(uuid.uuid4())
    settings = {
        "name": "Enterprise KB",
        "description": "",
        "source_type": "file",
        "tags_list": [],
        "group": "Knowledge Bases",
        "icon": None,
        "icon_color": None,
        "animation_type": None,
        "chunk_size": 1000,
        "overlap_percentage": 0.1,
        "chunking_strategy": "recursive",
        "vector_db_type": "pgvector",
        "kb_meta": None,
        "chunk_context_model": None,
        "enrichment_schema": None,
        "multi_vector_fields": None,
        "reranker_model": None,
        "default_title_alpha": None,
        "default_field_alphas_map": None,
        "is_public": True,
        "created_by_user_id": "user-1",
    }
    budget_context = tenant_budget_context("tenant-1")
    operation = SimpleNamespace(
        id=uuid.UUID(operation_id),
        target_kb_id=target_kb_id,
        owner_provider="fabrikam",
        owner_scope_type="hq",
        owner_scope_id="hq-1",
        settings=settings,
        runtime_context={
            "version": 1,
            "budget_context": budget_context.model_dump(mode="json", by_alias=True, exclude_none=True),
            "runtime_scope_snapshot": {
                "runtime_provider": "bridge",
                "runtime_scope_path": [{"provider": "bridge", "scopeType": "account", "scopeId": "account-1"}],
                "runtime_effective_config": {"settings": {"model": {"selectedChatAgentId": "agent-1"}}},
                "runtime_context": {"provider": "bridge"},
            },
        },
    )
    manifest = SimpleNamespace(
        object_key=str(source),
        checksum_sha256=creation.hashlib.sha256(source.read_bytes()).hexdigest(),
        source_definition={},
        media_type="text/plain",
    )
    kb = _KB()
    stages: list[str] = []
    tenant_contexts: list[str] = []
    rebuild_budget_contexts = []
    rebuild_tool_contexts = []

    monkeypatch.setattr(creation, "set_current_tenant", tenant_contexts.append)
    ownership = make_batch_job_ownership("job-1")
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(return_value=({"attempt": {"id": attempt_id}}, settings)),
    )
    monkeypatch.setattr(creation, "operation_execution_context", AsyncMock(return_value=(operation, [manifest])))
    monkeypatch.setattr(creation, "_register_provisional_ledger", AsyncMock())
    monkeypatch.setattr(creation, "_mark_provisional_present", AsyncMock())

    def _create_kb_instance(**kwargs):
        kb._id = kwargs["kb_id"]
        return kb

    monkeypatch.setattr(creation_runtime, "create_kb_instance", _create_kb_instance)

    async def _rebuild(_kb, *, file_sources, creation_ownership):
        assert len(file_sources) == 1
        retained = file_sources[str(source)]
        assert retained.object_key == f"knowledge_bases/{target_kb_id}/source.txt"
        assert retained.source_file == retained.object_key
        assert retained.original_filename is None
        assert retained.checksum_sha256 == manifest.checksum_sha256
        assert retained.size_bytes == source.stat().st_size
        assert retained.media_type == "text/plain"
        rebuild_budget_contexts.append(get_current_budget_context())
        principal = get_auth_principal()
        rebuild_tool_contexts.append(
            (
                get_tenant_id(),
                principal.tenant_name if principal is not None else None,
                principal.identity.kind if principal is not None else None,
                principal.runtime_provider if principal is not None else None,
                principal.runtime_scope_path if principal is not None else None,
                principal.runtime_effective_config if principal is not None else None,
            )
        )
        return {"doc-1"}

    monkeypatch.setattr(creation_runtime, "rebuild_provisional_kb", AsyncMock(side_effect=_rebuild))

    async def advance(_operation_id, _tenant_id, _lease_token, stage):
        stages.append(stage)

    monkeypatch.setattr(creation, "advance_worker_stage", advance)
    monkeypatch.setattr(creation, "publish_operation", AsyncMock())
    monkeypatch.setattr(creation, "finalize_ready_operation", AsyncMock())
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value={"status": "queued"}))

    await creation.process_kb_creation_job(job_id="job-1", operation_id=operation_id, tenant_id="tenant-1")

    assert kb.id == str(target_kb_id)
    assert tenant_contexts == ["tenant-1"]
    assert kb.saved_is_active is False
    assert stages == ["validating", "publishing"]
    creation.publish_operation.assert_awaited_once()
    creation.finalize_ready_operation.assert_awaited_once_with(operation_id, "tenant-1")
    creation_runtime.rebuild_provisional_kb.assert_awaited_once()
    assert creation_runtime.rebuild_provisional_kb.call_args.args == (kb,)
    assert rebuild_budget_contexts == [budget_context]
    assert rebuild_tool_contexts == [
        (
            "tenant-1",
            "tenant-1",
            "service",
            "bridge",
            ({"provider": "bridge", "scopeType": "account", "scopeId": "account-1"},),
            {"settings": {"model": {"selectedChatAgentId": "agent-1"}}},
        )
    ]
    job_store.mark_completed.assert_awaited_once_with(ownership)
    assert source.exists()


@pytest.mark.parametrize("processing_fails", [False, True])
async def test_worker_retains_same_basename_sources_and_removes_owned_downloads(monkeypatch, processing_fails) -> None:
    from framework.services import s3_service

    operation_id = str(uuid.uuid4())
    target_kb_id = uuid.uuid4()
    attempt_id = str(uuid.uuid4())
    settings = {
        "name": "Enterprise KB",
        "description": "Retained sources",
        "source_type": "file",
        "vector_db_type": "pgvector",
    }
    operation = SimpleNamespace(
        id=uuid.UUID(operation_id),
        target_kb_id=target_kb_id,
        settings=settings,
        runtime_context={
            "budget_context": tenant_budget_context("tenant-1").model_dump(
                mode="json", by_alias=True, exclude_none=True
            ),
            "runtime_scope_snapshot": None,
        },
    )
    source_bytes = b"enterprise readiness"
    manifests = [
        SimpleNamespace(
            id=uuid.uuid4(),
            object_key=f"temp/kb_creation_operations/operation-1/{number}/source.txt",
            checksum_sha256=creation.hashlib.sha256(source_bytes).hexdigest(),
            source_definition={"storage": "s3", "filename": "source.txt"},
            media_type="text/plain",
        )
        for number in range(2)
    ]
    kb = _KB()
    downloaded_paths: list[Path] = []
    retained_sources = []

    class _S3Service:
        async def download_file(self, _object_key: str, local_file_path: str) -> str:
            path = Path(local_file_path)
            downloaded_paths.append(path)
            path.write_bytes(source_bytes)
            return str(path)

    def create_kb_instance(**kwargs):
        assert kwargs["source_paths"] == []
        kb._id = kwargs["kb_id"]
        return kb

    async def rebuild_provisional_kb(_kb, *, file_sources, creation_ownership):
        assert all(path.read_bytes() == source_bytes for path in downloaded_paths)
        assert set(file_sources) == {str(path) for path in downloaded_paths}
        retained_sources.extend(file_sources.values())
        if processing_fails:
            raise RuntimeError("indexing failed")
        return {"doc-1"}

    get_operation_results = [{"status": "queued"}]
    if processing_fails:
        get_operation_results.append({"status": "processing"})

    monkeypatch.setattr(creation, "set_current_tenant", lambda _tenant_id: None)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(creation, "get_operation", AsyncMock(side_effect=get_operation_results))
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(return_value=({"attempt": {"id": attempt_id}}, settings)),
    )
    monkeypatch.setattr(creation, "operation_execution_context", AsyncMock(return_value=(operation, manifests)))
    monkeypatch.setattr(creation, "_register_provisional_ledger", AsyncMock())
    monkeypatch.setattr(creation, "_mark_provisional_present", AsyncMock())
    monkeypatch.setattr(creation_runtime, "create_kb_instance", create_kb_instance)
    monkeypatch.setattr(creation_runtime, "rebuild_provisional_kb", rebuild_provisional_kb)
    monkeypatch.setattr(creation, "advance_worker_stage", AsyncMock())
    monkeypatch.setattr(creation, "publish_operation", AsyncMock())
    monkeypatch.setattr(creation, "finalize_ready_operation", AsyncMock())
    monkeypatch.setattr(creation, "fail_operation", AsyncMock())
    monkeypatch.setattr(creation, "compensate_operation", AsyncMock())
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant_id: _S3Service())

    await creation.process_kb_creation_job(
        job_id=f"job-s3-{'failure' if processing_fails else 'success'}",
        operation_id=operation_id,
        tenant_id="tenant-1",
    )

    assert len(downloaded_paths) == 2
    assert len({source.object_key for source in retained_sources}) == 2
    assert len({source.document_id for source in retained_sources}) == 2
    assert [source.object_key for source in retained_sources] == [
        f"knowledge_bases/{target_kb_id}/{manifest.id}.txt" for manifest in manifests
    ]
    assert [source.original_filename for source in retained_sources] == ["source.txt", "source.txt"]
    assert creation.publish_operation.await_count == (0 if processing_fails else 1)
    assert job_store.mark_completed.await_count == (0 if processing_fails else 1)
    assert creation.fail_operation.await_count == (1 if processing_fails else 0)
    assert all(not path.parent.exists() for path in downloaded_paths)


class _FakeLLMService:
    def __init__(self, content: str = "", exc: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self._content = content
        self._exc = exc

    async def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        if self._exc is not None:
            raise self._exc
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))])


def _patch_worker_happy_path(monkeypatch, tmp_path, settings: dict) -> tuple[str, uuid.UUID, _KB, dict]:
    """Stub the durable worker's dependencies so one job runs end to end."""
    source = tmp_path / "0000-report.pdf"
    source.write_bytes(b"enterprise readiness")
    operation_id = str(uuid.uuid4())
    target_kb_id = uuid.uuid4()
    budget_context = tenant_budget_context("tenant-1")
    operation = SimpleNamespace(
        id=uuid.UUID(operation_id),
        target_kb_id=target_kb_id,
        owner_provider="fabrikam",
        owner_scope_type="hq",
        owner_scope_id="hq-1",
        settings=settings,
        runtime_context={
            "version": 1,
            "budget_context": budget_context.model_dump(mode="json", by_alias=True, exclude_none=True),
            "runtime_scope_snapshot": None,
        },
    )
    manifest = SimpleNamespace(
        object_key=str(source),
        checksum_sha256=creation.hashlib.sha256(source.read_bytes()).hexdigest(),
        source_definition={"filename": "Quarterly Report.pdf"},
        media_type="application/pdf",
    )
    kb = _KB()
    create_kwargs: dict = {}

    def _create(**kwargs):
        create_kwargs.update(kwargs)
        kb._id = kwargs["kb_id"]
        return kb

    monkeypatch.setattr(creation, "set_current_tenant", lambda _tenant_id: None)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value={"status": "queued"}))
    monkeypatch.setattr(
        creation, "lease_operation", AsyncMock(return_value=({"attempt": {"id": str(uuid.uuid4())}}, settings))
    )
    monkeypatch.setattr(creation, "operation_execution_context", AsyncMock(return_value=(operation, [manifest])))
    monkeypatch.setattr(creation, "_register_provisional_ledger", AsyncMock())
    monkeypatch.setattr(creation, "_mark_provisional_present", AsyncMock())
    monkeypatch.setattr(creation_runtime, "create_kb_instance", _create)
    monkeypatch.setattr(creation_runtime, "rebuild_provisional_kb", AsyncMock(return_value={"doc-1"}))
    monkeypatch.setattr(creation, "advance_worker_stage", AsyncMock())
    monkeypatch.setattr(creation, "publish_operation", AsyncMock())
    monkeypatch.setattr(creation, "finalize_ready_operation", AsyncMock())
    return operation_id, target_kb_id, kb, create_kwargs


@pytest.mark.parametrize("failure", ["unavailable", "limit", "run_limit"])
async def test_budget_failure_retains_inputs_and_reports_recovery_instead_of_generic_cleanup(
    monkeypatch, tmp_path, failure
) -> None:
    from framework.llm.litellm_service import BudgetEnforcementUnavailable, BudgetLimitReached, RunBudgetReached

    operation_id, _, _, _ = _patch_worker_happy_path(
        monkeypatch, tmp_path, {"name": "Budget QA", "source_type": "file"}
    )
    error = {
        "unavailable": BudgetEnforcementUnavailable("private financial details"),
        "limit": BudgetLimitReached(),
        "run_limit": RunBudgetReached(),
    }[failure]
    monkeypatch.setattr(creation_runtime, "rebuild_provisional_kb", AsyncMock(side_effect=error))
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value={"status": "processing"}))
    monkeypatch.setattr(creation, "fail_operation", AsyncMock())
    monkeypatch.setattr(creation, "compensate_operation", AsyncMock())
    await creation.process_kb_creation_job(operation_id=operation_id, tenant_id="tenant-1", job_id="budget-job")
    category = "budget_unavailable" if failure == "unavailable" else "budget_exceeded"
    assert creation.fail_operation.await_args.kwargs["category"] == category
    assert creation.fail_operation.await_args.kwargs["retain_inputs"] is True
    assert "private financial details" not in creation.SAFE_ERROR_MESSAGES[category]
    creation.compensate_operation.assert_awaited_once()
    creation.publish_operation.assert_not_awaited()


async def test_worker_generates_description_for_published_kb_from_original_filenames(monkeypatch, tmp_path) -> None:
    settings = {
        "name": "Enterprise KB",
        "description": "",
        "source_type": "file",
        "vector_db_type": "pgvector",
        "enable_llm_enrichment": True,
    }
    operation_id, target_kb_id, kb, create_kwargs = _patch_worker_happy_path(monkeypatch, tmp_path, settings)
    llm_service = _FakeLLMService(content="Canned enterprise KB description.")
    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", llm_service)
    update_description = AsyncMock()
    invalidations: list[str] = []
    monkeypatch.setattr("framework.knowledge.kb_persistence.update_kb_description", update_description)
    monkeypatch.setattr(
        "framework.prompts.block_registry.invalidate_tenant_prompt_block_cache",
        lambda tenant_id: invalidations.append(tenant_id),
    )

    await creation.process_kb_creation_job(job_id="job-desc", operation_id=operation_id, tenant_id="tenant-1")

    assert "enable_llm_enrichment" not in create_kwargs
    assert create_kwargs["kb_id"] == str(target_kb_id)
    assert create_kwargs["owner_scope"] == ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    assert len(llm_service.calls) == 1
    prompt = llm_service.calls[0]["messages"][0]["content"]
    assert "Quarterly Report.pdf" in prompt
    assert "0000-report.pdf" not in prompt
    assert llm_service.calls[0]["context"].budget_context == tenant_budget_context("tenant-1")
    update_description.assert_awaited_once_with(str(target_kb_id), "Canned enterprise KB description.")
    assert kb.description == "Canned enterprise KB description."
    assert invalidations == ["tenant-1"]
    creation.finalize_ready_operation.assert_awaited_once_with(operation_id, "tenant-1")
    job_store.mark_completed.assert_awaited_once()
    job_store.mark_failed.assert_not_awaited()


async def test_description_generation_ignores_empty_llm_choices(monkeypatch) -> None:
    class EmptyChoicesLLM:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(choices=[])

    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", EmptyChoicesLLM())
    update_description = AsyncMock()
    monkeypatch.setattr("framework.knowledge.kb_persistence.update_kb_description", update_description)

    await creation_runtime.generate_and_persist_kb_description(
        _KB(),
        file_names=["report.pdf"],
        tenant_id="tenant-1",
    )

    update_description.assert_not_awaited()


@pytest.mark.parametrize(
    "settings_overrides",
    [
        {"description": "User supplied description.", "enable_llm_enrichment": True},
        {"description": "", "enable_llm_enrichment": False},
    ],
)
async def test_worker_skips_description_generation_when_supplied_or_disabled(
    monkeypatch, tmp_path, settings_overrides
) -> None:
    settings = {"name": "Enterprise KB", "source_type": "file", "vector_db_type": "pgvector", **settings_overrides}
    operation_id, _target_kb_id, _kb, create_kwargs = _patch_worker_happy_path(monkeypatch, tmp_path, settings)
    llm_service = _FakeLLMService(content="Never used.")
    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", llm_service)
    update_description = AsyncMock()
    monkeypatch.setattr("framework.knowledge.kb_persistence.update_kb_description", update_description)

    await creation.process_kb_creation_job(job_id="job-no-desc", operation_id=operation_id, tenant_id="tenant-1")

    assert "enable_llm_enrichment" not in create_kwargs
    assert llm_service.calls == []
    update_description.assert_not_awaited()
    creation.finalize_ready_operation.assert_awaited_once_with(operation_id, "tenant-1")
    job_store.mark_completed.assert_awaited_once()


async def test_worker_description_failure_does_not_fail_operation(monkeypatch, tmp_path) -> None:
    settings = {
        "name": "Enterprise KB",
        "description": "",
        "source_type": "file",
        "vector_db_type": "pgvector",
        "enable_llm_enrichment": True,
    }
    operation_id, _target_kb_id, _kb, create_kwargs = _patch_worker_happy_path(monkeypatch, tmp_path, settings)
    llm_service = _FakeLLMService(exc=RuntimeError("llm unavailable"))
    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", llm_service)
    update_description = AsyncMock()
    monkeypatch.setattr("framework.knowledge.kb_persistence.update_kb_description", update_description)

    await creation.process_kb_creation_job(job_id="job-desc-fail", operation_id=operation_id, tenant_id="tenant-1")

    assert "enable_llm_enrichment" not in create_kwargs
    assert len(llm_service.calls) == 1
    update_description.assert_not_awaited()
    creation.finalize_ready_operation.assert_awaited_once_with(operation_id, "tenant-1")
    job_store.mark_completed.assert_awaited_once()
    job_store.mark_failed.assert_not_awaited()


async def test_stale_worker_does_not_compensate_replaced_attempt(monkeypatch) -> None:
    operation_id = str(uuid.uuid4())
    operation = SimpleNamespace(
        id=uuid.UUID(operation_id),
        target_kb_id=uuid.uuid4(),
        settings={},
        runtime_context={
            "budget_context": tenant_budget_context("tenant-1").model_dump(
                mode="json", by_alias=True, exclude_none=True
            ),
            "runtime_scope_snapshot": None,
        },
    )
    fail_operation = AsyncMock(side_effect=creation.CreationConflictError("Creation worker lease was replaced"))
    compensate_operation = AsyncMock()
    tenant_contexts: list[str] = []

    monkeypatch.setattr(creation, "set_current_tenant", tenant_contexts.append)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        creation,
        "get_operation",
        AsyncMock(side_effect=[{"status": "queued"}, {"status": "processing"}]),
    )
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(return_value=({"attempt": {"id": str(uuid.uuid4())}}, {})),
    )
    monkeypatch.setattr(creation, "operation_execution_context", AsyncMock(return_value=(operation, [])))
    monkeypatch.setattr(creation, "fail_operation", fail_operation)
    monkeypatch.setattr(creation, "compensate_operation", compensate_operation)

    await creation.process_kb_creation_job(job_id="job-stale", operation_id=operation_id, tenant_id="tenant-1")

    assert tenant_contexts == ["tenant-1"]
    assert fail_operation.await_args.kwargs["expected_lease_token"].startswith("job-stale:")
    compensate_operation.assert_not_awaited()
    job_store.mark_failed.assert_awaited_once()


async def test_prelease_cancel_compensates_without_claiming_lease_ownership(monkeypatch) -> None:
    operation_id = str(uuid.uuid4())
    compensate_operation = AsyncMock(return_value={"status": "failed_clean"})

    monkeypatch.setattr(creation, "set_current_tenant", lambda _tenant_id: None)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        creation,
        "get_operation",
        AsyncMock(
            side_effect=[
                {"status": "queued", "terminal_intent": None},
                {"status": "cleanup_pending", "terminal_intent": "cancelled"},
            ]
        ),
    )
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(side_effect=creation.CreationConflictError("Creation was cancelled")),
    )
    monkeypatch.setattr(creation, "fail_operation", AsyncMock())
    monkeypatch.setattr(creation, "compensate_operation", compensate_operation)

    await creation.process_kb_creation_job(job_id="job-cancelled", operation_id=operation_id, tenant_id="tenant-1")

    creation.fail_operation.assert_not_awaited()
    compensate_operation.assert_awaited_once_with(operation_id, "tenant-1")
    job_store.mark_failed.assert_awaited_once()


async def test_prelease_conflict_with_active_worker_does_not_mutate_attempt(monkeypatch) -> None:
    operation_id = str(uuid.uuid4())

    monkeypatch.setattr(creation, "set_current_tenant", lambda _tenant_id: None)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        creation,
        "get_operation",
        AsyncMock(
            side_effect=[
                {"status": "queued", "terminal_intent": None},
                {"status": "processing", "terminal_intent": None},
            ]
        ),
    )
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(side_effect=creation.CreationConflictError("Creation attempt is not queued")),
    )
    monkeypatch.setattr(creation, "fail_operation", AsyncMock())
    monkeypatch.setattr(creation, "compensate_operation", AsyncMock())

    await creation.process_kb_creation_job(job_id="job-duplicate", operation_id=operation_id, tenant_id="tenant-1")

    creation.fail_operation.assert_not_awaited()
    creation.compensate_operation.assert_not_awaited()
    job_store.mark_failed.assert_awaited_once()


async def test_rebuild_provisional_kb_persists_completed_outcome_without_publishing() -> None:
    kb = SimpleNamespace(
        name="Recovered KB",
        source_type="file",
        id="kb-1",
        save_to_database=AsyncMock(),
        initialize=AsyncMock(),
        build_or_load=AsyncMock(return_value={"document-1"}),
    )

    indexed = await creation_runtime.rebuild_provisional_kb(kb)

    kb.initialize.assert_awaited_once_with(load_source=False)
    kb.build_or_load.assert_awaited_once_with(
        force_rebuild=True, allow_partial_website_crawl=False, creation_ownership=None
    )
    kb.save_to_database.assert_awaited_once_with(is_active=False, creation_ownership=None)
    assert indexed == {"document-1"}


async def test_rebuild_provisional_kb_rejects_an_empty_rebuilt_index() -> None:
    kb = SimpleNamespace(
        name="Recovered KB",
        source_type="file",
        id="kb-1",
        save_to_database=AsyncMock(),
        initialize=AsyncMock(),
        build_or_load=AsyncMock(return_value=set()),
    )

    with pytest.raises(ValueError, match="empty_source"):
        await creation_runtime.rebuild_provisional_kb(kb)

    kb.save_to_database.assert_not_awaited()


async def test_process_and_index_kb_persists_then_reports_indexed_documents() -> None:
    """``process_and_index_kb`` saves first, then returns exactly what ``initialize`` indexed."""
    calls: list[tuple[str, bool | None, str | None]] = []

    async def _save_to_database(*, is_active: bool, processing_status: str) -> None:
        calls.append(("save_to_database", is_active, processing_status))

    async def _initialize() -> set[str]:
        calls.append(("initialize", None, None))
        return {"doc-parsed.txt"}

    kb = SimpleNamespace(
        name="Partial Index KB",
        id="kb-1",
        save_to_database=_save_to_database,
        initialize=_initialize,
    )

    indexed = await creation_runtime.process_and_index_kb(kb)

    assert calls == [
        ("save_to_database", False, "processing"),
        ("initialize", None, None),
        ("save_to_database", True, "ready"),
    ]
    assert indexed == {"doc-parsed.txt"}


@pytest.mark.parametrize("failure", [None, ConnectionError("embedding provider unavailable")])
async def test_process_and_index_kb_never_publishes_an_empty_or_failed_index(failure) -> None:
    kb = SimpleNamespace(
        name="Unreadable sources",
        id="550e8400-e29b-41d4-a716-446655440000",
        save_to_database=AsyncMock(),
        initialize=AsyncMock(side_effect=failure, return_value=set()),
    )

    with pytest.raises(ConnectionError if failure else ValueError):
        await creation_runtime.process_and_index_kb(kb)

    kb.save_to_database.assert_awaited_once_with(is_active=False, processing_status="processing")


async def test_strict_runtime_registration_propagates_failures(monkeypatch) -> None:
    kb = SimpleNamespace(name="Published KB", id="kb-1")
    monkeypatch.setattr(
        creation_runtime.kb_registry,
        "register",
        AsyncMock(side_effect=RuntimeError("registry unavailable")),
    )

    with pytest.raises(RuntimeError, match="registry unavailable"):
        await creation_runtime.register_kb_in_registry(kb, strict=True)


async def test_heartbeat_renews_lease_during_long_work(monkeypatch) -> None:
    renew = AsyncMock()
    ownership = make_batch_job_ownership("job-1")
    refresh = AsyncMock(return_value=ownership)
    monkeypatch.setattr(creation, "renew_operation_lease", renew)
    monkeypatch.setattr(job_store, "refresh_processing_lease", refresh)
    monkeypatch.setattr(creation, "KB_CREATION_STALE_SECONDS", 0.03)

    async def slow_work() -> str:
        await asyncio.sleep(0.035)
        return "done"

    result = await creation._run_with_lease_heartbeat(slow_work(), "operation-1", "tenant-1", "lease-1", ownership)

    assert result == "done"
    assert renew.await_count >= 1
    assert refresh.await_count >= 1


async def test_heartbeat_wrapper_cancels_child_work_when_worker_is_cancelled(monkeypatch) -> None:
    ownership = make_batch_job_ownership("job-1")
    monkeypatch.setattr(creation, "renew_operation_lease", AsyncMock())
    monkeypatch.setattr(job_store, "refresh_processing_lease", AsyncMock(return_value=ownership))
    work_started = asyncio.Event()
    work_cancelled = asyncio.Event()

    async def slow_work() -> None:
        work_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            work_cancelled.set()

    task = asyncio.create_task(
        creation._run_with_lease_heartbeat(slow_work(), "operation-1", "tenant-1", "lease-1", ownership)
    )
    await work_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert work_cancelled.is_set()


async def test_legacy_worker_fails_before_rebuild_without_budget_context(monkeypatch, tmp_path) -> None:
    operation_id = str(uuid.uuid4())
    source = tmp_path / "legacy.txt"
    source.write_text("legacy queued source")
    operation = SimpleNamespace(
        runtime_context={},
        settings={"source_type": "url", "description": ""},
        target_kb_id=uuid.uuid4(),
        owner_protocol_version=1,
        owner_provider="fabrikam",
        owner_scope_type="hq",
        owner_scope_id="hq-1",
    )
    manifest = SimpleNamespace(
        object_key=str(source),
        checksum_sha256=creation.hashlib.sha256(source.read_bytes()).hexdigest(),
        source_definition={},
        media_type="text/plain",
    )
    ownership = make_batch_job_ownership("job-legacy")
    monkeypatch.setattr(creation, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(creation, "strict_knowledge_base_creation_enabled", lambda: False)
    monkeypatch.setattr(job_store, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(job_store, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(job_store, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value={"status": "processing"}))
    monkeypatch.setattr(
        creation,
        "lease_operation",
        AsyncMock(return_value=({"attempt": {"id": str(uuid.uuid4())}}, operation.settings)),
    )
    monkeypatch.setattr(creation, "operation_execution_context", AsyncMock(return_value=(operation, [manifest])))
    fail_operation = AsyncMock()
    compensate_operation = AsyncMock()
    monkeypatch.setattr(creation, "fail_operation", fail_operation)
    monkeypatch.setattr(creation, "compensate_operation", compensate_operation)
    create_kb = MagicMock(side_effect=AssertionError("legacy job reached KB creation"))
    monkeypatch.setattr(creation_runtime, "create_kb_instance", create_kb)

    await creation.process_kb_creation_job(job_id="job-legacy", operation_id=operation_id, tenant_id="tenant-1")

    create_kb.assert_not_called()
    fail_operation.assert_awaited_once()
    compensate_operation.assert_awaited_once()
    job_store.mark_failed.assert_awaited_once()
