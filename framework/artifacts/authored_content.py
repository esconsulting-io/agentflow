"""Canonical preparation shared by streamed and tool-created authored artifacts."""

import asyncio
from copy import deepcopy
import json
from typing import Any

from framework.artifacts.a2mdx_components import ViewRowLimitExceeded
from framework.artifacts.data_views import VIEW_COMPONENTS, validate_view_spec
from framework.artifacts.generation_errors import ArtifactDataRecoveryRequired, AuthoredArtifactValidationError
from framework.artifacts.inline_visuals import VisualDataset
from framework.artifacts.json_contract import json_values_equal
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.report_charts import ReportChartError, prepare_report_charts
from framework.attachments import search_attachment_files
from framework.context.tool_context import get_tenant_context
from framework.services.artifact_service import ArtifactService
from framework.services.dataset_service import (
    DatasetSourceMismatchError,
    ResolvedDataset,
    resolve_dataset,
    resolve_datasets,
)
from framework.tools.datasets import DatasetColumn
from framework.tools.draft import validate_generated_tool_draft

ATTACHMENT_CARRIER_TYPES = frozenset({"draft_email", "draft_slack_message", "draft_meeting_invite"})
MAX_ARTIFACT_ATTACHMENTS = 100


def coalesce_draft_email_content(content: dict[str, Any]) -> dict[str, Any]:
    """Fill draft_email fields that may be omitted while the agent is composing."""
    coalesced = dict(content)
    if coalesced.get("to") in (None, ""):
        coalesced["to"] = ""
    return coalesced


