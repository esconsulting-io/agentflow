"""One authorization boundary for full KB reads and answer-time slide visuals."""

from framework.context.tool_context import (
    get_agent_id,
    get_auth_principal,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_user_id,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled, runtime_resource_is_enabled
from framework.knowledge.access_policy import can_read_knowledge_base
from framework.knowledge.kb_document_lookup import lookup_kb_document_reference
from framework.knowledge.kb_lookup import list_knowledge_bases as list_registered_knowledge_bases
from framework.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.scope_policy import runtime_principal_can_read_knowledge_base

_KB_DOCUMENT_NOT_FOUND_MESSAGE = (
    "KB document not found. "
    "Use the exact source URI returned by an available knowledge-base search result and pass it unchanged. "
    "Do not construct document IDs from slugs or filenames."
)


def _not_found_error(*, tool_name: str, message: str) -> ToolError:
    return ToolError(tool_name=tool_name, message=message, error_type="NOT_FOUND", is_retryable=False)


async def require_kb_document_reference(
    kb_id: str, document_id: str, *, tool_name: str
) -> tuple[KnowledgeBase, dict[str, str]]:
    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(tool_name=tool_name, message="Agent context required for KB document access")

    principal = get_auth_principal()
    if not runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name=kb_id,
        resource_id=kb_id,
    ):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    scoped_kb_ids = get_knowledge_bases()
    if scoped_kb_ids is not None and kb_id not in scoped_kb_ids:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    db = await get_database()
    assigned_kb_ids = await db.get_knowledge_bases(agent_id)
    if kb_id not in assigned_kb_ids:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    matching_kbs = await list_registered_knowledge_bases(kb_ids=[kb_id], limit=1)
    kb = next((candidate for candidate in matching_kbs if candidate.id == kb_id), None)
    if kb is None:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    if not runtime_principal_can_read_knowledge_base(principal, kb.id, getattr(kb, "owner_scope", None)):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    if not can_read_knowledge_base(
        kb,
        user_id=get_user_id(),
        is_tenant_admin=get_is_tenant_admin(),
    ):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    try:
        reference = await lookup_kb_document_reference(
            kb_id=kb_id,
            document_id=document_id,
            file_path=None,
            source_is_readable=lambda source_id, source_file: runtime_managed_file_is_enabled(
                principal,
                kb_id=kb_id,
                document_id=source_id,
                resource_name=source_file,
            ),
        )
    except KBSourceObjectIntegrityError as exc:
        raise ToolError(
            tool_name=tool_name,
            message="KB document source text is unavailable. Reindex the knowledge base.",
        ) from exc
    if reference is None:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    return kb, reference
