"""Which knowledge bases an agent run may read, and which of their documents.

A KB is readable by a run when it is active and available, assigned to the agent (or named by the run-scoped
allowlist for a context-less caller), readable by the calling principal under the owner/public/admin policy, inside
the execution projection's owner ceiling and KB bindings, and enabled by the runtime resource decisions.
``retrieval``, ``read_kb_document``, ``view_file``, mention resolution and delegated retrieval all ask here.
"""

from __future__ import annotations

from collections.abc import Sequence
import uuid

from agentflow_core.context.tool_context import (
    get_auth_principal,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_user_id,
)
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.scoped_runtime import runtime_managed_file_is_enabled, runtime_resource_is_enabled
from agentflow_core.knowledge.access_policy import can_read_knowledge_base
from agentflow_core.knowledge.kb_document_lookup import lookup_kb_document_reference
from agentflow_core.knowledge.kb_lookup import list_agent_knowledge_base_records
from agentflow_core.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from agentflow_core.knowledge.runtime_scope import runtime_principal_can_read_knowledge_base
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.knowledge_scope import owner_scope_from_columns

logger = get_logger()

KB_DOCUMENT_NOT_FOUND_MESSAGE = (
    "KB document not found. Pass the source of a retrieval passage unchanged; never build a kb:// URI from a "
    "filename or slug."
)


def _principal_can_read(record: KnowledgeBaseModel) -> bool:
    principal = get_auth_principal()
    return (
        can_read_knowledge_base(record, user_id=get_user_id(), is_tenant_admin=get_is_tenant_admin())
        and runtime_principal_can_read_knowledge_base(
            principal,
            str(record.id),
            owner_scope_from_columns(record.owner_provider, record.owner_scope_type, record.owner_scope_id),
        )
        and runtime_resource_is_enabled(
            principal,
            resource_type="knowledge_base",
            resource_name=str(record.name),
            resource_id=str(record.id),
        )
    )


def _canonical_kb_ids(values: Sequence[str]) -> list[str]:
    """Canonical UUID strings of ``values``; an entry that is not a UUID names no KB."""
    canonical: list[str] = []
    for value in values:
        try:
            canonical.append(str(uuid.UUID(value)))
        except ValueError:
            continue
    return canonical


async def readable_run_knowledge_bases(
    kb_ids: Sequence[str] | None, *, agent_id: str | None
) -> list[KnowledgeBaseModel]:
    """The KB rows this run may read, narrowed to ``kb_ids`` when given, in one metadata query ordered by id.

    An agent run reads the agent's active assignments; a run without an agent must name its KBs through the
    run-scoped allowlist or ``kb_ids``. The run-scoped allowlist, when bound, narrows either. Inside an eval
    attempt, only the KBs bound to the attempt are readable.
    """
    scoped_ids = get_knowledge_bases()
    candidate_ids = _canonical_kb_ids(scoped_ids) if scoped_ids is not None else None
    if kb_ids is not None:
        requested = _canonical_kb_ids(kb_ids)
        candidate_ids = requested if candidate_ids is None else [kb_id for kb_id in requested if kb_id in candidate_ids]
    records = await list_agent_knowledge_base_records(agent_id=agent_id, kb_ids=candidate_ids)
    return [record for record in records if _principal_can_read(record)]


async def require_readable_kb_document(
    kb_id: str, document_id: str, *, agent_id: str | None, tool_name: str
) -> tuple[KnowledgeBaseModel, dict[str, str]]:
    """The KB row and indexed document reference for a document this agent run may read.

    Every refusal raises the same NOT_FOUND as a missing document, so the model cannot tell unauthorized from absent.
    """

    def not_found(reason: str) -> ToolError:
        logger.info(
            "KB document read refused",
            event="knowledge.run_document_refused",
            data={"tool_name": tool_name, "kb_id": kb_id, "document_id": document_id, "reason": reason},
        )
        return ToolError(
            message=KB_DOCUMENT_NOT_FOUND_MESSAGE, tool_name=tool_name, error_type="NOT_FOUND", is_retryable=False
        )

    if agent_id is None:
        raise ToolError(
            message="Reading knowledge-base documents requires an agent execution context",
            tool_name=tool_name,
            error_type="ACCESS_DENIED",
            is_retryable=False,
        )
    records = await readable_run_knowledge_bases([kb_id], agent_id=agent_id)
    if not records:
        raise not_found("not_readable")
    [record] = records
    principal = get_auth_principal()
    canonical_kb_id = str(record.id)
    try:
        reference = await lookup_kb_document_reference(
            kb_id=canonical_kb_id,
            document_id=document_id,
            file_path=None,
            source_is_readable=lambda source_id, source_file: runtime_managed_file_is_enabled(
                principal, kb_id=canonical_kb_id, document_id=source_id, resource_name=source_file
            ),
        )
    except KBSourceObjectIntegrityError as exc:
        raise ToolError(
            message="KB document source text is unavailable. Reindex the knowledge base.",
            tool_name=tool_name,
            error_type="SOURCE_INTEGRITY",
            is_retryable=False,
        ) from exc
    if reference is None:
        raise not_found("document_missing")
    return record, reference
