"""Canonical preparation shared by streamed and tool-created authored artifacts."""

import asyncio
import json
from typing import Any

from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.report_charts import ReportChartError, prepare_report_charts
from framework.attachments import search_attachment_files
from framework.context.tool_context import get_tenant_context
from framework.services.artifact_service import ArtifactService
from framework.tools.draft import validate_generated_tool_draft

ATTACHMENT_CARRIER_TYPES = frozenset({"draft_email", "draft_slack_message", "draft_meeting_invite"})
MAX_ARTIFACT_ATTACHMENTS = 100


class AuthoredArtifactValidationError(ValueError):
    """Generated artifact syntax or attachment inputs need correction by the author."""


def coalesce_draft_email_content(content: dict[str, Any]) -> dict[str, Any]:
    """Fill draft_email fields that may be omitted while the agent is composing."""
    coalesced = dict(content)
    if coalesced.get("to") in (None, ""):
        coalesced["to"] = ""
    return coalesced


class AuthoredArtifactContent:
    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id

    @staticmethod
    def normalize(artifact_type: str, content: dict[str, Any]) -> dict[str, Any]:
        return coalesce_draft_email_content(content) if artifact_type == "draft_email" else content

    async def prepare(self, artifact_type: str, content: dict[str, Any]) -> dict[str, Any]:
        content = self.normalize(artifact_type, content)
        if artifact_type == "draft_tool":
            await asyncio.to_thread(validate_generated_tool_draft, content)
        if artifact_type in ATTACHMENT_CARRIER_TYPES:
            return await self._enrich_attachments(artifact_type, content)
        if artifact_type == "report" and isinstance(content.get("content"), str):
            try:
                return {**content, "content": await prepare_report_charts(self.conversation_id, content["content"])}
            except ReportChartError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
        return content

    async def _enrich_attachments(self, artifact_type: str, content: dict[str, Any]) -> dict[str, Any]:
        """Normalize, auto-materialize ``art_id``, and enrich ``attachments`` for any
        draft artifact that carries an ``attachments`` field
        (``draft_email``, ``draft_slack_message``, ``draft_meeting_invite``).

        Three responsibilities:
          1. Decode structured JSON text or coerce comma-separated filenames into a list.
          2. Auto-materialize ``{art_id: "art_..."}`` entries into ``{file_id, ...}``
             so the LLM can attach self-generated artifacts without first calling
             ``save_as_file``.
          3. Splice in ``size``/``type`` from prior conversation uploads so the
             frontend can render attachment chips with size + extension.
        """
        attachments = content.get("attachments")
        if not attachments:
            return content

        # XML text fields preserve nested JSON as strings. Decode the documented
        # structured attachment form before falling back to filename shorthand.
        if isinstance(attachments, str):
            try:
                parsed_attachments = json.loads(attachments)
            except json.JSONDecodeError:
                parsed_attachments = None
            attachments = (
                parsed_attachments
                if isinstance(parsed_attachments, list)
                else [a.strip() for a in attachments.split(",") if a.strip()]
            )

        if not isinstance(attachments, list):
            return content

        if len(attachments) > MAX_ARTIFACT_ATTACHMENTS:
            raise AuthoredArtifactValidationError(
                f"An artifact can contain at most {MAX_ARTIFACT_ATTACHMENTS} attachments"
            )
        attachments = await self._auto_materialize_art_id_attachments(attachments, artifact_type)

        # Look up conversation attachments to get file metadata.
        # Cache the result for the lifetime of this stream so repeated
        # draft artifacts don't each fire a DB round-trip.
        if not hasattr(self, "_conv_attachments_cache"):
            self._conv_attachments_cache = await search_attachment_files(
                conversation_id=self.conversation_id,
                limit=100,
            )
        conv_attachments = self._conv_attachments_cache
        # Create lookup by filename for size and type
        metadata_lookup = {
            att["original_name"]: {
                "file_id": att.get("file_id"),
                "size": att.get("file_size", 0),
                "type": att.get("file_type", ""),
            }
            for att in conv_attachments  # type: ignore[misc]
        }

        # Enrich attachments with metadata
        enriched = []
        for att in attachments:
            if isinstance(att, str):
                # Convert string to object with metadata lookup
                meta = metadata_lookup.get(att, {})
                enriched.append(
                    {
                        "file_id": meta.get("file_id"),
                        "name": att,
                        "size": meta.get("size", 0),
                        "type": meta.get("type", ""),
                    }
                )
            elif isinstance(att, dict):
                # Already an object, ensure it has size and type
                if "name" in att:
                    meta = metadata_lookup.get(att["name"], {})
                    if "file_id" not in att:
                        att["file_id"] = meta.get("file_id")
                    if "size" not in att:
                        att["size"] = meta.get("size", 0)
                    if "type" not in att:
                        att["type"] = meta.get("type", "")
                enriched.append(att)
            else:
                enriched.append(att)

        content["attachments"] = enriched
        return content

    async def _auto_materialize_art_id_attachments(self, attachments: list[Any], carrier_type: str) -> list[Any]:
        """Resolve ``{art_id: "art_..."}`` attachment entries into real attachments.

        The agent is allowed to emit ``<{carrier_type} attachments=[{art_id: "art_xxx"}]>``
        without first calling ``save_as_file`` — applies to any draft artifact that
        carries ``attachments`` (email, slack message, meeting invite). We splice
        in the ``file_id``, ``name``, ``size``, and ``content_type`` produced by
        the same core materializer the tool uses. Entries that already carry
        ``file_id`` skip materialization and shed transport-only ``art_id`` / ``format`` keys.

        ``art_id`` is a structured reference. If it is malformed, cross-conversation,
        or cannot be materialized, fail finalization instead of silently saving a
        draft with the attachment removed.
        """
        from tools.attachments.save_as_file import materialize_artifact_attachment

        tenant_id, _ = get_tenant_context()
        resolved: list[Any] = []
        for att in attachments:
            if not isinstance(att, dict):
                resolved.append(att)
                continue
            if att.get("file_id"):
                canonical = dict(att)
                canonical.pop("art_id", None)
                canonical.pop("format", None)
                resolved.append(canonical)
                continue
            art_id = att.get("art_id")
            if not isinstance(art_id, str) or not art_id.strip():
                resolved.append(att)
                continue

            if art_id != art_id.strip():
                raise AuthoredArtifactValidationError(
                    f"{carrier_type} attachment art_id must not contain surrounding whitespace"
                )
            if not ARTIFACT_ID_PATTERN.fullmatch(art_id):
                raise AuthoredArtifactValidationError(f"{carrier_type} attachment art_id has invalid format")
            if "format" in att:
                fmt = att["format"]
                if not isinstance(fmt, str) or not fmt or fmt != fmt.strip():
                    raise AuthoredArtifactValidationError(
                        f"{carrier_type} attachment format must be a non-empty string without whitespace"
                    )
            else:
                fmt = await self._infer_format_from_art_id(art_id)
                if fmt is None:
                    raise AuthoredArtifactValidationError(
                        f"{carrier_type} attachment art_id '{art_id}' has no resolvable format"
                    )

            if not tenant_id:
                raise RuntimeError(f"{carrier_type} attachment auto-materialize requires tenant context")

            materialized = await materialize_artifact_attachment(
                artifact_id=art_id,
                fmt=fmt,
                conversation_id=self.conversation_id,
                tenant=tenant_id,
            )

            merged: dict[str, Any] = {**att, **materialized}
            merged.pop("art_id", None)
            merged.pop("format", None)
            resolved.append(merged)

        return resolved

    async def _infer_format_from_art_id(self, art_id: str) -> str | None:
        """Look up an artifact's type and return its canonical default format.

        Memoised across the stream so multiple draft artifacts that reference
        the same ``art_id`` only hit the DB once.
        """
        from tools.attachments.save_as_file import infer_default_format

        if not hasattr(self, "_art_id_format_cache"):
            self._art_id_format_cache: dict[str, str | None] = {}
        cache = self._art_id_format_cache
        if art_id in cache:
            return cache[art_id]

        artifact = await ArtifactService.get_artifact(art_id)

        if not artifact or artifact.conversation_id != self.conversation_id:
            cache[art_id] = None
            return None

        fmt = infer_default_format(artifact.artifact_type)
        cache[art_id] = fmt
        return fmt
