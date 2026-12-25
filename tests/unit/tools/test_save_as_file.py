"""Tests for the save_as_file tool.

Verifies the end-to-end conversion pipeline for self-generated artifacts and
cached query results into attachable file_ids, including:
    - Round-trip: bytes written by ingest_bytes can be re-read via fetch_attachment_bytes.
    - Format/type routing (legal pairs accepted, illegal pairs rejected).
    - Tenant context plumbing (explicit tenant overrides ContextVar).
    - Failure modes: missing artifact, missing cache entry, non-tabular cache.
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
from typing import Any
from unittest.mock import AsyncMock, patch

import html5lib
from openpyxl import load_workbook
import pytest

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.attachment_formats import artifact_default_export_format
from agentflow_core.artifacts.reader import ArtifactReader
from agentflow_core.attachments import artifact_export, ingestion as ingestion_module
from agentflow_core.bundled.tools.attachments import save_as_file as save_as_file_module
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.tools.runtime_context import build_tool_runtime_context

pytestmark = [pytest.mark.asyncio]

_STATIC_CANVAS_CSP = (
    "default-src 'none'; base-uri 'none'; object-src 'none'; frame-src about:; form-action 'none'; "
    "style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com data:; "
    "script-src 'none'; img-src data: blob:; media-src data: blob:; connect-src 'none'"
)
_SCRIPTED_CANVAS_CSP = _STATIC_CANVAS_CSP.replace("script-src 'none'", "script-src 'unsafe-inline'")
_MAGAZINE_CSP = (
    "default-src 'none'; base-uri 'none'; object-src 'none'; frame-src about:; form-action 'none'; "
    "style-src 'unsafe-inline' https:; font-src https: data:; script-src 'unsafe-inline'; img-src data: blob: https:; "
    "media-src data: blob:; connect-src 'none'"
)


def _assert_sandboxed_export(exported: bytes, *, html: str, csp: str, sandbox: str) -> None:
    """The exported file renders ``html`` only inside a CSP-bound sandboxed child frame."""
    document = exported.decode("utf-8")
    meta = f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
    assert document.startswith(f"<!doctype html><html><head>{meta}")
    tree = html5lib.parse(document, namespaceHTMLElements=False)
    frames = tree.findall(".//iframe")
    assert len(frames) == 1
    assert frames[0].get("sandbox") == sandbox
    assert frames[0].get("srcdoc") == f"<!doctype html><html><head>{meta}{html}"
    assert html not in document
    assert tree.find(".//body").text in (None, "")


# ----- in-memory S3 / DB doubles ----------------------------------------------


class _MemoryS3:
    """Stand-in for the S3 service backing the attachments table.

    Captures bytes uploaded via ``upload_file`` (which reads the temp file the
    ingestion layer writes) so the round-trip test can verify bytes equality.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    async def upload_file(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,  # noqa: ARG002 - matches real signature
        content_type: str | None = None,  # noqa: ARG002 - matches real signature
    ) -> str:
        with open(local_file_path, "rb") as fh:
            payload = fh.read()
        s3_key = "/".join([file_type, *(p for p in path_parts if p)])
        self.objects[s3_key] = payload
        return s3_key

    async def download_file(
        self,
        s3_key: str,
        local_file_path: str | None = None,  # noqa: ARG002 - matches real signature
        return_content: bool = False,
    ) -> Any:
        if not return_content:
            raise NotImplementedError("test stub only supports return_content=True")
        try:
            return self.objects[s3_key]
        except KeyError as exc:
            raise FileNotFoundError(s3_key) from exc

    async def delete_file(self, s3_key: str) -> bool:
        self.deleted.append(s3_key)
        return self.objects.pop(s3_key, None) is not None


