"""Canonical preparation shared by streamed and tool-created authored artifacts."""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Protocol

from agentflow_core.artifacts.a2mdx_components import ViewRowLimitExceeded
from agentflow_core.artifacts.attachment_formats import artifact_default_export_format
from agentflow_core.artifacts.data_views import validate_view_spec
from agentflow_core.artifacts.dataset_views import dataset_view_name
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.artifacts.inline_visuals import VisualDataset
from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.artifacts.reader import ArtifactReader as ArtifactService
from agentflow_core.context.tool_context import get_tenant_context
from agentflow_core.dataset_store import (
    DatasetSourceMismatchError,
    ResolvedDataset,
    resolve_dataset,
    resolve_datasets,
)
from agentflow_core.datasets import DatasetColumn
from agentflow_core.utils.startup_slot import StartupSlot
from agentflow_core.utils.validation import is_unpadded_str

MAX_ARTIFACT_ATTACHMENTS = 100


class DraftAttachments(Protocol):
    async def search_attachment_files(self, *, conversation_id: str, limit: int) -> list[dict[str, Any]]: ...

    async def materialize_artifact_attachment(
        self, *, artifact_id: str, fmt: str, conversation_id: str, tenant: str
    ) -> dict[str, Any]: ...


draft_attachments: StartupSlot[DraftAttachments] = StartupSlot(
    missing="Draft attachments require the attachment export service."
)


async def search_attachment_files(*, conversation_id: str, limit: int) -> list[dict[str, Any]]:
    """Read only the current conversation's uploads for a draft."""
    return await draft_attachments.get().search_attachment_files(conversation_id=conversation_id, limit=limit)


def _attachments_shape_error(carrier_type: str) -> str:
    return (
        f"{carrier_type} attachments must be a JSON array of attachment objects, "
        'for example [{"file_id": "...", "name": "..."}] or [{"art_id": "art_..."}]'
    )


def validate_dataset_ref(cache_id: Any) -> str:
    if not isinstance(cache_id, str) or not cache_id.startswith("cr_") or not is_unpadded_str(cache_id):
        raise AuthoredArtifactValidationError("ref must be an exact cr_ dataset identifier")
    return cache_id


def inline_rows_dataset(rows: Any) -> dict[str, Any]:
    """Snapshot authored inline rows; columns follow first appearance across rows."""
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AuthoredArtifactValidationError("rows must be an array of objects")
    return {
        "rows": rows,
        "columns": [
            DatasetColumn(name=key, type_family=None).model_dump(mode="json")
            for key in dict.fromkeys(key for row in rows for key in row)
        ],
        "total_rows": len(rows),
        "truncated": False,
    }


