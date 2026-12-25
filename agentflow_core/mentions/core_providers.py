from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.attachments import search_attachment_files
from agentflow_core.attachments.ingestion import get_attachment_metadata_by_ids
from agentflow_core.conversation_access import get_accessible_conversation_ids
from agentflow_core.database.connection import get_database
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.identity.principal import AuthenticatedPrincipal, current_auth_principal, current_is_tenant_admin
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry, list_knowledge_bases
from agentflow_core.knowledge.knowledge_base_scope_service import runtime_visible_knowledge_base_scope
from agentflow_core.knowledge.runtime_scope import runtime_principal_can_read_owner
from agentflow_core.mentions.models import (
    MentionDefinition,
    MentionHydrationResult,
    MentionOption,
    MentionSearchContext,
)
from agentflow_core.mentions.provider_contract import MentionSearchProvider
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.validation import exact_str_or_none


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


def _context_principal(context: MentionSearchContext | None) -> AuthenticatedPrincipal | None:
    """The caller a mention search runs for; ``MentionSearchContext.current_user`` is untyped extension API."""
    current_user = context.current_user if context else None
    return current_user if isinstance(current_user, AuthenticatedPrincipal) else None


def _knowledge_base_is_mentionable(
    principal: AuthenticatedPrincipal | None, kb: KnowledgeBaseCatalogEntry, visible_ids: set[str]
) -> bool:
    """Whether ``principal`` may see ``kb`` through a mention: runtime scope, owner read access, and enablement."""
    return (
        kb.id in visible_ids
        and runtime_principal_can_read_owner(principal, kb.owner_scope)
        and runtime_resource_is_enabled(
            principal,
            resource_type="knowledge_base",
            resource_name=kb.name,
            resource_id=kb.id,
        )
    )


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
        return (await self.hydrate_many(definition, ref_ids=[ref_id])).get(ref_id)

    async def hydrate_many(
        self, definition: MentionDefinition, *, ref_ids: list[str]
    ) -> dict[str, MentionHydrationResult | None]:
        """Resolve KB identities with one catalog read and one scope projection."""
        unique_ref_ids = list(dict.fromkeys(ref_ids))
        requested_ids = set(unique_ref_ids)
        db = await get_database()
        knowledge_bases = await list_knowledge_bases(
            db=db,
            agent_id=None,
            scope=unique_ref_ids,
            user_id=None,
            include_private=current_is_tenant_admin.get(),
            enforce_read_policy=True,
        )
        matches = {kb.id: kb for kb in knowledge_bases if kb.id in requested_ids}
        visible_ids = set(await runtime_visible_knowledge_base_scope(list(matches)))
        principal = current_auth_principal.get()
        results: dict[str, MentionHydrationResult | None] = {}
        for ref_id in unique_ref_ids:
            match = matches.get(ref_id)
            if match is None or not _knowledge_base_is_mentionable(principal, match, visible_ids):
                results[ref_id] = None
                continue
            results[ref_id] = MentionHydrationResult(
                id=ref_id,
                name=match.name,
                fields=_ref_metadata(definition, description=match.description),
            )
        return results

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        current_user = _context_principal(context)
        user_id = exact_str_or_none(current_user.user_id if current_user else None)
        if user_id is None:
            return []

        db = await get_database()
        knowledge_bases = await list_knowledge_bases(
            db=db,
            agent_id=context.agent_id if context else None,
            user_id=user_id,
            include_private=current_is_tenant_admin.get(),
            enforce_read_policy=True,
        )
        visible_ids = set(await runtime_visible_knowledge_base_scope([kb.id for kb in knowledge_bases]))
        normalized_query = query.casefold().strip()
        results: list[MentionOption] = []
        for kb in knowledge_bases:
            if not _knowledge_base_is_mentionable(current_user, kb, visible_ids):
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
        current_user = _context_principal(context)
        tenant = exact_str_or_none(current_user.tenant_name if current_user else None)
        user_id = exact_str_or_none(current_user.user_id if current_user else None)
        if context is None or tenant is None or user_id is None:
            return []

        attachments = await search_attachment_files(
            query=query.strip(),
            agent_id=context.agent_id or "",
            limit=limit,
            viewer_user_id=None if current_is_tenant_admin.get() else user_id,
            tenant=tenant,
        )

        options: list[MentionOption] = []
        for attachment in attachments:
            file_id = exact_str_or_none(attachment.get("file_id"))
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
        return (await self.hydrate_many(definition, ref_ids=[ref_id])).get(ref_id)

    async def hydrate_many(
        self, definition: MentionDefinition, *, ref_ids: list[str], session: AsyncSession | None = None
    ) -> dict[str, MentionHydrationResult]:
        principal = current_auth_principal.get()
        user_id = principal.user_id if principal is not None else None
        async with session_scope(await get_database(), session) as scoped:
            metadata = await get_attachment_metadata_by_ids(list(dict.fromkeys(ref_ids)), session=scoped)
            visible = await self._filter_visible_attachments(list(metadata.values()), user_id, session=scoped)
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
        self, attachments: list[dict[str, Any]], user_id: str | None, *, session: AsyncSession
    ) -> list[dict[str, Any]]:
        if current_is_tenant_admin.get():
            return attachments
        user_id = exact_str_or_none(user_id)
        if user_id is None:
            return []
        conversation_ids = sorted(
            {
                conversation_id
                for attachment in attachments
                if (conversation_id := exact_str_or_none(attachment.get("conversation_id"))) is not None
            }
        )
        visible_conversations = await get_accessible_conversation_ids(conversation_ids, user_id, session=session)
        return [
            attachment
            for attachment in attachments
            if (
                exact_str_or_none(attachment.get("conversation_id")) in visible_conversations
                if attachment.get("conversation_id")
                else exact_str_or_none(attachment.get("uploaded_by_user_id")) == user_id
            )
        ]
