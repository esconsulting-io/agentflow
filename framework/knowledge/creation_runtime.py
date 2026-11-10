"""Runtime helpers shared by synchronous and durable KB creation flows."""

import hashlib
import mimetypes
from pathlib import Path
from typing import Any
import uuid

from framework.budget.context import BudgetContext
from framework.knowledge import kb_registry
from framework.knowledge.creation_ownership import CreationWorkerOwnership
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceProcessingFailure,
    admit_initial_source_files,
    begin_source_processing,
    fail_source_processing,
    verify_local_source_file,
)
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()


async def generate_and_persist_kb_description(
    kb: KnowledgeBase,
    *,
    file_names: list[str],
    tenant_id: str,
    budget_context: BudgetContext | None = None,
) -> None:
    """Generate a KB description from its source file names and patch the KB row.

    Raises on LLM/persistence failure — each caller owns its own best-effort
    boundary (fire_and_forget for the inline flow, the durable worker's
    post-publish guard for the operations flow).
    """
    from framework.knowledge.kb_persistence import update_kb_description
    from framework.llm.litellm_service import LiteLLMService
    from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
    from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
    from framework.services.tenant_llm_service import resolve_tenant_model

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


async def rebuild_provisional_kb(
    kb: KnowledgeBase,
    *,
    file_sources: dict[str, SourceFileInput] | None = None,
    creation_ownership: CreationWorkerOwnership | None = None,
) -> set[str]:
    """Build a provisional KB from source without accepting cached chunks."""
    if file_sources is not None and not kb._db_backed:
        raise ValueError("Managed creation requires a persisted provisional knowledge base")
    await kb.initialize(load_source=False)
    if file_sources is None:
        indexed_documents = await kb.build_or_load(
            force_rebuild=True,
            allow_partial_website_crawl=kb.source_type == "website",
            creation_ownership=creation_ownership,
        )
    else:
        from framework.services.s3_service import get_s3_service

        versions = await admit_initial_source_files(
            kb_id=uuid.UUID(kb.id),
            sources=list(file_sources.values()),
            processing_fingerprint=build_kb_cache_fingerprint(kb),
            creation_ownership=creation_ownership,
        )
        records = await begin_source_processing(
            kb_id=uuid.UUID(kb.id),
            versions=versions,
            processing_fingerprint=build_kb_cache_fingerprint(kb),
            creation_ownership=creation_ownership,
        )
        by_id = {record.document_id: record for record in records}
        pending = {
            path: by_id[source.document_id]
            for path, source in file_sources.items()
            if by_id[source.document_id].state == "processing"
        }
        try:
            for path, record in pending.items():
                verify_local_source_file(path, record)
            storage = get_s3_service(kb._storage_tenant())
            for path, record in pending.items():
                uploaded_key = await storage.upload_kb_file(
                    kb_id=kb.id, local_file_path=path, original_filename=record.original_filename
                )
                if uploaded_key != record.object_key:
                    raise ValueError("Source storage returned a different object identity")
            indexed_documents = {record.document_id for record in records if record.state == "indexed"}
            if pending:
                indexed_documents |= await kb.build_or_load(
                    force_rebuild=True, managed_sources=pending, creation_ownership=creation_ownership
                )
        except Exception:
            await fail_source_processing(
                kb_id=uuid.UUID(kb.id),
                creation_ownership=creation_ownership,
                failures=[
                    SourceProcessingFailure(
                        document_id=record.document_id,
                        generation=record.generation,
                        error_message="File processing could not finish. Retry processing.",
                    )
                    for record in pending.values()
                ],
            )
            raise
    if not indexed_documents:
        raise ValueError("empty_source")
    if file_sources is None:
        await kb.save_to_database(is_active=False, creation_ownership=creation_ownership)
    return indexed_documents


