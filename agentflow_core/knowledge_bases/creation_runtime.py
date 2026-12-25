"""Knowledge-base creation: the inactive row's settings, its sources, and the one batch job that builds it.

Files build on ``kb_reindex``; a website crawls on ``kb_refresh``.

``framework.knowledge.creation_publication`` owns the job's terminal transaction.
"""

import hashlib
from pathlib import Path
from typing import Any
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.job_store import BatchJobAlreadyExists, create_job_in_session
from agentflow_core.batch.source_jobs import SourceJobSubmission
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.connection import get_current_tenant, tenant_write_scope
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.knowledge.creation_publication import CREATION_JOB_CONFIG_KEY
from agentflow_core.knowledge.kb_config import KnowledgeBaseSettings
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint, update_kb_description
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    admit_initial_source_files_in_session,
    document_id_for_source_identity,
)
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.resource_draft_creation import DraftCreation
from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
from agentflow_core.storage.s3_service import build_s3_key
from agentflow_core.utils.service_registry import ServiceRegistry

logger = get_logger()

KB_DESCRIPTION_MAX_TOKENS = 16384


async def generate_and_persist_kb_description(
    kb: KnowledgeBase,
    *,
    file_names: list[str],
    tenant_id: str,
    budget_context: BudgetContext | None = None,
) -> None:
    """Generate a KB description from its source file names and patch the KB row.

    Raises on LLM/persistence failure; the create route runs it under
    ``fire_and_forget``, which owns the best-effort boundary.
    """

    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    file_list_preview = "\n".join(f"- {Path(name).name}" for name in file_names[:20])
    prompt = (
        "You are summarizing a knowledge base composed of uploaded documents.\n"
        "Write a concise 2-4 sentence description suitable for end-users.\n"
        "Focus on what kinds of information the KB contains.\n\n"
        f"Files (sample):\n{file_list_preview}\n\n"
        "Return only the description."
    )
    resolved = await resolve_tenant_model(tenant_id, None, task="knowledge base description")
    completion = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=resolved.model,
        stream=False,
        max_tokens=KB_DESCRIPTION_MAX_TOKENS,
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(resolved.model),
        tenant_id=tenant_id,
        context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME, budget_context=budget_context),
        _resolved_model=resolved,
    )
    choices = getattr(completion, "choices", None)
    if not choices:
        return
    message = getattr(choices[0], "message", None)
    generated = (getattr(message, "content", None) or "").strip()
    if not generated:
        return

    # Keep the in-memory KB instance in sync with the targeted DB patch;
    # otherwise a later save on that object can write its stale empty
    # description back over the generated one.
    kb.description = generated
    await update_kb_description(kb.id, generated)
    invalidate_tenant_prompt_block_cache(tenant_id)


def create_kb_instance(
    *,
    name: str,
    description: str,
    tenant: str,
    embedding_model: str,
    source_paths: list[str],
    source_type: str,
    tags_list: list[str],
    group: str,
    icon: str | None,
    icon_color: str | None,
    animation_type: str | None,
    chunk_size: int | None,
    overlap_percentage: float,
    chunking_strategy: str | None,
    kb_meta: dict[str, Any] | None,
    chunk_context_model: str | None,
    enrichment_schema: dict[str, Any] | None,
    multi_vector_fields: list[str] | None,
    reranker_model: str | None,
    default_title_alpha: float | None,
    default_field_alphas_map: dict[str, float] | None,
    is_public: bool,
    created_by_user_id: str,
    owner_scope: ScopeRef | None,
    kb_id: str,
    source_config: dict[str, Any],
) -> KnowledgeBase:
    """Build an unpersisted knowledge base from validated creation settings.

    A contextual model indexes the ``context`` field, which is added when the request did not name it. Field
    weights apply to indexed fields only; a weight for a field the request does not index is not stored.
    Each title weight and field weight defaults to the settings default when the request sends none.
    """
    fields = list(multi_vector_fields or [])
    if chunk_context_model and "context" not in fields:
        fields.append("context")
    settings: dict[str, Any] = {
        "source_type": source_type,
        "source_paths": source_paths,
        "chunk_size": chunk_size,
        "overlap_percentage": overlap_percentage,
        "chunking_strategy": chunking_strategy,
        "embedding_model": embedding_model,
        "tags": tags_list,
        "group": group,
        "icon": icon or "database",
        "icon_color": icon_color or "blue",
        "animation_type": animation_type or "none",
        "enrichment_schema": enrichment_schema,
        "contextual_model": chunk_context_model,
        "multi_vector_fields": fields,
        "reranker_model": reranker_model,
        "source_config": source_config,
    }
    if default_title_alpha is not None:
        settings["default_title_alpha"] = default_title_alpha
    if default_field_alphas_map is not None:
        settings["default_field_alphas"] = {
            field: alpha for field, alpha in default_field_alphas_map.items() if field in fields
        }
    return KnowledgeBase(
        name=name,
        description=description,
        tenant=tenant,
        settings=KnowledgeBaseSettings.model_validate(settings),
        is_public=is_public,
        created_by_user_id=created_by_user_id,
        owner_scope=owner_scope,
        kb_metadata=kb_meta,
        kb_id=kb_id,
    )


