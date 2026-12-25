"""
Access control service for resource authorization.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.conversation_access import verify_attachment_upload_access, verify_conversation_access
from agentflow_core.database.base import ConversationGrantAccessLevel
from agentflow_core.domain_errors import DomainOperationError


class ConversationAccessDenied(DomainOperationError):
    """The identified actor cannot access a tenant-local conversation.

    Keep missing and inaccessible resources indistinguishable across transports.
    """

    def __init__(self) -> None:
        super().__init__("not_found", "Conversation not found")

    @property
    def error_type(self) -> str:
        return type(self).__name__


async def require_conversation_access(
    conversation_id: str,
    user_id: str,
    *,
    required_access_level: ConversationGrantAccessLevel = "viewer",
    session: AsyncSession | None = None,
) -> None:
    """Require conversation access or raise a transport-independent denial."""
    has_access = await verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=required_access_level,
        session=session,
    )
    if not has_access:
        raise ConversationAccessDenied()


async def require_attachment_upload_access(conversation_id: str, user_id: str) -> None:
    """Require the access that adds a file to a conversation or raise a transport-independent denial.

    Editors may add files; so may a viewer of a workflow conversation with an active review marker, the same rule
    that authorizes artifact edits.
    """
    if not await verify_attachment_upload_access(conversation_id, user_id):
        raise ConversationAccessDenied()
