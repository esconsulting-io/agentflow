"""Tenant pre-warm for knowledge-base search.

The first ``retrieval`` call in a process otherwise pays three one-time costs:
importing the OpenAI SDK's resource modules (LiteLLM's embedding client reaches
them lazily on its first request), loading each KB's search runtime (the
registry entry, the pgvector connection, the tenant embedding-model resolution
and the search orchestrator), and resolving the provider credentials of the
shared query embedder. All three are done here, at tenant pre-warm, for the KBs
assigned to active agents. No provider request is made.
"""

from __future__ import annotations

import asyncio
import importlib
import time

import sqlalchemy as sa

from framework.database.migration_models import Agent, AgentKnowledgeBases, KnowledgeBaseModel
from framework.knowledge.kb_lookup import resolve_knowledge_base_records
from framework.knowledge.search_config import get_performance_constant
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def prewarm_knowledge_base_search() -> None:
    """Warm the embedding client and the runtimes of the tenant's agent-assigned KBs, within a bounded budget.

    At most ``kb_prewarm_limit`` KBs (most recently updated first) are loaded, and
    the whole pre-warm stops after ``kb_prewarm_timeout`` seconds; anything not
    warmed then loads lazily on its first search, exactly as without pre-warm.
    A tenant with no assigned KBs is left untouched.

    Pre-warm is only an optimisation, so it never fails tenant startup: any
    error is logged and the affected KBs load on their first search instead.
    """
    try:
        await _prewarm_knowledge_base_search()
    except Exception as exc:  # noqa: BLE001 - pre-warm is an optimisation and must not fail startup
        logger.warning(
            "Knowledge-base search pre-warm failed; knowledge bases load on first search",
            event="kb_prewarm.failed",
            data={"error_type": type(exc).__name__},
        )


async def _prewarm_knowledge_base_search() -> None:
    from framework.database.connection import get_current_tenant, get_database
    from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials

    started = time.monotonic()
    limit = int(get_performance_constant("kb_prewarm_limit", 20))
    timeout = get_performance_constant("kb_prewarm_timeout", 10.0)
    records: list[KnowledgeBaseModel] = []
    try:
        async with asyncio.timeout(timeout):
            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.select(KnowledgeBaseModel)
                    .where(
                        KnowledgeBaseModel.is_active.is_(True),
                        KnowledgeBaseModel.available.is_(True),
                        sa.exists().where(
                            AgentKnowledgeBases.knowledge_base_id == KnowledgeBaseModel.id,
                            AgentKnowledgeBases.is_active.is_(True),
                            Agent.id == AgentKnowledgeBases.agent_id,
                            Agent.is_active.is_(True),
                        ),
                    )
                    .order_by(KnowledgeBaseModel.updated_at.desc(), KnowledgeBaseModel.id)
                    .limit(limit)
                )
                records = list(result.scalars().all())
            if not records:
                return
            await asyncio.to_thread(importlib.import_module, "openai.resources")
            knowledge_bases, failures = await resolve_knowledge_base_records(records)
            tenant = get_current_tenant()
            for model in sorted({kb._current_embedding_model() for kb in knowledge_bases}):
                await resolve_tenant_litellm_credentials(tenant, model)
    except TimeoutError:
        logger.warning(
            f"Knowledge-base search pre-warm stopped after {timeout}s; the rest loads on first search",
            event="kb_prewarm.timeout",
            data={"kb_count": len(records), "timeout_seconds": timeout},
        )
        return
    for failure in failures:
        logger.warning(
            f"Knowledge-base pre-warm could not load KB {failure.kb_id} ({failure.kb_name}): {failure.message}",
            event="kb_prewarm.load_failed",
            data={"kb_id": failure.kb_id, "error_type": failure.error_type},
        )
    logger.info(
        f"Pre-warmed search for {len(knowledge_bases)} knowledge bases",
        event="kb_prewarm.completed",
        data={
            "kb_count": len(knowledge_bases),
            "failed_count": len(failures),
            "ms": round((time.monotonic() - started) * 1000, 2),
        },
    )