def prepare_creation_source(
    *, kb_id: str, source_path: str, original_filename: str | None, media_type: str | None
) -> SourceFileInput:
    """Bind a staged original to its exact retained object and byte identity."""

    path = Path(source_path)
    object_key = build_s3_key("knowledge_bases", kb_id, path.name)
    with path.open("rb") as source_file:
        checksum = hashlib.file_digest(source_file, "sha256").hexdigest()
    return SourceFileInput(
        document_id=document_id_for_source_identity(object_key),
        object_key=object_key,
        source_file=object_key,
        original_filename=original_filename,
        media_type=media_type,
        size_bytes=path.stat().st_size,
        checksum_sha256=checksum,
    )


def _creation_job_metadata(
    *, operation: str, kb_id: str, tenant_id: str, budget_context: BudgetContext, **config: Any
) -> JobMetadata:
    if tenant_id != get_current_tenant():
        raise ValueError("Knowledge-base creation tenant differs from the active database tenant")
    return JobMetadata(
        operation=operation,
        config={"kb_id": kb_id, CREATION_JOB_CONFIG_KEY: True, **config},
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )


async def _insert_queued_row(session: AsyncSession, kb: KnowledgeBase, creation_scope: ScopeRef | None) -> None:
    """Insert the inactive KB row (website creation: in the creation-job transaction, so no row exists without its job).

    A KB created under a selected scope is bound to that scope in the same transaction, so it is available where it
    was created whether or not that scope owns it.
    """
    await kb.save_to_database(published=False, processing_status="queued", session=session)
    await session.flush()
    if creation_scope is not None:
        await upsert_scoped_resource_binding_in_session(
            session,
            provider=creation_scope.provider,
            scope_type=creation_scope.scope_type,
            scope_id=creation_scope.scope_id,
            resource_type="knowledge_base",
            resource_id=kb.id,
            binding_action="add",
        )


async def insert_file_creation_row(
    *, kb: KnowledgeBase, creation_scope: ScopeRef | None, session: AsyncSession | None = None
) -> None:
    """Commit the inactive, queued KB row before its originals are uploaded.

    Every KB storage write is fenced on the live row (``begin_kb_storage_write`` refuses a KB without one), so the
    row must exist before ``upload_kb_file``; ``submit_file_creation_job`` then admits the stored originals and
    queues the job. If the upload or submission fails, the route deletes the row with the rest of the KB's resources.
    """
    async with tenant_write_scope(session) as scoped:
        await _insert_queued_row(scoped, kb, creation_scope)


async def submit_file_creation_job(
    *,
    kb: KnowledgeBase,
    sources: list[SourceFileInput],
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    draft_creation: DraftCreation | None = None,
    session: AsyncSession | None = None,
) -> SourceJobSubmission:
    """Admit the stored originals of a KB inserted by ``insert_file_creation_row`` and queue its ``kb_reindex`` job.

    The job builds the whole snapshot through the same retained-source build as a rebuild, so title, context and
    multi-vector field embeddings are produced and the index publishes atomically.
    """
    job_id = str(uuid.uuid4())
    async with tenant_write_scope(session) as scoped:
        if draft_creation is not None:
            await draft_creation.lock(scoped)
        versions = await admit_initial_source_files_in_session(
            scoped,
            kb_id=uuid.UUID(kb.id),
            sources=sources,
            processing_fingerprint=build_kb_cache_fingerprint(kb),
        )
        metadata = _creation_job_metadata(
            operation="kb_reindex",
            kb_id=kb.id,
            tenant_id=tenant_id,
            budget_context=budget_context,
            source_versions=[version.model_dump(mode="json") for version in versions],
        )
        existing = await create_job_in_session(
            scoped, job_id=job_id, user_id=user_id, items=[{"kb_id": kb.id}], metadata=metadata
        )
        if existing is not None:
            raise BatchJobAlreadyExists("Knowledge-base creation job identity is already in use")
        if draft_creation is not None:
            await draft_creation.finish(scoped, kb.id, job_id=job_id)
    return SourceJobSubmission(job_id=job_id, versions=tuple(versions))


async def submit_website_creation_job(
    *,
    kb: KnowledgeBase,
    user_id: str,
    tenant_id: str,
    budget_context: BudgetContext,
    creation_scope: ScopeRef | None,
    draft_creation: DraftCreation | None = None,
    session: AsyncSession | None = None,
) -> str:
    """Insert the inactive website KB and queue the ``kb_refresh`` job that crawls it, in one transaction."""
    metadata = _creation_job_metadata(
        operation="kb_refresh", kb_id=kb.id, tenant_id=tenant_id, budget_context=budget_context
    )
    job_id = str(uuid.uuid4())
    async with tenant_write_scope(session) as scoped:
        if draft_creation is not None:
            await draft_creation.lock(scoped)
        await _insert_queued_row(scoped, kb, creation_scope)
        existing = await create_job_in_session(
            scoped, job_id=job_id, user_id=user_id, items=[{"kb_id": kb.id}], metadata=metadata
        )
        if existing is not None:
            raise BatchJobAlreadyExists("Knowledge-base creation job identity is already in use")
        if draft_creation is not None:
            await draft_creation.finish(scoped, kb.id, job_id=job_id)
    return job_id