class AuthoredArtifactContent:
    """Per-stream preparation of authored artifact content; caches dataset, attachment and format lookups."""

    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id
        self._visual_datasets: dict[str, ResolvedDataset] = {}
        self._conversation_attachments: list[dict[str, Any]] | None = None
        self._art_id_formats: dict[str, str | None] = {}

    async def prepare(
        self, name: str, content: dict[str, Any], *, previous: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        view = dataset_view_name(name, content)
        if view is not None:
            presentation = dict(content)
            kind = presentation.pop("kind") if name == "chart" else None
            try:
                prepared = await self._prepare_visual(view, presentation, previous=previous)
                return prepared if kind is None else {"kind": kind, **prepared}
            except AuthoredArtifactValidationError:
                raise
            except ValueError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
        default = get_artifact_default(name)
        if default is None:
            return content
        if previous is None:
            server_managed = sorted(key for key in default.server_managed_content_keys if content.get(key) is not None)
            if server_managed:
                raise AuthoredArtifactValidationError(f"{', '.join(server_managed)} are set by the server; omit them")
        if default.accepts_attachments:
            content = await self._enrich_attachments(name, content)
        if default.authored_content_preparer is not None:
            content = await default.authored_content_preparer(content, previous, self)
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
            resolved = await self.resolve_dataset_ref(presentation.pop("ref"))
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
                raise AuthoredArtifactValidationError(str(exc)) from exc
            dataset = self.snapshot_resolved_dataset(resolved)
        else:
            dataset = inline_rows_dataset(presentation.pop("rows"))
            validate_view_spec(
                name,
                title,
                presentation,
                dataset["rows"],
                [DatasetColumn.model_validate(column) for column in dataset["columns"]],
                bound_by_ref=False,
            )
        return {
            "title": title,
            **presentation,
            "dataset": VisualDataset.model_validate(dataset).model_dump(mode="json"),
        }

    @staticmethod
    def snapshot_resolved_dataset(resolved: ResolvedDataset) -> dict[str, Any]:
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

    async def resolve_dataset_ref(self, cache_id: Any) -> ResolvedDataset:
        cache_id = validate_dataset_ref(cache_id)
        resolved = self._visual_datasets.get(cache_id)
        if resolved is None:
            try:
                resolved = await resolve_dataset(self.conversation_id, cache_id)
            except DatasetSourceMismatchError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
            except ValueError as exc:
                raise AuthoredArtifactValidationError(str(exc)) from exc
            if resolved is None:
                raise AuthoredArtifactValidationError("ref is not a dataset issued in this conversation")
            self._visual_datasets[cache_id] = resolved
        return resolved

    async def resolve_dataset_refs(self, cache_ids: list[str]) -> None:
        """Resolve every uncached ref in one lookup; ``resolve_dataset_ref`` then reads them from the cache."""
        missing = [cache_id for cache_id in cache_ids if cache_id not in self._visual_datasets]
        if not missing:
            return
        resolved = await resolve_datasets(self.conversation_id, missing)
        if any(cache_id not in resolved for cache_id in missing):
            raise AuthoredArtifactValidationError("ref is not a dataset issued in this conversation")
        self._visual_datasets.update(resolved)

    async def _enrich_attachments(self, name: str, content: dict[str, Any]) -> dict[str, Any]:
        """Validate, auto-materialize ``art_id``, and enrich the ``attachments`` field of a message draft.

        Three responsibilities:
          1. Accept only a list of attachment objects, or its JSON text from an XML element; anything else
             raises.
          2. Auto-materialize ``{art_id: "art_..."}`` entries into ``{file_id, ...}``
             so the LLM can attach self-generated artifacts without first calling
             ``save_as_file``.
          3. Splice in ``file_id``, ``size`` and ``type`` from the conversation upload with the attachment's
             name, for fields the attachment does not carry, so the frontend can render attachment chips with
             size + extension.
        """
        attachments = content.get("attachments")
        if attachments is None:
            return content
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments)
            except json.JSONDecodeError as exc:
                raise AuthoredArtifactValidationError(_attachments_shape_error(name)) from exc
        if not isinstance(attachments, list) or not all(isinstance(att, dict) for att in attachments):
            raise AuthoredArtifactValidationError(_attachments_shape_error(name))
        if not attachments:
            return {**content, "attachments": attachments}

        if len(attachments) > MAX_ARTIFACT_ATTACHMENTS:
            raise AuthoredArtifactValidationError(
                f"An artifact can contain at most {MAX_ARTIFACT_ATTACHMENTS} attachments"
            )
        attachments = await self._auto_materialize_art_id_attachments(attachments, name)

        # One conversation-attachment read per stream, shared by every draft that carries attachments.
        if self._conversation_attachments is None:
            self._conversation_attachments = await search_attachment_files(
                conversation_id=self.conversation_id,
                limit=100,
            )
        uploads = {upload["original_name"]: upload for upload in self._conversation_attachments}

        enriched = []
        for att in attachments:
            upload = uploads.get(att.get("name"))
            if upload is not None:
                att = {
                    **{
                        key: upload[source]
                        for key, source in (("file_id", "file_id"), ("size", "file_size"), ("type", "file_type"))
                        if upload.get(source) is not None
                    },
                    **att,
                }
            enriched.append(att)

        return {**content, "attachments": enriched}

    async def _auto_materialize_art_id_attachments(
        self, attachments: list[dict[str, Any]], carrier_type: str
    ) -> list[dict[str, Any]]:
        """Resolve ``{art_id: "art_..."}`` attachment entries into real attachments.

        The agent is allowed to emit ``<{carrier_type} attachments=[{art_id: "art_xxx"}]>``
        without first calling ``save_as_file`` — applies to every type declared with
        ``accepts_attachments=True``. We splice
        in the ``file_id``, ``name``, ``size``, and ``content_type`` produced by
        the same core materializer the tool uses. Entries that already carry
        ``file_id`` skip materialization and shed transport-only ``art_id`` / ``format`` keys.

        ``art_id`` is a structured reference. If it is malformed, cross-conversation,
        or cannot be materialized, fail finalization instead of silently saving a
        draft with the attachment removed.
        """

        tenant_id, _ = get_tenant_context()
        resolved: list[dict[str, Any]] = []
        for att in attachments:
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

            materialized = await draft_attachments.get().materialize_artifact_attachment(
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

        cache = self._art_id_formats
        if art_id in cache:
            return cache[art_id]

        # Draft carriers in extensions also substitute this lookup when testing attachments.
        artifact = await ArtifactService.get_artifact(art_id)

        if not artifact or artifact.conversation_id != self.conversation_id:
            cache[art_id] = None
            return None

        fmt = artifact_default_export_format(artifact.artifact_type)
        cache[art_id] = fmt
        return fmt
