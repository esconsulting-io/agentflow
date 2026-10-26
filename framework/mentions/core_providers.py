from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from framework.attachments import search_attachment_files
from framework.attachments.ingestion import get_attachment_metadata_by_ids
from framework.context.tool_context import get_auth_principal, get_is_tenant_admin, get_tenant_context
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.knowledge.scope_policy import runtime_principal_can_read_owner
from framework.knowledge_bases.registry import list_knowledge_bases
from framework.mentions.models import (
    MentionDefinition,
    MentionHydrationResult,
    MentionOption,
    MentionSearchContext,
)
from framework.mentions.providers import MentionSearchProvider
from framework.services.access_control_service import get_accessible_conversation_ids
from framework.services.agent_tool_assignment_service import session_scope


def _exact_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value if value == value.strip() else None


def _text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _join_parts(*parts: Any) -> str | None:
    rendered = [_text(part) for part in parts]
    joined = " | ".join(part for part in rendered if part)
    return joined or None


def _ref_metadata(definition: MentionDefinition, **metadata: Any) -> dict[str, Any]:
    return {
        "ref_system": definition.ref_config.get("system"),
        "ref_type": definition.ref_config.get("type"),
        "mention_type_key": definition.key,
        **{key: value for key, value in metadata.items() if value not in (None, "", [])},
    }


class _DeveloperOwnedMentionProvider(MentionSearchProvider):
    generic_hydration_available = False
    custom_config_available = False


class KnowledgeBaseMentionProvider(_DeveloperOwnedMentionProvider):
    key = "knowledge_base"
    label = "Knowledge bases"
    description = "Search AgentFlow knowledge bases visible to the current agent and caller."

    async def hydrate(
        self, definition: MentionDefinition, *, ref_id: str, ref: dict[str, Any] | None = None
    ) -> MentionHydrationResult | None:
        _ = ref
        return (await self.hydrate_many(definition, [ref_id])).get(ref_id)

    async def hydrate_many(
        self, definition: MentionDefinition, ref_ids: list[str]
    ) -> dict[str, MentionHydrationResult]:
        db = await get_database()
        knowledge_bases = await list_knowledge_bases(
            db=db,
            agent_id=None,
            scope=list(dict.fromkeys(ref_ids)),
            user_id=None,
            include_private=get_is_tenant_admin(),
            enforce_read_policy=True,
        )
        principal = get_auth_principal()
        return {
            kb.id: MentionHydrationResult(
                id=kb.id,
                name=kb.name,
                fields=_ref_metadata(definition, description=kb.description),
            )
            for kb in knowledge_bases
            if runtime_principal_can_read_owner(principal, kb.owner_scope)
            and runtime_resource_is_enabled(
                principal, resource_type="knowledge_base", resource_name=kb.name, resource_id=kb.id
            )
        }

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        current_user = context.current_user if context else None
        user_id = _exact_id(getattr(current_user, "user_id", None))
        if user_id is None:
            return []

        db = await get_database()
        knowledge_bases = await list_knowledge_bases(
            db=db,
            agent_id=context.agent_id if context else None,
            user_id=user_id,
            include_private=get_is_tenant_admin(),
            enforce_read_policy=True,
        )
        normalized_query = query.casefold().strip()
        results: list[MentionOption] = []
        for kb in knowledge_bases:
            if not runtime_principal_can_read_owner(current_user, kb.owner_scope):
                continue
            if not runtime_resource_is_enabled(
                current_user,
                resource_type="knowledge_base",
                resource_name=kb.name,
                resource_id=kb.id,
            ):
                continue
            haystack = f"{kb.name} {kb.description or ''}".casefold()
            if normalized_query and normalized_query not in haystack:
                continue
            results.append(
                MentionOption(
                    id=kb.id,
                    name=kb.name,
                    subtitle=kb.description,
                    icon=definition.icon,
                    icon_color=definition.icon_color,
                    metadata=_ref_metadata(definition, description=kb.description),
                )
            )
            if len(results) >= limit:
                break
        return results


