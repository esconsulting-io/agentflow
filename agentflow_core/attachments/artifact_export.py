"""Build conversation-bound attachments from authored artifacts and tabular data."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from typing import Any

from agentflow_core.artifacts.attachment_formats import (
    artifact_export_formats,
    artifact_source_tag,
    exportable_artifact_types,
)
from agentflow_core.artifacts.authored_content import draft_attachments
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.html_sandbox_document import (
    EXPORT_SANDBOX_POLICIES,
    HtmlSandboxPolicy,
    build_sandboxed_html,
)
from agentflow_core.artifacts.reader import ArtifactReader
from agentflow_core.attachments import get_attachment_metadata, ingest_bytes, search_attachment_files
from agentflow_core.attachments.html_chart_export import html_canvas_export_source
from agentflow_core.attachments.html_pdf_export import html_to_pdf
from agentflow_core.attachments.saved_file import SavedFileResult
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.spreadsheets.export import escape_spreadsheet_formula, workbook_csv, workbook_xlsx
from agentflow_core.utils.validation import trimmed_str_or_none

logger = get_logger()
_TOOL_NAME = "save_as_file"

_DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PDF_CONTENT_TYPE = "application/pdf"
_XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_HTML_CONTENT_TYPE = "text/html"
_CSV_CONTENT_TYPE = "text/csv"
_MP3_FILE_TYPE = ".mp3"
_MP3_CONTENT_TYPE = "audio/mpeg"
_MAX_TABULAR_EXPORT_ROWS = 50000
_MAX_TABULAR_EXPORT_CELLS = 500000


def _fallback_title(artifact_type: str, *, default: str | None = None) -> str:
    """Resolve the human-readable fallback title for an artifact type.

    Looks up the artifact's catalog ``label`` so the title can't drift from
    the artifact registration. If the artifact isn't registered, falls back
    to ``default`` when supplied; otherwise raises — the dispatcher only
    routes known types here, so a miss without a default means the registry
    is out of sync.
    """
    registered = get_artifact_default(artifact_type)
    if registered is not None:
        return registered.label
    if default is not None:
        return default
    raise ToolError(
        f"Artifact type '{artifact_type}' has no registered default; cannot resolve fallback title.",
        tool_name=_TOOL_NAME,
    )


def _clean_title(raw: Any, fallback: str) -> str:
    """Return ``raw.strip()`` when it's a non-blank string, else ``fallback``.

    Centralizes the "non-empty string title or fallback" pattern that recurs
    across every artifact materializer.
    """
    return trimmed_str_or_none(raw) or fallback


async def materialize_artifact_attachment(
    *,
    artifact_id: str,
    fmt: str,
    conversation_id: str,
    tenant: str,
    sheet_name: str | None = None,
) -> dict[str, Any]:
    """Materialize an ``art_xxx`` reference into a downloadable attachment.

    Shared core for ``save_as_file`` (when the agent calls the tool) and the
    draft_email artifact middleware (which auto-attaches bare ``{art_id: ...}``
    entries on the agent's behalf). Returns ``{file_id, name, size, content_type}``.

    Raises ``ToolError`` for unknown / cross-conversation artifacts and for
    illegal ``(artifact_type, fmt)`` pairs.
    """
    if not artifact_id.startswith("art_"):
        raise ToolError(
            f"materialize_artifact_attachment requires an art_xxx ref, got '{artifact_id}'.",
            tool_name=_TOOL_NAME,
        )
    if sheet_name is not None and fmt != "csv":
        raise ToolError("sheet_name is only supported for spreadsheet CSV exports.", tool_name=_TOOL_NAME)

    existing_file = await _build_existing_artifact_file(
        artifact_id,
        fmt,
        conversation_id=conversation_id,
        tenant=tenant,
    )
    if existing_file is not None:
        logger.info(
            "Resolved artifact to existing attachment file",
            event="attachment.save_as_file.existing_file",
            data={"ref": artifact_id, "format": fmt, "file_id": existing_file["file_id"]},
        )
        return SavedFileResult(**existing_file).model_dump()

    content_bytes, filename, content_type, artifact_type = await _build_from_artifact(
        artifact_id, fmt, conversation_id=conversation_id, tenant=tenant, sheet_name=sheet_name
    )
    source = artifact_source_tag(artifact_type, fmt)
    agent_id = get_agent_id() or "universal"

    result = await ingest_bytes(
        content_bytes=content_bytes,
        filename=filename,
        content_type=content_type,
        agent_id=agent_id,
        conversation_id=conversation_id,
        tenant=tenant,
        source=source,
    )

    logger.info(
        "Saved attachment as file",
        event="attachment.save_as_file.complete",
        data={
            "ref": artifact_id,
            "format": fmt,
            "source": source,
            "file_id": result["file_id"],
            "size": result["size"],
        },
    )
    return SavedFileResult(**result).model_dump()


async def _build_existing_artifact_file(
    artifact_id: str,
    fmt: str,
    *,
    conversation_id: str,
    tenant: str,
) -> dict[str, Any] | None:
    """Return existing attachment metadata for artifact types that already store a file."""
    if fmt != "mp3":
        return None

    artifact = await ArtifactReader.get_artifact(artifact_id)
    if not artifact:
        raise ToolError(f"Artifact '{artifact_id}' not found.", tool_name=_TOOL_NAME)
    if artifact.conversation_id != conversation_id:
        raise ToolError(f"Artifact '{artifact_id}' not found.", tool_name=_TOOL_NAME)
    if artifact.artifact_type != "podcast_episode":
        return None

    content = artifact.content if isinstance(artifact.content, dict) else {}
    file_id = content.get("audio_file_id")
    if not isinstance(file_id, str) or not file_id or file_id != file_id.strip():
        raise ToolError("Podcast episode has no generated MP3 to attach.", tool_name=_TOOL_NAME)
    attachment = await get_attachment_metadata(file_id, tenant=tenant)
    if not attachment or attachment.get("conversation_id") != conversation_id:
        raise ToolError(
            "Podcast episode MP3 attachment is unavailable. Regenerate the podcast audio.",
            tool_name=_TOOL_NAME,
        )
    content_type = attachment.get("content_type") or content.get("audio_content_type") or _MP3_CONTENT_TYPE
    if attachment.get("file_type") != _MP3_FILE_TYPE or content_type != _MP3_CONTENT_TYPE:
        raise ToolError(
            "Podcast episode MP3 attachment has an unexpected content type. Regenerate the podcast audio.",
            tool_name=_TOOL_NAME,
        )
    title = _clean_title(content.get("title"), _fallback_title("podcast_episode"))
    name = str(content.get("audio_filename") or f"{_slugify(title)}.mp3")
    size = content.get("size_bytes")
    return {
        "file_id": file_id,
        "name": str(attachment.get("original_name") or name),
        "size": int(attachment.get("file_size") or size or 0),
        "content_type": content_type,
    }


async def _build_from_artifact(
    artifact_id: str,
    fmt: str,
    *,
    conversation_id: str,
    tenant: str,
    sheet_name: str | None = None,
) -> tuple[bytes, str, str, str]:
    """Resolve an art_xxx ref. Returns (bytes, filename, content_type, artifact_type)."""

    artifact = await ArtifactReader.get_artifact(artifact_id)
    if not artifact:
        raise ToolError(f"Artifact '{artifact_id}' not found.", tool_name=_TOOL_NAME)
    if artifact.conversation_id != conversation_id:
        raise ToolError(f"Artifact '{artifact_id}' not found.", tool_name=_TOOL_NAME)

    artifact_type = artifact.artifact_type
    if sheet_name is not None and (artifact_type != "spreadsheet" or fmt != "csv"):
        raise ToolError("sheet_name is only supported for spreadsheet CSV exports.", tool_name=_TOOL_NAME)
    allowed = artifact_export_formats(artifact_type)
    if not allowed:
        raise ToolError(
            f"Artifact type '{artifact_type}' cannot be saved as a file. "
            f"Supported types: {list(exportable_artifact_types())}.",
            tool_name=_TOOL_NAME,
        )
    if fmt not in allowed:
        legal = ", ".join(f"{artifact_type}+{f}" for f in sorted(allowed))
        raise ToolError(
            f"Format '{fmt}' is not valid for artifact_type '{artifact_type}'. Legal pairs: {legal}.",
            tool_name=_TOOL_NAME,
        )

    content = artifact.content if isinstance(artifact.content, dict) else {}

    if artifact_type == "report":
        if fmt == "pdf":
            bytes_, name, ctype = await _build_report_pdf(content, tenant=tenant, conversation_id=conversation_id)
        else:
            bytes_, name, ctype = await _build_report_docx(content, tenant=tenant, conversation_id=conversation_id)
    elif artifact_type == "spreadsheet":
        try:
            bytes_ = workbook_csv(content, sheet_name=sheet_name) if fmt == "csv" else workbook_xlsx(content)
        except ValueError as exc:
            raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc
        title = f"{content['title']}-{sheet_name}" if sheet_name is not None else content["title"]
        name = f"{_slugify(title)}.{fmt}"
        ctype = _CSV_CONTENT_TYPE if fmt == "csv" else _XLSX_CONTENT_TYPE
    elif artifact_type == "magazine" and fmt == "pdf":
        title = _clean_title(content.get("title"), _fallback_title(artifact_type))
        bytes_ = await html_to_pdf(content.get("html", ""))
        name, ctype = f"{_slugify(title)}.pdf", _PDF_CONTENT_TYPE
    elif fmt == "html":
        if artifact_type == "html_canvas":
            try:
                html = await html_canvas_export_source(
                    content.get("html", ""), artifact.state, conversation_id=conversation_id, tenant=tenant
                )
            except ValueError as exc:
                raise ToolError(str(exc), tool_name=_TOOL_NAME, is_retryable=False) from exc
            content = {**content, "html": html}
        bytes_, name, ctype = _build_html_artifact(
            content, fallback_title=_fallback_title(artifact_type), policy=EXPORT_SANDBOX_POLICIES[artifact_type]
        )
    elif artifact_type in {"records_table", "warehouse_query_result"}:
        bytes_, name, ctype = await asyncio.to_thread(
            render_query_result,
            content,
            fmt,
            fallback_title=_clean_title(content.get("title"), _fallback_title(artifact_type)),
        )
    else:
        # Defensive — the declared export policy and materializers must stay in sync.
        raise ToolError(f"No file builder wired for artifact_type '{artifact_type}'.", tool_name=_TOOL_NAME)

    return bytes_, name, ctype, artifact_type


async def _build_report_docx(
    content: dict[str, Any],
    *,
    tenant: str,
    conversation_id: str | None = None,
) -> tuple[bytes, str, str]:

    from agentflow_core.attachments.docx_export import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: the DOCX renderer loads only when a report is exported as DOCX
        markdown_to_docx,
    )

    title, markdown_text = _report_content(content)
    docx_bytes = await markdown_to_docx(markdown_text, title=title, tenant=tenant, conversation_id=conversation_id)
    return docx_bytes, f"{_slugify(title)}.docx", _DOCX_CONTENT_TYPE


async def _build_report_pdf(
    content: dict[str, Any],
    *,
    tenant: str,
    conversation_id: str | None = None,
) -> tuple[bytes, str, str]:

    from agentflow_core.attachments.pdf_export import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: the PDF renderer loads only when a report is exported as PDF
        markdown_to_pdf,
    )

    title, markdown_text = _report_content(content)
    pdf_bytes = await markdown_to_pdf(markdown_text, title=title, tenant=tenant, conversation_id=conversation_id)
    return pdf_bytes, f"{_slugify(title)}.pdf", _PDF_CONTENT_TYPE


def _report_content(content: dict[str, Any]) -> tuple[str, str]:
    """Validate report content and return ``(title, markdown_body)``.

    Title falls back to the ``report`` artifact's catalog label when missing.
    Empty markdown bodies fail loud — silently producing an empty file would
    mask a corrupted artifact.
    """
    title = _clean_title(content.get("title"), _fallback_title("report"))
    markdown_text = content.get("content")
    if not isinstance(markdown_text, str) or not markdown_text.strip():
        raise ToolError("Report artifact has no content to materialize.", tool_name=_TOOL_NAME)
    return title, markdown_text


def _build_html_artifact(
    content: dict[str, Any], *, fallback_title: str, policy: HtmlSandboxPolicy
) -> tuple[bytes, str, str]:
    """Materialize an HTML artifact as a standalone file that keeps the chat renderer's sandbox."""
    html = content.get("html")
    if not isinstance(html, str) or not html.strip():
        raise ToolError(f"{fallback_title} artifact has no html to materialize.", tool_name=_TOOL_NAME)

    title = _clean_title(content.get("title"), fallback_title)
    return build_sandboxed_html(html, policy).encode("utf-8"), f"{_slugify(title)}.html", _HTML_CONTENT_TYPE


def render_query_result(data: dict[str, Any], fmt: str, *, fallback_title: str) -> tuple[bytes, str, str]:
    """Render warehouse query result data (records + fields) as CSV or XLSX."""
    records = data.get("records")
    if not isinstance(records, list):
        raise ToolError(
            "Cached query result has no 'records' array — only tabular results can be materialized.",
            tool_name=_TOOL_NAME,
        )
    if len(records) > _MAX_TABULAR_EXPORT_ROWS:
        raise ToolError(
            f"Tabular export has {len(records):,} rows; maximum is {_MAX_TABULAR_EXPORT_ROWS:,}. "
            "Re-run the query with a smaller limit before saving it as a file.",
            tool_name=_TOOL_NAME,
        )

    raw_fields = data.get("fields")
    if isinstance(raw_fields, list) and raw_fields:
        fields = [str(f) for f in raw_fields]
    elif records and isinstance(records[0], dict):
        fields = [str(k) for k in records[0]]
    else:
        raise ToolError(
            "Cached query result has no usable column names (need 'fields' or non-empty record dicts).",
            tool_name=_TOOL_NAME,
        )
    if len(records) * len(fields) > _MAX_TABULAR_EXPORT_CELLS:
        raise ToolError(
            f"Tabular export has {len(records) * len(fields):,} cells; maximum is "
            f"{_MAX_TABULAR_EXPORT_CELLS:,}. Re-run the query with fewer rows or columns.",
            tool_name=_TOOL_NAME,
        )

    rows = [_row_values(record, fields) for record in records]
    escaped_fields = [escape_spreadsheet_formula(field) for field in fields]
    escaped_rows = [[escape_spreadsheet_formula(value) for value in row] for row in rows]
    title_slug = _slugify(fallback_title) or "query-result"

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(escaped_fields)
        writer.writerows(escaped_rows)
        return buf.getvalue().encode("utf-8"), f"{title_slug}.csv", _CSV_CONTENT_TYPE

    if fmt == "xlsx":
        from openpyxl import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: openpyxl loads only when an xlsx export runs
            Workbook,
        )

        wb = Workbook()
        ws = wb.active
        if ws is None:
            raise ToolError("Failed to create XLSX workbook.", tool_name=_TOOL_NAME)
        ws.title = "Results"
        ws.append(escaped_fields)
        for row in escaped_rows:
            ws.append(row)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue(), f"{title_slug}.xlsx", _XLSX_CONTENT_TYPE

    # Defensive — outer router only ever calls us with csv / xlsx.
    raise ToolError(f"Unsupported tabular format '{fmt}'.", tool_name=_TOOL_NAME)


