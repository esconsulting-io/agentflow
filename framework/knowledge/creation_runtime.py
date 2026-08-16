"""Runtime helpers shared by synchronous and durable KB creation flows."""

from pathlib import Path
from typing import Any

from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.s3_service import get_s3_service

logger = get_logger()


async def generate_and_persist_kb_description(kb: KnowledgeBase, *, file_names: list[str], tenant_id: str) -> None:
    """Generate a KB description from its source file names and patch the KB row.

    Raises on LLM/persistence failure — each caller owns its own best-effort
    boundary (fire_and_forget for the inline flow, the durable worker's
    post-publish guard for the operations flow).
    """
    from config.settings import DEFAULT_ENRICHMENT_LLM_MODEL, DEFAULT_ENRICHMENT_LLM_TEMPERATURE
    from framework.knowledge.kb_persistence import update_kb_description
    from framework.llm.litellm_service import LiteLLMService
    from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
    from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    file_list_preview = "\n".join(f"- {Path(name).name}" for name in file_names[:20])
    prompt = (
        "You are summarizing a knowledge base composed of uploaded documents.\n"
        "Write a concise 2-4 sentence description suitable for end-users.\n"
        "Focus on what kinds of information the KB contains.\n\n"
        f"Files (sample):\n{file_list_preview}\n\n"
        "Return only the description."
    )
    completion = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=DEFAULT_ENRICHMENT_LLM_MODEL,
        temperature=DEFAULT_ENRICHMENT_LLM_TEMPERATURE,
        stream=False,
        tenant_id=tenant_id,
        context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME),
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


async def rebuild_provisional_kb(kb: KnowledgeBase) -> set[str]:
    """Build a provisional KB from source without accepting cached chunks."""
    await kb.initialize(load_source=False)
    indexed_documents = await kb.build_or_load(force_rebuild=True)
    if not indexed_documents:
        raise ValueError("empty_source")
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
    **kwargs: Any,
) -> KnowledgeBase:
    """Build an unpersisted knowledge base from validated creation settings."""
    return KnowledgeBase(
        name=name,
        description=description,
        source_paths=source_paths,
        is_public=is_public,
        created_by_user_id=created_by_user_id,
        tenant=tenant,
        tags=tags_list,
        group=group,
        icon=icon or "circle_stack",
        icon_color=icon_color or "blue",
        icon_variant="outline",
        animation_type=animation_type or "none",
        source_type=source_type,
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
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


async def process_and_index_kb(
    kb: KnowledgeBase,
    saved_files: list[str],
    vector_db_type: str,
    tenant: str,
    *,
    force_rebuild: bool = False,
    persist_metadata: bool = True,
) -> dict[str, Any]:
    """Upload source files, persist the KB, and build its initial index."""
    if vector_db_type != "pgvector" or not saved_files:
        logger.warning("Non-PGVector processing not fully implemented in new flow")
        return {"files_uploaded": 0, "status": "completed"}

    s3_service = get_s3_service(tenant)
    logger.info(f"Uploading {len(saved_files)} files to S3 for KB '{kb.name}'")

    files_uploaded = 0
    for file_path in saved_files:
        filename = Path(file_path).name
        try:
            s3_key, _etag = await s3_service.upload_kb_file(
                kb_id=kb.id,
                local_file_path=file_path,
                original_filename=filename,
            )
            files_uploaded += 1
            logger.info(f"Uploaded {filename} → {s3_key}")
        except OSError as e:
            logger.error(f"Failed to upload {file_path} to S3: {e}", exc_info=True)

    if persist_metadata:
        await kb.save_to_database()
        logger.info(f"Saved KB '{kb.name}' metadata to database")
    if force_rebuild:
        await rebuild_provisional_kb(kb)
    else:
        await kb.initialize()
    logger.info(f"KB '{kb.name}' initialized and indexed from source_paths")
    logger.info(f"PGVector KB '{kb.name}' indexed with {len(saved_files)} files")

    return {"files_uploaded": files_uploaded, "status": "completed"}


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