def create_kb_instance(
    name: str,
    description: str,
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
    vector_db_type: str,
    kb_meta: dict[str, Any] | None,
    chunk_context_model: str | None,
    enrichment_schema: Any | None,
    multi_vector_fields: list[str] | None,
    reranker_model: str | None,
    default_title_alpha: float | None,
    default_field_alphas_map: dict[str, float] | None,
    is_public: bool = False,
    created_by_user_id: str | None = None,
    tenant: str | None = None,
    embedding_model: str | None = None,
    kb_id: str | None = None,
    **kwargs: Any,
) -> KnowledgeBase:
    """Build an unpersisted knowledge base from validated creation settings."""
    kb = KnowledgeBase(
        name=name,
        description=description,
        source_paths=source_paths,
        is_public=is_public,
        created_by_user_id=created_by_user_id,
        tenant=tenant,
        tags=tags_list,
        group=group,
        icon=icon or "database",
        icon_color=icon_color or "blue",
        icon_variant="outline",
        animation_type=animation_type or "none",
        source_type=source_type,
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
        embedding_model=embedding_model,
        vector_db_type=vector_db_type or "pgvector",
        kb_metadata=kb_meta,
        chunk_context_model=chunk_context_model,
        enrichment_schema=enrichment_schema,
        contextual_mode="field",
        multi_vector_fields=multi_vector_fields,
        default_title_alpha=default_title_alpha,
        default_field_alphas=default_field_alphas_map,
        reranker_model=reranker_model,
        **kwargs,
    )
    if kb_id is not None:
        canonical_kb_id = str(uuid.UUID(kb_id))
        if canonical_kb_id != kb_id:
            raise ValueError("Knowledge-base ID must be a canonical UUID")
        kb._id = canonical_kb_id
    return kb


async def process_and_index_kb(
    kb: KnowledgeBase,
    *,
    original_filenames: list[str] | None = None,
) -> set[str]:
    """Persist the KB, build its initial index, and return indexed document IDs."""
    file_sources = None
    if original_filenames is not None:
        file_sources = {
            path: prepare_creation_source(
                kb_id=kb.id,
                source_path=path,
                original_filename=filename,
                media_type=mimetypes.guess_type(filename)[0],
            )
            for path, filename in zip(kb.source_paths, original_filenames, strict=True)
        }
        kb.source_paths = []
    await kb.save_to_database(is_active=False, processing_status="processing")
    indexed_documents = (
        await rebuild_provisional_kb(kb, file_sources=file_sources)
        if file_sources is not None
        else await kb.initialize()
    )
    if not indexed_documents:
        raise ValueError("empty_source")
    # Completed extraction outcomes must survive the connection-only reload
    # used by search, including files which produced no readable content.
    await kb.save_to_database(is_active=True, processing_status="ready")
    logger.info(f"KB '{kb.name}' indexed {len(indexed_documents)} source files")
    return indexed_documents


def prepare_creation_source(
    *, kb_id: str, source_path: str, original_filename: str | None, media_type: str | None
) -> SourceFileInput:
    """Bind a staged original to its exact retained object and byte identity."""
    from framework.knowledge.knowledge_base import _document_id_for_source_identity
    from framework.services.s3_service import build_s3_key

    path = Path(source_path)
    object_key = build_s3_key("knowledge_bases", kb_id, path.name)
    with path.open("rb") as source_file:
        checksum = hashlib.file_digest(source_file, "sha256").hexdigest()
    return SourceFileInput(
        document_id=_document_id_for_source_identity(object_key),
        object_key=object_key,
        source_file=object_key,
        original_filename=original_filename,
        media_type=media_type,
        size_bytes=path.stat().st_size,
        checksum_sha256=checksum,
    )


async def assign_kb_to_main_agent(kb_id: str) -> None:
    """Assign a newly created KB to the active system MainAgent."""
    from sqlalchemy import text

    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        main_agent_id = await session.scalar(
            text(
                "SELECT id FROM agents WHERE name = 'MainAgent' AND is_system_agent = true AND is_active = true LIMIT 1"
            )
        )
        if not main_agent_id:
            logger.warning("MainAgent not found in database, skipping KB assignment")
            return

    await db.assign_knowledge_base(main_agent_id, kb_id)
    logger.info(f"Assigned KB {kb_id} to MainAgent ({main_agent_id})")


async def register_kb_in_registry(kb: KnowledgeBase, *, strict: bool = False) -> None:
    """Register a ready KB in the tenant-scoped in-process registry."""
    try:
        await kb_registry.register(kb, auto_initialize=False)
        logger.info(f"Registered KB '{kb.name}' (ID: {kb.id}) in registry")
    except (RuntimeError, OSError) as e:
        logger.warning(f"Failed to register KB in registry: {e}")
        if strict:
            raise