class AuthoredArtifactContent:
    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id
        self._visual_datasets: dict[str, ResolvedDataset] = {}

    @staticmethod
    def normalize(name: str, content: dict[str, Any]) -> dict[str, Any]:
        return coalesce_draft_email_content(content) if name == "draft_email" else content

    async def prepare(
        self, name: str, content: dict[str, Any], *, previous: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        content = self.normalize(name, content)
        if name in VIEW_COMPONENTS:
            try:
                return await self._prepare_visual(name, content, previous=previous)
            except ArtifactDataRecoveryRequired:
                raise
            except ValueError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
        if name == "map" and content.get("schema_version") == 2:
            try:
                return await self._prepare_map(content, previous=previous)
            except ValueError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
        if name == "draft_tool":
            await asyncio.to_thread(validate_generated_tool_draft, content)
        if name in ATTACHMENT_CARRIER_TYPES:
            return await self._enrich_attachments(name, content)
        if name == "report" and isinstance(content.get("content"), str):
            try:
                previous_markdown = previous.get("content") if previous is not None else None
                return {
                    **content,
                    "content": await prepare_report_charts(
                        self.conversation_id,
                        content["content"],
                        previous_markdown=previous_markdown if isinstance(previous_markdown, str) else None,
                    ),
                }
            except ReportChartError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
        return content

    async def _prepare_visual(
        self, name: str, content: dict[str, Any], *, previous: dict[str, Any] | None
    ) -> dict[str, Any]:
        presentation = dict(content)
        if "source" in presentation:
            raise AuthoredArtifactValidationError("Visual source provenance cannot be authored")
        submitted_dataset = presentation.pop("dataset", None)
        prior_dataset = previous.get("dataset") if previous is not None else None
        if "dataset" in content and (prior_dataset is None or not json_values_equal(submitted_dataset, prior_dataset)):
            raise AuthoredArtifactValidationError("Visual dataset snapshots cannot be authored")
        has_ref, has_rows = "ref" in presentation, "rows" in presentation
        if has_ref and has_rows:
            raise AuthoredArtifactValidationError("Use exactly one visual data source: rows or ref")
        title = presentation.pop("title", None)
        if not has_ref and not has_rows:
            if prior_dataset is None:
                raise AuthoredArtifactValidationError("A visual needs rows or a conversation dataset ref")
            snapshot = VisualDataset.model_validate(prior_dataset)
            validate_view_spec(
                name,
                title,
                presentation,
                snapshot.rows,
                snapshot.columns,
                bound_by_ref=snapshot.source is not None,
                forecast_levels=snapshot.forecast_levels,
            )
            return {"title": title, **presentation, "dataset": deepcopy(prior_dataset)}
        if has_ref:
            resolved = await self._resolve_visual_ref(presentation.pop("ref"))
            try:
                validate_view_spec(
                    name,
                    title,
                    presentation,
                    resolved.dataset.rows,
                    resolved.dataset.columns,
                    bound_by_ref=True,
                    forecast_levels=resolved.forecast_levels,
                )
            except ViewRowLimitExceeded as exc:
                raise ArtifactDataRecoveryRequired(str(exc)) from exc
            dataset = self._snapshot_resolved_dataset(resolved)
        else:
            rows = presentation.pop("rows")
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise AuthoredArtifactValidationError("rows must be an array of objects")
            columns = [
                DatasetColumn(name=key, type_family=None) for key in dict.fromkeys(key for row in rows for key in row)
            ]
            validate_view_spec(name, title, presentation, rows, columns, bound_by_ref=False)
            dataset = {
                "rows": rows,
                "columns": [column.model_dump(mode="json") for column in columns],
                "total_rows": len(rows),
                "truncated": False,
            }
        return {
            "title": title,
            **presentation,
            "dataset": VisualDataset.model_validate(dataset).model_dump(mode="json"),
        }

    @staticmethod
    def _snapshot_resolved_dataset(resolved: ResolvedDataset) -> dict[str, Any]:
        return {
            "rows": resolved.dataset.rows,
            "columns": [column.model_dump(mode="json") for column in resolved.dataset.columns],
            "total_rows": len(resolved.dataset.rows),
            "truncated": resolved.truncated,
            "partial_periods": (
                {"column": resolved.partial_periods.column, "values": resolved.partial_periods.values}
                if resolved.partial_periods is not None
                else None
            ),
            "forecast_levels": resolved.forecast_levels,
            "note": resolved.note,
            "created_at": resolved.created_at.isoformat(),
            "source": {
                "cache_id": resolved.cache_id,
                "tool_name": resolved.tool_name,
                "tool_call_id": resolved.tool_call_id,
            },
        }

    async def _resolve_visual_ref(self, cache_id: Any) -> ResolvedDataset:
        if not isinstance(cache_id, str) or not cache_id.startswith("cr_") or cache_id != cache_id.strip():
            raise AuthoredArtifactValidationError("ref must be an exact cr_ dataset identifier")
        resolved = self._visual_datasets.get(cache_id)
        if resolved is None:
            try:
                resolved = await resolve_dataset(self.conversation_id, cache_id)
            except DatasetSourceMismatchError as exc:
                raise ArtifactDataRecoveryRequired(str(exc)) from exc
            except ValueError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
            if resolved is None:
                raise AuthoredArtifactValidationError("ref is not a dataset issued in this conversation")
            self._visual_datasets[cache_id] = resolved
        return resolved

    async def _prepare_map(self, content: dict[str, Any], *, previous: dict[str, Any] | None) -> dict[str, Any]:
        submitted = content.get("datasets")
        prior = previous.get("datasets", {}) if previous is not None else {}
        if not isinstance(submitted, dict) or not submitted:
            raise AuthoredArtifactValidationError("A layered map needs named datasets")
        refs = []
        for source in submitted.values():
            if isinstance(source, dict) and set(source) == {"ref"}:
                cache_id = source["ref"]
                if not isinstance(cache_id, str) or not cache_id.startswith("cr_") or cache_id != cache_id.strip():
                    raise AuthoredArtifactValidationError("ref must be an exact cr_ dataset identifier")
                if cache_id not in self._visual_datasets:
                    refs.append(cache_id)
        if refs:
            resolved = await resolve_datasets(self.conversation_id, refs)
            if any(cache_id not in resolved for cache_id in refs):
                raise AuthoredArtifactValidationError("ref is not a dataset issued in this conversation")
            self._visual_datasets.update(resolved)
        snapshots = {}
        for name, source in submitted.items():
            if not isinstance(source, dict):
                raise AuthoredArtifactValidationError("A map dataset must be an object")
            if name in prior and json_values_equal(source, prior[name]):
                snapshots[name] = deepcopy(prior[name])
                continue
            if set(source) == {"ref"}:
                resolved = await self._resolve_visual_ref(source["ref"])
                snapshot = self._snapshot_resolved_dataset(resolved)
            elif set(source) == {"rows"}:
                rows = source["rows"]
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise AuthoredArtifactValidationError("rows must be an array of objects")
                snapshot = {
                    "rows": rows,
                    "columns": [
                        DatasetColumn(name=key, type_family=None).model_dump(mode="json")
                        for key in dict.fromkeys(key for row in rows for key in row)
                    ],
                    "total_rows": len(rows),
                    "truncated": False,
                }
            else:
                raise AuthoredArtifactValidationError("Use exactly rows or ref; map snapshots cannot be authored")
            snapshots[name] = VisualDataset.model_validate(snapshot).model_dump(mode="json")
        from framework.artifacts.map_geography import geography_snapshot

        if "geography_snapshot" in content and (
            previous is None or not json_values_equal(content["geography_snapshot"], previous.get("geography_snapshot"))
        ):
            raise AuthoredArtifactValidationError("geography_snapshot is server-owned")
        boundaries = []
        for layer in content.get("layers", []):
            boundary = layer.get("boundary") if isinstance(layer, dict) else None
            if isinstance(boundary, dict) and boundary.get("kind") != "custom":
                identity = (boundary.get("dataset_id"), boundary.get("version"))
                if any(not isinstance(value, str) or not value for value in identity):
                    raise AuthoredArtifactValidationError("Registered boundaries require exact dataset_id/version")
                boundaries.append(identity)
        geography = geography_snapshot(boundaries)
        if previous is not None and isinstance(previous.get("geography_snapshot"), dict):
            prior_geography = previous["geography_snapshot"]
            if json_values_equal(prior_geography.get("datasets"), geography["datasets"]):
                geography = deepcopy(prior_geography)
        return {**content, "datasets": snapshots, "geography_snapshot": geography}

    async def _enrich_attachments(self, name: str, content: dict[str, Any]) -> dict[str, Any]:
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
        attachments = await self._auto_materialize_art_id_attachments(attachments, name)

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
