"""Entity resolvers for the built-in ``knowledge_base`` and ``file`` mention systems.

Both resolve through the provider's scoped ``hydrate``, which re-checks the
requesting user's visibility on every call: an entity the user cannot read is
indistinguishable from one that does not exist. A knowledge base resolves for
any KB the user can read; ``searchable_by_you`` then says whether ``retrieval``
will search it for the calling agent.
"""

from __future__ import annotations

from typing import Any

from framework.context.entity_resolvers import build_unresolved_ref, entity_resolver
from framework.logging.enhanced_logger import get_logger
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.mentions.models import MentionDefinition, MentionHydrationResult
from framework.mentions.providers import get_provider, require_mention_provider_available
from framework.security.redaction import redact_text

logger = get_logger()

_FILE_FIELDS = ("file_type", "file_size", "uploaded_at", "conversation_id")


def _require_builtin_definition(system: str, ref_type: str) -> MentionDefinition:
    for definition in get_builtin_mention_definitions():
        if definition.ref_config == {"system": system, "type": ref_type}:
            return definition
    raise LookupError(f"No built-in mention definition routes to {system}/{ref_type}")


def _summary_lines(fields: dict[str, Any]) -> str:
    """Render one ``key: value`` line per field.

    Values such as a KB description are user-authored, so each is collapsed to a
    single line: a value can never add a line that reads like a system field.
    """
    return "\n".join(
        f"{key}: {' '.join(str(value).split())}" for key, value in fields.items() if value not in (None, "")
    )


def _knowledge_base_entity(
    ref: dict[str, Any], hydrated: MentionHydrationResult, *, searchable: bool
) -> dict[str, Any]:
    from framework.knowledge.kb_document_reader import TOOL_NAME as KB_DOCUMENT_READER_TOOL_NAME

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
    from framework.attachments.reader import ATTACHMENT_READER_TOOL_NAME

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
    from framework.mentions.core_providers import FileMentionProvider, KnowledgeBaseMentionProvider
    from tools.internal.retrieval import _resolve_searchable_knowledge_bases

    if not refs:
        return []
    definitions = {
        (definition.ref_config["system"], definition.ref_config["type"]): definition
        for definition in get_builtin_mention_definitions()
    }
    valid_refs = []
    invalid = []
    for ref in refs:
        if (ref["ref_system"], ref["ref_type"]) in definitions and ref["ref_id"] == ref["ref_id"].strip():
            valid_refs.append(ref)
        else:
            invalid.append(build_unresolved_ref(ref))
    if not valid_refs:
        return invalid
    refs = valid_refs
    try:
        definition = _require_builtin_definition(refs[0]["ref_system"], refs[0]["ref_type"])
        provider = get_provider(definition.provider_key)
        if not isinstance(provider, (KnowledgeBaseMentionProvider, FileMentionProvider)):
            raise TypeError(f"Built-in mention provider {definition.provider_key!r} does not support batch hydration")
        await require_mention_provider_available(provider)
        hydrated = await provider.hydrate_many(definition, ref_ids=[ref["ref_id"] for ref in refs])
        searchable_ids: set[str] = set()
        failed_ids: set[str] = set()
        hydrated_ids = [ref_id for ref_id, item in hydrated.items() if item is not None]
        if isinstance(provider, KnowledgeBaseMentionProvider) and hydrated_ids:
            resolution = await _resolve_searchable_knowledge_bases(hydrated_ids)
            searchable_ids = {kb.id for kb in resolution.knowledge_bases}
            failed_ids = {failure.kb_id for failure in resolution.load_failures}
            for failure in resolution.load_failures:
                logger.warning(
                    "Knowledge-base mention search runtime unavailable",
                    event="mention_provider.hydrate_failed",
                    data={"system": "knowledge_base", "kb_id": failure.kb_id, "error_type": failure.error_type},
                )
    except Exception as exc:  # noqa: BLE001 - a source outage must not become a deletion or poison another source
        safe_error = redact_text(str(exc))
        logger.warning(
            f"{refs[0]['ref_system']} mention provider failed: {safe_error}",
            event="mention_provider.hydrate_failed",
            data={"system": refs[0]["ref_system"], "error": safe_error},
        )
        return invalid + [build_unresolved_ref(ref) for ref in refs]

    resolved = invalid
    for ref in refs:
        item = hydrated.get(ref["ref_id"])
        if item is None:
            continue
        if ref["ref_id"] in failed_ids:
            resolved.append(build_unresolved_ref(ref))
        elif isinstance(provider, KnowledgeBaseMentionProvider):
            resolved.append(_knowledge_base_entity(ref, item, searchable=item.id in searchable_ids))
        else:
            resolved.append(_file_entity(ref, item))
    return resolved


@entity_resolver("knowledge_base")
async def resolve_knowledge_base_mentions(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return await _resolve_core_mentions(refs)


@entity_resolver("file")
async def resolve_file_mentions(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return await _resolve_core_mentions(refs)
