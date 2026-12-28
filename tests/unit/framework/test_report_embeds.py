"""Saved references must survive both download formats without crossing conversation boundaries."""

import io
from unittest.mock import AsyncMock

from docx import Document
from pypdf import PdfReader
import pypdfium2 as pdfium
import pytest

from agentflow_core.attachments.docx_export import markdown_to_docx
from agentflow_core.attachments.pdf_export import markdown_to_pdf
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData


@pytest.mark.asyncio
@pytest.mark.parametrize("format_name", ["pdf", "docx"])
async def test_export_resolves_one_batch_of_visible_blocks_and_keeps_document_order(monkeypatch, format_name):
    def saved(name, **content):
        return ArtifactData(id="art_" + name, conversation_id="flight", artifact_type=name, content=content)

    read = AsyncMock(
        return_value=[
            saved("timeline", items=[{"title": "Lunar flyby", "date": "Apr 6", "description": "Far side"}]),
            saved(
                "chart",
                kind="bar",
                label_key="stage",
                series=[{"key": "count", "label": "Canopies"}],
                dataset={"rows": [{"stage": "Drogue", "count": 2}, {"stage": "Main", "count": 3}]},
            ),
            saved(
                "table",
                columns=[{"key": "rate", "label": "Speed"}],
                dataset={"rows": [{"rate": "< 30", "private": "secret"}]},
            ),
            saved("quiz", questions=[{"question": "How many?", "options": ["One", "Two"], "correct": 1}]),
            saved("extension", description="Custom finding", _private="secret"),
        ]
    )
    monkeypatch.setattr("agentflow_core.attachments.report_embeds.get_database", AsyncMock())
    monkeypatch.setattr(ArtifactReadStore, "get_artifacts_by_ids", read)
    md = "\n\n".join(
        [
            "[Flight](#art_timeline)",
            "[Stages](#art_chart)",
            "[Measurements](#art_table)",
            "[Check](#art_quiz)",
            "[Extension](#art_extension)",
            "[Flight again](#art_timeline)",
            "[Missing](#art_missing)",
            "Inline [reference](#art_inline) stays prose.",
            "`[Example](#art_example)`",
        ]
    )
    export = markdown_to_pdf if format_name == "pdf" else markdown_to_docx
    data = await export(md, title="Trip", tenant="test", conversation_id="flight")
    read.assert_awaited_once()
    scope, ids = read.await_args.args
    assert scope == "flight"
    assert sorted(ids) == ["art_chart", "art_extension", "art_missing", "art_quiz", "art_table", "art_timeline"]
    if format_name == "pdf":
        pages = PdfReader(io.BytesIO(data)).pages
        text = " ".join(p.extract_text() for p in pages)
        assert any(p.images for p in pages)
    else:
        doc = Document(io.BytesIO(data))
        text = (
            " ".join(p.text for p in doc.paragraphs)
            + " "
            + " ".join(c.text for t in doc.tables for r in t.rows for c in r.cells)
        )
        assert doc.inline_shapes
        assert doc.tables
    assert text.count("Lunar flyby") == 2
    assert all(
        token in text
        for token in ("Far side", "Drogue", "Canopies", "Speed", "< 30", "How many?", "Custom finding", "unavailable")
    )
    assert text.index("Flight") < text.index("Stages") < text.index("Measurements")
    assert "secret" not in text


@pytest.mark.asyncio
async def test_metric_units_fit_the_printable_page_and_share_the_value_cell(monkeypatch):
    saved = ArtifactData(
        id="art_metrics",
        conversation_id="flight",
        artifact_type="kpi_card",
        content={
            "kpis": [
                {"title": "Crew", "value": 4, "unit": "people"},
                {"title": "Flight time", "value": 10, "unit": "days"},
                {"title": "Parachutes", "value": 11},
            ]
        },
    )
    monkeypatch.setattr("agentflow_core.attachments.report_embeds.get_database", AsyncMock())
    monkeypatch.setattr(ArtifactReadStore, "get_artifacts_by_ids", AsyncMock(return_value=[saved]))
    md = "## Mission at a glance\n\n[Mission figures](#art_metrics)\n\nNext paragraph."
    pdf = await markdown_to_pdf(md, title="Flight", tenant="test", conversation_id="flight")
    with pdfium.PdfDocument(pdf) as document:
        page = document[0]
        text = page.get_textpage()
        assert max(text.get_charbox(i)[2] for i in range(text.count_chars())) <= page.get_width() - 54 + 1
        assert "Mission figures" not in text.get_text_bounded()
    doc = Document(io.BytesIO(await markdown_to_docx(md, title="Flight", tenant="test", conversation_id="flight")))
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ["Metric", "Value"],
        ["Crew", "4 people"],
        ["Flight time", "10 days"],
        ["Parachutes", "11"],
    ]
    assert [p.text for p in doc.paragraphs] == ["Flight", "Mission at a glance", "Next paragraph."]