class FileMentionProvider(_DeveloperOwnedMentionProvider):
    key = "file"
    label = "Files"
    description = "Search uploaded files visible to the current caller."

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        current_user = context.current_user if context else None
        tenant = _exact_id(getattr(current_user, "tenant_name", None))
        if current_user is None or tenant is None:
            return []

        user_id = _exact_id(getattr(current_user, "user_id", None))
        if user_id is None:
            return []

        attachments = await search_attachment_files(
            query=query.strip(),
            agent_id=(context.agent_id if context else "") or "",
            limit=limit,
            viewer_user_id=None if get_is_tenant_admin() else user_id,
            tenant=tenant,
        )

        options: list[MentionOption] = []
        for attachment in attachments:
            file_id = _exact_id(attachment.get("file_id"))
            name = _text(attachment.get("original_name"))
            if file_id is None or not name:
                continue
            options.append(
                MentionOption(
                    id=file_id,
                    name=name,
                    subtitle=_join_parts(attachment.get("summary"), attachment.get("file_type")),
                    icon=definition.icon,
                    icon_color=definition.icon_color,
                    metadata=_ref_metadata(
                        definition,
                        file_type=attachment.get("file_type"),
                        file_size=attachment.get("file_size"),
                        conversation_id=attachment.get("conversation_id"),
                        uploaded_at=attachment.get("uploaded_at"),
                        estimated_tokens=attachment.get("estimated_tokens"),
                    ),
                )
            )
            if len(options) >= limit:
                break
        return options

    async def hydrate(
        self, definition: MentionDefinition, *, ref_id: str, ref: dict[str, Any] | None = None
    ) -> MentionHydrationResult | None:
        _ = ref
        return (await self.hydrate_many(definition, [ref_id])).get(ref_id)

    async def hydrate_many(
        self, definition: MentionDefinition, ref_ids: list[str]
    ) -> dict[str, MentionHydrationResult]:
        _tenant_id, user_id = get_tenant_context()
        db = await get_database()
        async with db.async_session_factory() as session:
            metadata = await get_attachment_metadata_by_ids(list(dict.fromkeys(ref_ids)), session=session)
            visible = await self._filter_visible_attachments(
                list(metadata.values()), SimpleNamespace(user_id=user_id), session=session
            )
        return {
            attachment["file_id"]: MentionHydrationResult(
                id=attachment["file_id"],
                name=_text(attachment["original_name"]),
                fields=_ref_metadata(
                    definition,
                    file_type=attachment.get("file_type"),
                    file_size=attachment.get("file_size"),
                    conversation_id=attachment.get("conversation_id"),
                    uploaded_at=attachment.get("uploaded_at"),
                ),
            )
            for attachment in visible
            if _text(attachment.get("original_name"))
        }

    async def _filter_visible_attachments(
        self, attachments: list[dict[str, Any]], current_user: Any, *, session: AsyncSession | None = None
    ) -> list[dict[str, Any]]:
        if get_is_tenant_admin():
            return attachments
        user_id = _exact_id(getattr(current_user, "user_id", None))
        if user_id is None:
            return []
        conversation_ids = sorted(
            {
                conversation_id
                for attachment in attachments
                if (conversation_id := _exact_id(attachment.get("conversation_id"))) is not None
            }
        )
        db = await get_database()
        async with session_scope(db, session) as scoped:
            visible_conversations = await get_accessible_conversation_ids(conversation_ids, user_id, session=scoped)
        return [
            attachment
            for attachment in attachments
            if (
                _exact_id(attachment.get("conversation_id")) in visible_conversations
                if attachment.get("conversation_id")
                else _exact_id(attachment.get("uploaded_by_user_id")) == user_id
            )
        ]


def get_core_mention_providers() -> list[MentionSearchProvider]:
    return [KnowledgeBaseMentionProvider(), FileMentionProvider()]