class _MemoryAttachmentDB:
    """Captures AttachmentData rows and serves them back for fetch round-trips."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def create_attachment(self, attachment_data: Any) -> Any:
        self.rows[attachment_data.id] = attachment_data
        return attachment_data

    async def get_attachment(self, file_id: str) -> Any | None:
        return self.rows.get(file_id)

    async def search_attachments(
        self,
        query: str = "",  # noqa: ARG002 - matches real signature
        file_type: str | None = None,  # noqa: ARG002 - matches real signature
        conversation_id: str | None = None,
        limit: int = 100,
        source: str | None = None,
        content_hash: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
    ) -> list[Any]:
        matches = [
            row
            for row in self.rows.values()
            if (conversation_id is None or row.conversation_id == conversation_id)
            and (source is None or (row.metadata or {}).get("source") == source)
            and (content_hash is None or (row.metadata or {}).get("content_hash") == content_hash)
            and (filename is None or row.filename == filename)
            and (content_type is None or row.content_type == content_type)
        ]
        return matches[:limit]


def _noop_async_ctx(_tenant: str):
    """Replacement for ``tenant_context`` that does nothing (no DB pool needed)."""
    import contextlib

    @contextlib.asynccontextmanager
    async def _ctx():
        yield

    return _ctx()


@pytest.fixture
def memory_attachments(monkeypatch: pytest.MonkeyPatch) -> tuple[_MemoryS3, _MemoryAttachmentDB]:
    """Wire ``ingest_bytes`` + ``fetch_attachment_bytes`` to in-memory doubles."""
    s3 = _MemoryS3()
    db = _MemoryAttachmentDB()

    async def _fake_get_database():
        return db

    monkeypatch.setattr(ingestion_module, "AttachmentStore", lambda db: db)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: s3)
    monkeypatch.setattr("agentflow_core.database.connection.get_database", _fake_get_database)
    # ingest_bytes calls save_attachment_metadata, which imports get_database
    # lazily; the patch above covers it. _optional_tenant_context calls
    # framework.database.connection.tenant_context, which we want to remain a
    # no-op so we don't touch real DB pools.
    monkeypatch.setattr("agentflow_core.database.connection.tenant_context", _noop_async_ctx)
    return s3, db


# ----- test helpers -----------------------------------------------------------


def _make_artifact(
    artifact_type: str,
    content: dict[str, Any],
    *,
    conversation_id: str = "conv-test",
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=f"art_{artifact_type}_test",
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content,
        state={},
        created_by_part_id="part-test",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


def _patch_tool_context(monkeypatch: pytest.MonkeyPatch, *, tenant: str = "tenant-a") -> None:
    monkeypatch.setattr(save_as_file_module, "get_tenant_id", lambda: tenant)
    monkeypatch.setattr(save_as_file_module, "get_agent_id", lambda: "agent-a")
    monkeypatch.setattr(artifact_export, "get_agent_id", lambda: "agent-a")
    monkeypatch.setattr(
        ArtifactService,
        "create_artifact",
        AsyncMock(return_value=_make_artifact("saved_file", {})),
    )


async def _save(*, ref: str, format: str, conversation_id: str | None = "conv-test") -> dict[str, Any]:
    return await save_as_file_module.save_as_file(
        ref=ref,
        format=format,
        runtime=build_tool_runtime_context(
            call_id="call_save_as_file",
            conversation_id=conversation_id,
            message_id="part-test",
        ),
    )


# ----- round-trip tests -------------------------------------------------------


@pytest.mark.parametrize("output_format", ["xlsx", "csv"])
async def test_spreadsheet_saved_file_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
    output_format: str,
) -> None:
    from agentflow_core.spreadsheets.engine import prepare_spreadsheet

    _patch_tool_context(monkeypatch)
    content = await prepare_spreadsheet(
        {
            "title": "Revenue model",
            "sheets": [
                {"name": "Inputs", "cells": {"A1": {"value": 25}}},
                {"name": "Forecast", "cells": {"A1": {"formula": "=Inputs!A1*10"}}},
            ],
        }
    )
    artifact = _make_artifact("spreadsheet", content)
    monkeypatch.setattr(ArtifactReader, "get_artifact", AsyncMock(return_value=artifact))
    result = await save_as_file_module.save_as_file(
        ref=artifact.id,
        format=output_format,
        sheet_name="Forecast" if output_format == "csv" else None,
        runtime=build_tool_runtime_context(
            call_id="call_save_workbook",
            conversation_id="conv-test",
            message_id="part-test",
        ),
    )
    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    if output_format == "csv":
        assert fetched == b"250.0\r\n"
        assert result["name"] == "Revenue-model-Forecast.csv"
        assert result["content_type"] == "text/csv"
    else:
        reopened = load_workbook(io.BytesIO(fetched), data_only=True)
        assert reopened.sheetnames == ["Inputs", "Forecast"]
        assert reopened["Forecast"]["A1"].value == 250
        assert load_workbook(io.BytesIO(fetched))["Forecast"]["A1"].value == "=Inputs!A1*10"
        assert result["name"] == "Revenue-model.xlsx"
    assert result["size"] == len(fetched)
    assert result["artifact_ids"] == ["art_saved_file_test"]
    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == f"spreadsheet_{output_format}"
    assert db.rows[result["file_id"]].conversation_id == "conv-test"


async def test_report_docx_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact("report", {"title": "Quarterly Update", "content": "# Hello\n\nWorld."})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref="art_report_test",
            format="docx",
        )

    assert result["name"] == "Quarterly-Update.docx"
    assert result["content_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert result["size"] > 0

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    assert fetched.startswith(b"PK")  # DOCX is a zip
    assert len(fetched) == result["size"]

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "report_docx"
    assert result["artifact_ids"] == ["art_saved_file_test"]
    ArtifactService.create_artifact.assert_awaited_once_with(
        conversation_id="conv-test",
        artifact_type="saved_file",
        content={key: result[key] for key in ("file_id", "name", "size", "content_type")},
        created_by_part_id="part-test",
    )


async def test_report_pdf_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "report",
        {
            "title": "Quarterly Update",
            # Markdown elements all PDF path needs to handle: heading, paragraph,
            # bold, list, table, code.
            "content": (
                "# Heading\n\n"
                "Intro **bold** sentence.\n\n"
                "- bullet a\n- bullet b\n\n"
                "| col1 | col2 |\n|------|------|\n| 1 | 2 |\n\n"
                "```\nfenced code\n```\n"
            ),
        },
    )

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref="art_report_test",
            format="pdf",
        )

    assert result["name"] == "Quarterly-Update.pdf"
    assert result["content_type"] == "application/pdf"
    assert result["size"] > 0

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    assert fetched.startswith(b"%PDF")  # PDF magic bytes
    assert len(fetched) == result["size"]

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "report_pdf"


async def test_magazine_html_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    html = "<!DOCTYPE html><html><body>Hello</body></html>"
    artifact = _make_artifact("magazine", {"html": html, "title": "Spring Magazine"})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref="art_magazine_test",
            format="html",
        )

    assert result["name"] == "Spring-Magazine.html"
    assert result["content_type"] == "text/html"

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    _assert_sandboxed_export(fetched, html=html, csp=_MAGAZINE_CSP, sandbox="allow-scripts")


async def test_magazine_pdf_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    from agentflow_core.utils import pdf_pages

    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "magazine",
        {
            "html": "<style>@page { size: 16in 9in; margin: 0 }</style><h1>Meeting review</h1>",
            "title": "Meeting review",
        },
    )
    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(ref="art_magazine_test", format="pdf")

    assert result["name"] == "Meeting-review.pdf"
    assert result["content_type"] == "application/pdf"
    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    with pdf_pages.open_pdf(fetched) as document:
        assert len(document) == 1
        assert document[0].get_size() == (1152.0, 648.0)
        assert "Meeting review" in pdf_pages.page_text(document[0])
    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "magazine_pdf"


@pytest.mark.parametrize(
    ("artifact_type", "title", "expected_source", "csp", "sandbox"),
    [
        ("html_canvas", "Renewal Snapshot", "html_canvas_html", _STATIC_CANVAS_CSP, ""),
        ("motion_html_canvas", "Motion Brief", "motion_html_canvas_html", _SCRIPTED_CANVAS_CSP, "allow-scripts"),
    ],
)
async def test_html_canvas_artifacts_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
    artifact_type: str,
    title: str,
    expected_source: str,
    csp: str,
    sandbox: str,
) -> None:
    _patch_tool_context(monkeypatch)
    html = "<!DOCTYPE html><html><body>Canvas</body></html>"
    artifact = _make_artifact(artifact_type, {"html": html, "title": title})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref=f"art_{artifact_type}_test",
            format="html",
        )

    assert result["name"] == f"{title.replace(' ', '-')}.html"
    assert result["content_type"] == "text/html"

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    _assert_sandboxed_export(fetched, html=html, csp=csp, sandbox=sandbox)

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == expected_source


async def test_podcast_episode_mp3_returns_existing_attachment_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "podcast_episode",
        {
            "title": "Renewal Briefing",
            "audio_file_id": "file-podcast",
            "audio_filename": "Renewal-Briefing.mp3",
            "audio_content_type": "audio/mpeg",
            "size_bytes": 4096,
        },
    )

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        patch.object(
            artifact_export,
            "get_attachment_metadata",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "original_name": "Renewal-Briefing.mp3",
                    "file_type": ".mp3",
                    "content_type": "audio/mpeg",
                    "file_size": 4096,
                    "conversation_id": "conv-test",
                }
            ),
        ),
        patch.object(artifact_export, "ingest_bytes", new=AsyncMock()) as ingest_bytes,
    ):
        result = await _save(
            ref="art_podcast_episode_test",
            format="mp3",
        )

    assert result == {
        "file_id": "file-podcast",
        "name": "Renewal-Briefing.mp3",
        "size": 4096,
        "content_type": "audio/mpeg",
        "artifact_ids": ["art_saved_file_test"],
        "display": '<artifact ref="art_saved_file_test" />',
    }
    ingest_bytes.assert_not_awaited()


async def test_podcast_episode_mp3_rejects_stale_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "podcast_episode",
        {
            "title": "Renewal Briefing",
            "audio_file_id": "file-podcast",
            "audio_filename": "Renewal-Briefing.mp3",
            "audio_content_type": "audio/mpeg",
            "size_bytes": 4096,
        },
    )

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        patch.object(
            artifact_export,
            "get_attachment_metadata",
            new=AsyncMock(return_value={"file_id": "file-podcast", "conversation_id": "conv-other"}),
        ),
        pytest.raises(ToolError, match="MP3 attachment is unavailable"),
    ):
        await _save(
            ref="art_podcast_episode_test",
            format="mp3",
        )


async def test_podcast_episode_mp3_rejects_non_mp3_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "podcast_episode",
        {
            "title": "Renewal Briefing",
            "audio_file_id": "file-podcast",
            "audio_filename": "Renewal-Briefing.mp3",
            "audio_content_type": "audio/mpeg",
            "size_bytes": 4096,
        },
    )

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        patch.object(
            artifact_export,
            "get_attachment_metadata",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "original_name": "Renewal-Briefing.pdf",
                    "file_type": ".pdf",
                    "content_type": "application/pdf",
                    "file_size": 4096,
                    "conversation_id": "conv-test",
                }
            ),
        ),
        pytest.raises(ToolError, match="unexpected content type"),
    ):
        await _save(
            ref="art_podcast_episode_test",
            format="mp3",
        )


async def test_podcast_episode_mp3_rejects_mismatched_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "podcast_episode",
        {
            "title": "Renewal Briefing",
            "audio_file_id": "file-podcast",
            "audio_filename": "Renewal-Briefing.mp3",
            "audio_content_type": "audio/mpeg",
            "size_bytes": 4096,
        },
    )

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        patch.object(
            artifact_export,
            "get_attachment_metadata",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "original_name": "Renewal-Briefing.mp3",
                    "file_type": ".mp3",
                    "content_type": "application/pdf",
                    "file_size": 4096,
                    "conversation_id": "conv-test",
                }
            ),
        ),
        pytest.raises(ToolError, match="unexpected content type"),
    ):
        await _save(
            ref="art_podcast_episode_test",
            format="mp3",
        )


async def test_cached_query_result_csv_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    cache_payload = {
        "records": [
            {"name": "Acme", "arr": 1000, "tags": ["enterprise", "active"]},
            {"name": "Globex", "arr": 500, "tags": ["pilot"]},
        ],
        "fields": ["name", "arr", "tags"],
        "total": 2,
    }
    with patch.object(
        save_as_file_module,
        "cached_tool_result_for_export",
        new=AsyncMock(return_value=cache_payload),
    ):
        result = await _save(
            ref="cr_111111111111",
            format="csv",
        )

    assert result["name"].endswith(".csv")
    assert result["content_type"] == "text/csv"

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    text = fetched.decode("utf-8")
    # csv module writes \r\n line terminators by default
    lines = text.strip().splitlines()
    assert lines[0] == "name,arr,tags"
    assert lines[1] == 'Acme,1000,"[""enterprise"", ""active""]"'
    assert lines[2] == 'Globex,500,"[""pilot""]"'

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "cache_csv"


async def test_cached_query_result_xlsx_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    cache_payload = {
        "records": [{"id": 1, "name": "Acme"}, {"id": 2, "name": "Globex"}],
        "fields": ["id", "name"],
        "total": 2,
    }
    with patch.object(
        save_as_file_module,
        "cached_tool_result_for_export",
        new=AsyncMock(return_value=cache_payload),
    ):
        result = await _save(
            ref="cr_111111111111",
            format="xlsx",
        )

    assert result["name"].endswith(".xlsx")
    assert result["content_type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    wb = load_workbook(io.BytesIO(fetched))
    ws = wb.active
    assert ws is not None
    rows = [list(row) for row in ws.iter_rows(values_only=True)]
    assert rows == [["id", "name"], [1, "Acme"], [2, "Globex"]]


async def test_warehouse_artifact_csv_uses_warehouse_source_tag(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Warehouse artifacts and cache entries both serialize tabular data, but
    they came from different surfaces — keep the source tags distinct so
    downstream cleanup tooling can pick which class to sweep."""
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(
        "warehouse_query_result",
        {
            "title": "Top Accounts",
            "records": [{"name": "Acme", "arr": 1000}],
            "fields": ["name", "arr"],
            "total": 1,
        },
    )

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref="art_warehouse_query_result_test",
            format="csv",
        )

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "warehouse_query_result_csv"