def _row_values(record: Any, fields: list[str]) -> list[Any]:
    """Project a single record into ``fields`` order. Non-scalars become JSON strings.

    Records may be dicts (the typical execute_sql shape) or lists already
    in column order. Nested values are stringified so CSV/XLSX writers don't
    choke on them.
    """
    if isinstance(record, dict):
        values = [record.get(f) for f in fields]
    elif isinstance(record, (list, tuple)):
        values = list(record)
    else:
        raise ToolError(
            f"Cached record is neither a dict nor a list (got {type(record).__name__}); cannot tabulate.",
            tool_name=_TOOL_NAME,
        )

    row: list[Any] = []
    for value in values:
        if value is None or isinstance(value, (str, int, float, bool)):
            row.append(value)
        else:
            row.append(json.dumps(value, default=str))
    return row


_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify(value: str) -> str:
    """Reduce a title to a filesystem-safe slug. Always returns a non-empty string."""
    cleaned = _SLUG_RE.sub("-", value).strip("-_.")
    return cleaned or "attachment"


class _DraftAttachments:
    search_attachment_files = staticmethod(search_attachment_files)

    @staticmethod
    async def materialize_artifact_attachment(
        *, artifact_id: str, fmt: str, conversation_id: str, tenant: str
    ) -> dict[str, Any]:
        return await materialize_artifact_attachment(
            artifact_id=artifact_id, fmt=fmt, conversation_id=conversation_id, tenant=tenant
        )


draft_attachments.set(_DraftAttachments())
