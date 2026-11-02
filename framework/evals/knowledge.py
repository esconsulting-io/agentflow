"""Trusted, generation-bound KB sources; ordinary reads retain the public namespace."""

import asyncio

from framework.evals.attempt import verify_eval_attempt
from framework.evals.context import active_eval_attempt
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentError,
    EvalEnvironmentKnowledgeSource,
    eval_environment_registry,
)


def knowledge_cache_namespace() -> str | None:
    binding = active_eval_attempt()
    if binding is None:
        return None
    contribution = eval_environment_registry.require(binding.request.eval_environment)
    if contribution.resolve_knowledge_source is None:
        return None
    return f"{binding.request.eval_environment}:{binding.resources.lease_id}:{binding.resources.generation}"


def knowledge_base_is_selected(kb_id: str) -> bool:
    binding = active_eval_attempt()
    if binding is None or knowledge_cache_namespace() is None:
        return True
    return binding.resources.knowledge_base_ids is not None and kb_id in binding.resources.knowledge_base_ids


async def resolve_knowledge_source(kb_id: str) -> EvalEnvironmentKnowledgeSource | None:
    binding = active_eval_attempt()
    if binding is None:
        return None
    resolver = eval_environment_registry.require(binding.request.eval_environment).resolve_knowledge_source
    if resolver is None:
        return None
    if binding.resources.knowledge_base_ids is None or kb_id not in binding.resources.knowledge_base_ids:
        raise EvalEnvironmentError("knowledge base is outside the bound eval resources")
    await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)
    async with asyncio.timeout(30):
        source = await resolver(binding.request, binding.resources, kb_id)
    if not isinstance(source, EvalEnvironmentKnowledgeSource):
        raise EvalEnvironmentError("eval knowledge resolver must return EvalEnvironmentKnowledgeSource")
    return source


async def knowledge_document_table(kb_id: str) -> str:
    source = await resolve_knowledge_source(kb_id)
    return "kb_documents" if source is None else source.vector_table_name