# ----- invalid combos ---------------------------------------------------------


async def test_report_html_combo_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact("report", {"title": "X", "content": "y"})

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        pytest.raises(ToolError, match="Format 'html' is not valid for artifact_type 'report'"),
    ):
        await _save(
            ref="art_report_test",
            format="html",
        )

    s3, db = memory_attachments
    assert s3.objects == {}
    assert db.rows == {}


async def test_magazine_docx_combo_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact("magazine", {"html": "<html></html>"})

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        pytest.raises(ToolError, match="Format 'docx' is not valid for artifact_type 'magazine'"),
    ):
        await _save(
            ref="art_magazine_test",
            format="docx",
        )


async def test_cache_id_html_combo_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)

    with pytest.raises(ToolError, match="not valid for cached query results"):
        await _save(
            ref="cr_111111111111",
            format="html",
        )

    s3, db = memory_attachments
    assert s3.objects == {}
    assert db.rows == {}


# ----- missing references -----------------------------------------------------


async def test_unknown_artifact_id_raises_no_upload(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=None)),
        pytest.raises(ToolError, match="Artifact 'art_missing' not found"),
    ):
        await _save(
            ref="art_missing",
            format="docx",
        )

    s3, db = memory_attachments
    assert s3.objects == {}
    assert db.rows == {}


