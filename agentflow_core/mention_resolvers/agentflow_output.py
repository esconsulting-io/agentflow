"""
AgentFlow output entity resolver — surfaces prior agent-run artifacts as context.

Workflow runs pipeline a prior step's artifacts into a later agent node via
context refs under the ``agentflow`` system. This resolver fetches the full
artifact content (e.g. a complete ``report`` markdown body) so large outputs are
injected verbatim and bypass the inline tool-result summary caps. Two ref types:

- ``agentflow_artifact``: ``ref_id`` is ``"<conversation_id>::<artifact_id>"``;
  resolves one artifact by id and verifies it belongs to that conversation.
- ``agentflow_conversation``: ``ref_id`` is a bare conversation id; resolves
  every non-internal artifact in the conversation, one entity per artifact.

Both require the current principal to have viewer access to the referenced
conversation (``verify_conversation_access``, the check the conversation
endpoints use), checked before any artifact is loaded. A conversation the
principal cannot read resolves exactly like one that does not exist.

The injection layer (``build_llm_input_with_context_tags``) bounds per-entity and
total content, so full artifact content is emitted with only a generous sanity
cap against pathological multi-MB blobs.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agentflow_core.artifacts.content_edits import editable_artifact_content
from agentflow_core.artifacts.reader import ArtifactReader
from agentflow_core.context.entity_resolvers import (
    EntityResolverResult,
    UnresolvedContextRef,
    build_unresolved_ref,
    entity_resolver,
)
from agentflow_core.context.prompt_text import xml_attr
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_access import verify_conversation_access
from agentflow_core.database.base import ArtifactData
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather

logger = get_logger()

AGENTFLOW_OUTPUT_RESOLVER_MAX_CONCURRENCY = 8
ARTIFACT_REF_TYPE = "agentflow_artifact"
CONVERSATION_REF_TYPE = "agentflow_conversation"
ARTIFACT_CONTENT_HARD_CAP = 100_000
CONTEXT_TAG = "agentflow_output_context"

# Matches a literal opening or closing ``agentflow_output_context`` delimiter
# anywhere in body content. The body is wrapped between these delimiters as
# prompt content the LLM reads, so a stray copy of the delimiter would close the
# block early and corrupt the pseudo-XML the model sees. Only the tag name itself
# is defused; surrounding markdown/JSON angle brackets are left untouched so
# reports stay readable.
_CONTEXT_DELIMITER_RE = re.compile(rf"<(/?){re.escape(CONTEXT_TAG)}\b")


def _neutralize_context_delimiters(body: str) -> str:
    """Break any literal ``<agentflow_output_context``/``</agentflow_output_context>``
    in the body so it cannot terminate the wrapping context block.

    Inserts an underscore right after the ``<``/``</`` so the token is no longer
    recognizable as the delimiter while staying human/LLM-legible. Normal angle
    brackets in markdown/JSON are not delimiters and are left intact.
    """
    return _CONTEXT_DELIMITER_RE.sub(rf"<\g<1>_{CONTEXT_TAG}", body)


def _artifact_title(artifact: ArtifactData) -> str:
    title = artifact.content.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    return artifact.artifact_type


def _render_body(artifact: ArtifactData) -> str:
    # The same view read_artifact gives the agent: report chart rows are elided to stubs.
    content = editable_artifact_content(artifact.artifact_type, artifact.content)
    body = content.get("content")
    if isinstance(body, str) and body.strip():
        rendered = body.strip()
    else:
        rendered = json.dumps(content, ensure_ascii=False, indent=2, default=str, sort_keys=True)
    if len(rendered) > ARTIFACT_CONTENT_HARD_CAP:
        rendered = rendered[:ARTIFACT_CONTENT_HARD_CAP].rstrip() + "..."
    return _neutralize_context_delimiters(rendered)


def _build_entity(artifact: ArtifactData, *, ref_id: str, label: str | None = None) -> dict[str, Any]:
    title = label if label is not None else _artifact_title(artifact)
    block = (
        f'<{CONTEXT_TAG} type="{xml_attr(artifact.artifact_type)}" '
        f'id="{xml_attr(artifact.id)}" title="{xml_attr(title)}">\n'
        f"{_render_body(artifact)}\n"
        f"</{CONTEXT_TAG}>"
    )
    return {
        "system": "agentflow",
        "type": artifact.artifact_type,
        "ref_id": ref_id,
        "id": artifact.id,
        "name": title,
        "content": block,
    }


def parse_agentflow_artifact_ref(ref_id: str) -> tuple[str, str]:
    """Split an ``agentflow_artifact`` ref id ``"<conversation_id>::<artifact_id>"``; both parts are required."""
    conversation_id, separator, artifact_id = ref_id.partition("::")
    if not separator or not conversation_id or not artifact_id:
        raise ValueError(f"{ARTIFACT_REF_TYPE} ref_id must have the form '<conversation_id>::<artifact_id>'")
    return conversation_id, artifact_id


async def _principal_can_read_conversation(conversation_id: str) -> bool:
    user_id = get_user_id()
    return user_id is not None and await verify_conversation_access(conversation_id, user_id)


async def _resolve_artifact_ref(ref: dict[str, Any]) -> list[dict[str, Any]]:
    ref_id = ref["ref_id"]
    expected_conversation_id, artifact_id = parse_agentflow_artifact_ref(ref_id)
    if not await _principal_can_read_conversation(expected_conversation_id):
        return []

    artifact = await ArtifactReader.get_artifact(artifact_id)
    if artifact is None:
        return []
    if artifact.conversation_id != expected_conversation_id:
        logger.warning(
            "agentflow_artifact ref conversation mismatch; skipping",
            event="context.agentflow_output.conversation_mismatch",
            data={
                "artifact_id": artifact_id,
                "ref_conversation_id": expected_conversation_id,
                "artifact_conversation_id": artifact.conversation_id,
            },
        )
        return []
    return [_build_entity(artifact, ref_id=ref_id, label=ref.get("label"))]


async def _resolve_conversation_ref(ref: dict[str, Any]) -> list[dict[str, Any]]:
    conversation_id = ref["ref_id"]
    if not await _principal_can_read_conversation(conversation_id):
        return []
    artifacts = await ArtifactReader.get_artifacts_by_conversation(conversation_id)
    return [
        _build_entity(artifact, ref_id=conversation_id)
        for artifact in artifacts
        if not ArtifactReader.is_internal_artifact_type(artifact.artifact_type)
    ]


async def _resolve_single(ref: dict[str, Any]) -> list[dict[str, Any]]:
    ref_type = ref["ref_type"]
    if ref_type == ARTIFACT_REF_TYPE:
        return await _resolve_artifact_ref(ref)
    if ref_type == CONVERSATION_REF_TYPE:
        return await _resolve_conversation_ref(ref)
    logger.warning(
        f"Unknown agentflow entity type for context resolution: {ref_type}",
        event="context.agentflow_output.unknown_entity_type",
    )
    return []


@entity_resolver("agentflow")
async def resolve_agentflow_output_entities(refs: list[dict[str, Any]]) -> EntityResolverResult:
    """Resolve prior agent-run artifact refs into full-content context blocks.

    A ref whose lookup raises is returned as unresolved, so it is reported as a failure rather than a missing
    artifact, and does not affect the other refs.
    """

    async def _resolve_bounded(ref: dict[str, Any]) -> list[dict[str, Any]]:
        return await _resolve_single(ref)

    results = await bounded_gather(
        *(_resolve_bounded(ref) for ref in refs),
        max_concurrent=AGENTFLOW_OUTPUT_RESOLVER_MAX_CONCURRENCY,
        return_exceptions=True,
    )
    resolved: list[dict[str, Any] | UnresolvedContextRef] = []
    for ref, result in zip(refs, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            safe_error = redact_text(str(result))
            logger.warning(
                f"Failed to resolve agentflow ref {ref['ref_id']!r}: {safe_error}",
                event="entity_resolver.ref_failed",
                data={"system": "agentflow", "ref_type": ref["ref_type"], "error": safe_error},
            )
            resolved.append(build_unresolved_ref(ref, reason="error"))
        else:
            resolved.extend(result)
    return resolved
