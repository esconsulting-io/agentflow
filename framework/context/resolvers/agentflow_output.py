"""
AgentFlow output entity resolver — surfaces prior agent-run artifacts as context.

Journey workflows pipeline a prior step's artifacts into a later agent node via
context refs under the ``agentflow`` system. This resolver fetches the full
artifact content (e.g. a complete ``report`` markdown body) so large outputs are
injected verbatim and bypass the inline tool-result summary caps. Two ref types:

- ``agentflow_artifact``: ``ref_id`` is ``"<conversation_id>::<artifact_id>"``;
  resolves one artifact by id and verifies it belongs to that conversation.
- ``agentflow_conversation``: ``ref_id`` is a bare conversation id; resolves
  every non-internal artifact in the conversation, one entity per artifact.

The injection layer (``build_llm_input_with_context_tags``) bounds per-entity and
total content, so full artifact content is emitted with only a generous sanity
cap against pathological multi-MB blobs.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from framework.artifacts.content_edits import editable_artifact_content
from framework.context.entity_resolvers import entity_resolver
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.prompts.utils import xml_attr
from framework.services.artifact_service import ArtifactService

logger = get_logger()

AGENTFLOW_OUTPUT_RESOLVER_MAX_CONCURRENCY = 8
ARTIFACT_REF_TYPE = "agentflow_artifact"
CONVERSATION_REF_TYPE = "agentflow_conversation"
ARTIFACT_CONTENT_HARD_CAP = 100_000
CONTEXT_TAG = "agentflow_output_context"

# Matches a literal opening or closing ``agentflow_output_context`` delimiter
# anywhere in body content. The body is wrapped between these delimiters as
# prompt content the LLM reads, so a stray copy of the delimiter would close the
# block early and corrupt the pseudo-XML the model sees. We defuse only the tag
# name itself; surrounding markdown/JSON angle brackets are left untouched so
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


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _artifact_title(artifact: ArtifactData) -> str:
    content = artifact.content if isinstance(artifact.content, dict) else {}
    return _clean(content.get("title")) or artifact.artifact_type


def _render_body(artifact: ArtifactData) -> str:
    # The same view read_artifact gives the agent: report chart rows are elided to stubs.
    content = (
        editable_artifact_content(artifact.artifact_type, artifact.content)
        if isinstance(artifact.content, dict)
        else {}
    )
    body = content.get("content")
    if isinstance(body, str) and body.strip():
        rendered = body.strip()
    else:
        rendered = json.dumps(content, ensure_ascii=False, indent=2, default=str, sort_keys=True)
    if len(rendered) > ARTIFACT_CONTENT_HARD_CAP:
        rendered = rendered[:ARTIFACT_CONTENT_HARD_CAP].rstrip() + "..."
    return _neutralize_context_delimiters(rendered)


def _build_entity(artifact: ArtifactData, *, ref_id: str, label: str = "") -> dict[str, Any]:
    title = label or _artifact_title(artifact)
    block = (
        f'<agentflow_output_context type="{xml_attr(artifact.artifact_type)}" '
        f'id="{xml_attr(artifact.id)}" title="{xml_attr(title)}">\n'
        f"{_render_body(artifact)}\n"
        "</agentflow_output_context>"
    )
    return {
        "system": "agentflow",
        "type": artifact.artifact_type,
        "ref_id": ref_id,
        "id": artifact.id,
        "name": title,
        "content": block,
    }


def _split_artifact_ref(ref_id: str) -> tuple[str, str]:
    conversation_id, separator, artifact_id = ref_id.partition("::")
    if not separator:
        return "", ref_id
    return conversation_id.strip(), artifact_id.strip()


async def _resolve_artifact_ref(ref: dict[str, Any]) -> list[dict[str, Any]]:
    ref_id = _clean(ref.get("ref_id"))
    expected_conversation_id, artifact_id = _split_artifact_ref(ref_id)
    if not artifact_id:
        logger.warning(f"agentflow_artifact ref missing artifact id: {ref_id!r}")
        return []

    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        return []
    if expected_conversation_id and artifact.conversation_id != expected_conversation_id:
        logger.warning(
            "agentflow_artifact ref conversation mismatch; skipping",
            data={
                "artifact_id": artifact_id,
                "ref_conversation_id": expected_conversation_id,
                "artifact_conversation_id": artifact.conversation_id,
            },
        )
        return []
    return [_build_entity(artifact, ref_id=_clean(ref.get("ref_id")), label=_clean(ref.get("label")))]


async def _resolve_conversation_ref(ref: dict[str, Any]) -> list[dict[str, Any]]:
    conversation_id = _clean(ref.get("ref_id"))
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    return [
        _build_entity(artifact, ref_id=conversation_id)
        for artifact in artifacts
        if not ArtifactService.is_internal_artifact_type(artifact.artifact_type)
    ]


async def _resolve_single(ref: dict[str, Any]) -> list[dict[str, Any]]:
    ref_type = _clean(ref.get("ref_type")).lower()
    try:
        if ref_type == ARTIFACT_REF_TYPE:
            return await _resolve_artifact_ref(ref)
        if ref_type == CONVERSATION_REF_TYPE:
            return await _resolve_conversation_ref(ref)
        logger.warning(f"Unknown agentflow entity type for context resolution: {ref_type}")
        return []
    except (ValueError, TypeError, RuntimeError, ToolError) as exc:
        logger.warning(f"Failed to resolve agentflow ref {ref.get('ref_id')!r}: {exc}")
        return []


@entity_resolver("agentflow")
async def resolve_agentflow_output_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve prior agent-run artifact refs into full-content context blocks."""
    sem = asyncio.Semaphore(AGENTFLOW_OUTPUT_RESOLVER_MAX_CONCURRENCY)

    async def _resolve_bounded(ref: dict[str, Any]) -> list[dict[str, Any]]:
        async with sem:
            return await _resolve_single(ref)

    results = await asyncio.gather(*(_resolve_bounded(ref) for ref in refs), return_exceptions=True)
    entities: list[dict[str, Any]] = []
    for result in results:
        if isinstance(result, list):
            entities.extend(result)
    return entities