@pytest.mark.parametrize(("kind", "fmt"), [("report", "docx"), ("magazine", "pdf")])
async def test_artifact_from_another_conversation_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
    kind: str,
    fmt: str,
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact(kind, {"title": "Private", "content": "secret"}, conversation_id="conv-other")

    with (
        patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)),
        pytest.raises(ToolError, match="Artifact 'art_report_test' not found"),
    ):
        await _save(
            ref="art_report_test",
            format=fmt,
        )

    s3, db = memory_attachments
    assert s3.objects == {}
    assert db.rows == {}


async def test_unknown_cache_id_raises_no_upload(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with (
        patch.object(
            save_as_file_module,
            "cached_tool_result_for_export",
            new=AsyncMock(
                side_effect=ToolError(
                    "Cached result 'cr_222222222222' was not found",
                    tool_name="get_cached_result",
                    error_type="CachedResultNotFound",
                )
            ),
        ),
        pytest.raises(ToolError, match="Cached result 'cr_222222222222' was not found"),
    ):
        await _save(
            ref="cr_222222222222",
            format="csv",
        )

    s3, db = memory_attachments
    assert s3.objects == {}
    assert db.rows == {}


async def test_non_tabular_cache_raises(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with (
        patch.object(
            save_as_file_module,
            "cached_tool_result_for_export",
            new=AsyncMock(return_value={"summary": "nope"}),
        ),
        pytest.raises(ToolError, match="no 'records' array"),
    ):
        await _save(
            ref="cr_111111111111",
            format="csv",
        )


async def test_tabular_cache_export_rejects_excessive_rows(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    cache_payload = {
        "records": [{"id": i} for i in range(artifact_export._MAX_TABULAR_EXPORT_ROWS + 1)],
        "fields": ["id"],
    }
    with (
        patch.object(
            save_as_file_module,
            "cached_tool_result_for_export",
            new=AsyncMock(return_value=cache_payload),
        ),
        pytest.raises(ToolError, match="maximum is 50,000"),
    ):
        await _save(
            ref="cr_333333333333",
            format="csv",
        )


async def test_unknown_ref_prefix_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with pytest.raises(ToolError, match="Unrecognized ref"):
        await _save(
            ref="bogus_xxx",
            format="csv",
        )


async def test_ref_with_surrounding_whitespace_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await _save(
            ref=" art_report_test ",
            format="docx",
        )


# ----- tenant-context plumbing ------------------------------------------------


async def test_explicit_tenant_flows_through_ingest_bytes(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Regression shape from PR #560: explicit ``tenant=`` must reach S3 + DB.

    the save_as_file tool reads tenant from ``current_tenant_id`` (set by the
    request middleware), not from the DB ``_current_tenant`` ContextVar.
    Passing it explicitly to ``ingest_bytes`` guarantees it doesn't get
    silently dropped.
    """
    _patch_tool_context(monkeypatch, tenant="tenant-explicit")
    requested_tenants: list[str] = []

    real_get_s3 = ingestion_module.get_s3_service
    s3, _db = memory_attachments

    def _spy_get_s3(tenant: str):
        requested_tenants.append(tenant)
        return real_get_s3(tenant)

    monkeypatch.setattr(ingestion_module, "get_s3_service", _spy_get_s3)

    artifact = _make_artifact("report", {"title": "T", "content": "body"})
    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await _save(
            ref="art_report_test",
            format="docx",
        )

    assert "tenant-explicit" in requested_tenants
    # S3 key should be scoped to the agent dir (not "universal") since
    # get_agent_id returned "agent-a" via the patched context. The file_id
    # appears in the S3 path so callers can correlate.
    assert any(key.startswith("attachments/agent-a_") and result["file_id"] in key for key in s3.objects)


async def test_missing_tenant_context_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    monkeypatch.setattr(save_as_file_module, "get_tenant_id", lambda: None)
    monkeypatch.setattr(save_as_file_module, "get_agent_id", lambda: "agent-a")

    with pytest.raises(ToolError, match="Tenant context is required"):
        await _save(
            ref="art_anything",
            format="docx",
        )


async def test_missing_conversation_id_rejected(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with pytest.raises(ToolError, match="requires a conversation context"):
        await _save(
            ref="art_anything",
            format="docx",
            conversation_id=None,
        )


# ----- _build_report_pdf direct -----------------------------------------------


async def test_missing_message_context_rejected_before_export(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_context(monkeypatch)
    with patch.object(save_as_file_module, "materialize_artifact_attachment", new=AsyncMock()) as materialize:
        with pytest.raises(ToolError, match="requires a message context"):
            await save_as_file_module.save_as_file(
                ref="art_report_test",
                format="pdf",
                runtime=build_tool_runtime_context(call_id="call_test", conversation_id="conv-test"),
            )
        materialize.assert_not_awaited()
    ArtifactService.create_artifact.assert_not_awaited()


async def test_build_report_pdf_returns_pdf_bytes_with_content_type() -> None:
    """``_build_report_pdf`` is the single hand-off to the xhtml2pdf renderer.

    A direct unit test guards the (bytes, filename, content_type) tuple
    contract without touching the S3 + DB ingest pipeline so a regression in
    the PDF renderer fails clearly here rather than as a flaky round-trip.
    """
    bytes_, filename, content_type = await artifact_export._build_report_pdf(
        {"title": "Direct Build", "content": "# Hello\n\nWorld."},
        tenant="tenant-a",
    )
    assert bytes_.startswith(b"%PDF")
    assert filename == "Direct-Build.pdf"
    assert content_type == "application/pdf"


async def test_build_report_pdf_rejects_empty_content() -> None:
    """Empty markdown bodies must fail loud — silently producing an empty PDF
    would mask a corrupted artifact, breaking the fail-loud contract."""
    with pytest.raises(ToolError, match="no content to materialize"):
        await artifact_export._build_report_pdf(
            {"title": "Empty", "content": "   "},
            tenant="tenant-a",
        )


# ----- materialize_artifact_attachment helper ---------------------------------


async def test_materialize_artifact_attachment_magazine_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """The shared helper (called by save_as_file AND the draft_email middleware)
    must round-trip an HTML artifact end-to-end without going through the @tool
    wrapper."""
    _patch_tool_context(monkeypatch)
    html = "<!DOCTYPE html><html><body>Auto Magazine</body></html>"
    artifact = _make_artifact("magazine", {"html": html, "title": "Auto Magazine"})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await artifact_export.materialize_artifact_attachment(
            artifact_id="art_magazine_test",
            fmt="html",
            conversation_id="conv-test",
            tenant="tenant-a",
        )

    assert result["name"] == "Auto-Magazine.html"
    assert result["content_type"] == "text/html"
    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    assert result["size"] == len(fetched)
    _assert_sandboxed_export(fetched, html=html, csp=_MAGAZINE_CSP, sandbox="allow-scripts")

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "magazine_html"


async def test_materialize_artifact_attachment_report_docx(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact("report", {"title": "Auto Report", "content": "# Hi"})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        result = await artifact_export.materialize_artifact_attachment(
            artifact_id="art_report_test",
            fmt="docx",
            conversation_id="conv-test",
            tenant="tenant-a",
        )

    assert result["name"] == "Auto-Report.docx"
    assert result["content_type"] == _DOCX_CONTENT_TYPE_FROM_TEST
    assert result["size"] > 0

    _s3, db = memory_attachments
    assert db.rows[result["file_id"]].metadata["source"] == "report_docx"


async def test_materialize_artifact_attachment_rejects_non_art_ref(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    _patch_tool_context(monkeypatch)
    with pytest.raises(ToolError, match="requires an art_xxx ref"):
        await artifact_export.materialize_artifact_attachment(
            artifact_id="cr_something",
            fmt="csv",
            conversation_id="conv-test",
            tenant="tenant-a",
        )


@pytest.mark.parametrize(
    ("artifact_type", "expected"),
    [
        ("report", "docx"),
        ("magazine", "html"),
        ("html_canvas", "html"),
        ("motion_html_canvas", "html"),
        ("podcast_episode", "mp3"),
        ("warehouse_query_result", "xlsx"),
        ("nonexistent_type", None),
    ],
)
async def test_infer_default_format(artifact_type: str, expected: str | None) -> None:
    assert artifact_default_export_format(artifact_type) == expected


async def test_infer_default_format_agrees_with_artifact_formats() -> None:
    """Every default format must be a legal pair for save_as_file."""
    from agentflow_core.artifacts.attachment_formats import artifact_export_formats
    from agentflow_core.artifacts.defaults import load_artifact_defaults

    for default in load_artifact_defaults():
        if default.default_export_format is None:
            continue
        allowed = artifact_export_formats(default.name)
        assert default.default_export_format in allowed, (
            f"default format {default.default_export_format!r} for {default.name!r} "
            f"is not in legal formats {sorted(allowed)}"
        )


# ----- content-hash dedup -----------------------------------------------------


async def test_materialize_artifact_attachment_is_idempotent_via_content_hash(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Materializing the same artifact twice must reuse the existing attachment.

    Draft revisions re-call ``materialize_artifact_attachment`` every turn. Without
    content-hash dedup each call uploads a fresh copy to S3 and inserts a new
    attachments row — orphaned objects accumulate.
    """
    _patch_tool_context(monkeypatch)
    artifact = _make_artifact("magazine", {"html": "<html><body>Same bytes</body></html>", "title": "Spring"})

    with patch.object(ArtifactReader, "get_artifact", new=AsyncMock(return_value=artifact)):
        first = await artifact_export.materialize_artifact_attachment(
            artifact_id="art_magazine_test",
            fmt="html",
            conversation_id="conv-test",
            tenant="tenant-a",
        )
        second = await artifact_export.materialize_artifact_attachment(
            artifact_id="art_magazine_test",
            fmt="html",
            conversation_id="conv-test",
            tenant="tenant-a",
        )

    assert first["file_id"] == second["file_id"]
    s3, db = memory_attachments
    assert len(s3.objects) == 1, "second materialization must not re-upload to S3"
    assert len(db.rows) == 1, "second materialization must not insert a second attachment row"


async def test_dedup_scoped_by_source_tag(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Same bytes under a different source must NOT dedup — they came from
    different surfaces and downstream cleanup tooling sweeps by source tag."""
    _patch_tool_context(monkeypatch)
    payload_bytes = b"name,arr\nAcme,1000\n"

    first = await ingestion_module.ingest_bytes(
        content_bytes=payload_bytes,
        filename="acme.csv",
        content_type="text/csv",
        agent_id="agent-a",
        conversation_id="conv-test",
        tenant="tenant-a",
        source="cache_csv",
    )
    second = await ingestion_module.ingest_bytes(
        content_bytes=payload_bytes,
        filename="acme.csv",
        content_type="text/csv",
        agent_id="agent-a",
        conversation_id="conv-test",
        tenant="tenant-a",
        source="warehouse_query_result_csv",
    )

    assert first["file_id"] != second["file_id"]
    s3, db = memory_attachments
    assert len(s3.objects) == 2
    assert len(db.rows) == 2


async def test_dedup_scoped_by_conversation(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Same bytes ingested under different conversations must NOT dedup — the
    attachment table is conversation-scoped and a hit in another conversation
    would violate that scope."""
    _patch_tool_context(monkeypatch)
    payload_bytes = b"name,arr\nAcme,1000\n"

    first = await ingestion_module.ingest_bytes(
        content_bytes=payload_bytes,
        filename="acme.csv",
        content_type="text/csv",
        agent_id="agent-a",
        conversation_id="conv-a",
        tenant="tenant-a",
        source="cache_csv",
    )
    second = await ingestion_module.ingest_bytes(
        content_bytes=payload_bytes,
        filename="acme.csv",
        content_type="text/csv",
        agent_id="agent-a",
        conversation_id="conv-b",
        tenant="tenant-a",
        source="cache_csv",
    )

    assert first["file_id"] != second["file_id"]
    s3, db = memory_attachments
    assert len(s3.objects) == 2
    assert len(db.rows) == 2


async def test_csv_export_neutralizes_formula_injection(
    monkeypatch: pytest.MonkeyPatch,
    memory_attachments: tuple[_MemoryS3, _MemoryAttachmentDB],
) -> None:
    """Regression: formula-like cell values must be prefixed with ``'``.

    On pristine es/main the CSV/XLSX writers emitted ``=cmd|...`` verbatim, so
    opening the export in Excel/Sheets executed attacker-controlled formulas.
    """
    _patch_tool_context(monkeypatch)
    cache_payload = {
        "records": [
            {"name": "=cmd|' /C calc'!A1", "note": "@SUM(A1:A9)"},
            {"name": "+1+2", "note": "-2+3"},
            {"name": "safe", "note": "ok"},
        ],
        "fields": ["name", "note"],
        "total": 3,
    }
    with patch.object(
        save_as_file_module,
        "cached_tool_result_for_export",
        new=AsyncMock(return_value=cache_payload),
    ):
        result = await _save(
            ref="cr_444444444444",
            format="csv",
        )

    fetched = await ingestion_module.fetch_attachment_bytes(result["file_id"], tenant="tenant-a")
    lines = fetched.decode("utf-8").strip().splitlines()
    assert lines[1].startswith("'=cmd")
    assert "'@SUM(A1:A9)" in lines[1]
    assert lines[2].startswith("'+1+2")
    assert "'-2+3" in lines[2]
    assert lines[3] == "safe,ok"


_DOCX_CONTENT_TYPE_FROM_TEST = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
