"""
Access control service for resource authorization.
"""

from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import ConversationGrantAccessLevel, validate_conversation_grant_values
from framework.database.connection import get_database
from framework.database.conversation_grant_store import ConversationGrantStore
from framework.domain_errors import DomainOperationError
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.utils.validation import is_unpadded_str


class ConversationAccessDenied(DomainOperationError):
    """The identified actor cannot access a tenant-local conversation.

    Keep missing and inaccessible resources indistinguishable across transports.
    """

    def __init__(self) -> None:
        super().__init__("not_found", "Conversation not found")

    @property
    def error_type(self) -> str:
        return type(self).__name__


def _validate_conversation_id(conversation_id: str) -> str:
    if not isinstance(conversation_id, str):
        raise ValueError("conversation_id must be a string")
    if not conversation_id:
        raise ValueError("conversation_id is required")
    if not is_unpadded_str(conversation_id):
        raise ValueError("conversation_id cannot include leading or trailing whitespace")
    return conversation_id


async def conversation_exists(conversation_id: str) -> bool:
    """Return whether a tenant-local conversation row exists."""
    validated_conversation_id = _validate_conversation_id(conversation_id)

    db = await get_database()
    return await ConversationGrantStore(db).conversation_exists(validated_conversation_id)


async def verify_conversation_access(
    conversation_id: str,
    user_id: str,
    *,
    required_access_level: ConversationGrantAccessLevel = "viewer",
    session: AsyncSession | None = None,
) -> bool:
    """Verify that an identified principal has tenant-local conversation access."""
    validated_conversation_id = _validate_conversation_id(conversation_id)
    _, validated_user_id, validated_access_level = validate_conversation_grant_values(
        "user",
        user_id,
        required_access_level,
        allow_owner_grant=True,
    )
    access_level = cast(ConversationGrantAccessLevel, validated_access_level)

    db = await get_database()
    return await ConversationGrantStore(db).verify_conversation_access(
        validated_conversation_id,
        validated_user_id,
        required_access_level=access_level,
        scope_partition_key=current_runtime_scope_partition(),
        session=session,
    )


async def get_accessible_conversation_ids(
    conversation_ids: list[str], user_id: str, *, session: AsyncSession
) -> set[str]:
    """Authorize one tenant-local attachment batch under the current runtime partition."""
    validated_ids = [_validate_conversation_id(value) for value in conversation_ids]
    db = await get_database()
    return await ConversationGrantStore(db).get_accessible_conversation_ids(
        validated_ids, user_id, scope_partition_key=current_runtime_scope_partition(), session=session
    )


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
    validated_conversation_id = _validate_conversation_id(conversation_id)
    _, validated_user_id, _ = validate_conversation_grant_values("user", user_id, "viewer")
    db = await get_database()
    if not await ConversationGrantStore(db).verify_attachment_upload_access(
        validated_conversation_id,
        validated_user_id,
        scope_partition_key=current_runtime_scope_partition(),
    ):
        raise ConversationAccessDenied()
