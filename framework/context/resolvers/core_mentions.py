"""Entity resolvers for the built-in ``knowledge_base`` and ``file`` mention systems.

Both resolve through the provider's scoped ``hydrate``, which re-checks the
requesting user's visibility on every call: an entity the user cannot read is
indistinguishable from one that does not exist. A knowledge base resolves for
any KB the user can read; ``searchable_by_you`` then says whether ``retrieval``
will search it for the calling agent.
"""

from __future__ import annotations

import asyncio
from typing import Any

from framework.context.entity_resolvers import build_unresolved_ref, entity_resolver
from framework.context.tool_context import get_agent_id
from framework.database.connection import get_database
from framework.knowledge.kb_lookup import load_knowledge_base_for_runtime
from framework.logging.enhanced_logger import get_logger
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.mentions.models import MentionDefinition, MentionHydrationResult
from framework.mentions.providers import hydrate_mention
from framework.security.redaction import redact_text

logger = get_logger()

CORE_MENTION_RESOLVER_MAX_CONCURRENCY = 10
_FILE_FIELDS = ("file_type", "file_size", "uploaded_at", "conversation_id")


def _require_builtin_definition(system: str, ref_type: str) -> MentionDefinition:
    for definition in get_builtin_mention_definitions():
        if definition.ref_config == {"system": system, "type": ref_type}:
            return definition
    raise LookupError(f"No built-in mention definition routes to {system}/{ref_type}")


async def _knowledge_base_is_searchable_by_agent(kb_id: str) -> bool:
    """Whether ``retrieval(knowledge_bases=[kb_id])`` would search this KB for the calling agent.

    Raises the load error when the KB is assigned to the agent but its search runtime cannot be loaded: a broken
    KB must surface as a provider failure, never as one the agent is not assigned.
    """
    from tools.internal.retrieval import _get_available_kbs

    agent_id = get_agent_id()
    searchable = await _get_available_kbs([kb_id], agent_id=agent_id)
    if any(kb.id == kb_id for kb in searchable):
        return True
    if agent_id is None or kb_id not in await (await get_database()).get_knowledge_bases(agent_id):
        return False
    await load_knowledge_base_for_runtime(kb_id)
    return False


def _summary_lines(fields: dict[str, Any]) -> str:
    """Render one ``key: value`` line per field.

    Values such as a KB description are user-authored, so each is collapsed to a
    single line: a value can never add a line that reads like a system field.
    """
    return "\n".join(
        f"{key}: {' '.join(str(value).split())}" for key, value in fields.items() if value not in (None, "")
    )


async def _knowledge_base_entity(ref: dict[str, Any], hydrated: MentionHydrationResult) -> dict[str, Any]:
    from tools.basic.file_operations import KB_DOCUMENT_READER_TOOL_NAME

    searchable = await _knowledge_base_is_searchable_by_agent(hydrated.id)
    if searchable:
        follow_up = {
            "searchable_by_you": "true",
            "search_with": f'retrieval(knowledge_bases=["{hydrated.id}"])',
            "read_with": f"{KB_DOCUMENT_READER_TOOL_NAME}, passing the kb:// source of a retrieval result",
        }
    else:
        follow_up = {
            "searchable_by_you": "false",
            "note": (
                "retrieval will not search this knowledge base for you and "
                f"{KB_DOCUMENT_READER_TOOL_NAME} cannot open its documents in this run. "
                "Tell the user you can see it but cannot search it; do not answer as if you had read it."
            ),
        }
    content = _summary_lines({**follow_up, "description": hydrated.fields["description"]})
    return {**_entity_identity(ref, hydrated), "searchable_by_you": searchable, "content": content}


def _file_entity(ref: dict[str, Any], hydrated: MentionHydrationResult) -> dict[str, Any]:
    from tools.basic.file_operations import ATTACHMENT_READER_TOOL_NAME

    fields = {key: hydrated.fields.get(key) for key in _FILE_FIELDS}
    content = _summary_lines({**fields, "read_with": f"{ATTACHMENT_READER_TOOL_NAME}, passing this file's id"})
    return {**_entity_identity(ref, hydrated), "content": content}


def _entity_identity(ref: dict[str, Any], hydrated: MentionHydrationResult) -> dict[str, Any]:
    return {
        "system": ref["ref_system"],
        "type": ref["ref_type"],
        "ref_id": ref["ref_id"],
        "id": hydrated.id,
        "name": hydrated.name,
    }


async def _resolve_core_mentions(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(CORE_MENTION_RESOLVER_MAX_CONCURRENCY)

    async def _resolve_one(ref: dict[str, Any]) -> dict[str, Any] | None:
        definition = _require_builtin_definition(ref["ref_system"], ref["ref_type"])
        async with sem:
            hydrated = await hydrate_mention(definition, ref_id=ref["ref_id"], ref=ref)
            if hydrated is None:
                return None
            if ref["ref_system"] == "knowledge_base":
                return await _knowledge_base_entity(ref, hydrated)
            return _file_entity(ref, hydrated)

    results = await asyncio.gather(*(_resolve_one(ref) for ref in refs), return_exceptions=True)
    resolved: list[dict[str, Any]] = []
    for ref, result in zip(refs, results, strict=True):
        if isinstance(result, dict):
            resolved.append(result)
        elif isinstance(result, Exception):
            safe_error = redact_text(str(result))
            logger.warning(
                f"{ref['ref_system']} mention provider failed: {safe_error}",
                event="mention_provider.hydrate_failed",
                data={"system": ref["ref_system"], "mention_type": ref["ref_type"], "error": safe_error},
            )
            resolved.append(build_unresolved_ref(ref["ref_id"]))
    return resolved


@entity_resolver("knowledge_base")
async def resolve_knowledge_base_mentions(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return await _resolve_core_mentions(refs)


@entity_resolver("file")
async def resolve_file_mentions(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return await _resolve_core_mentions(refs)
