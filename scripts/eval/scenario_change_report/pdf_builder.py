"""Build tracked-changes PDFs for eval scenario updates."""

from __future__ import annotations

from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer

from scripts.eval.scenario_change_report.diff import word_diff_markup
from scripts.eval.scenario_change_report.models import ChangeReport, ScenarioChange

BLACK = colors.black
MID = colors.HexColor("#444444")
LIGHT = colors.HexColor("#777777")
BORDER = colors.HexColor("#bbbbbb")
PANEL = colors.HexColor("#f5f5f5")


class ScenarioChangePdfBuilder:
    """Render scenario diffs with tracked-changes styling."""

    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path

    def build(self, report: ChangeReport) -> None:
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            "ChangeTitle",
            parent=styles["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=16,
            leading=20,
            textColor=BLACK,
            spaceAfter=6,
        )
        subtitle_style = ParagraphStyle(
            "ChangeSubtitle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=10,
            leading=13,
            textColor=MID,
            spaceAfter=12,
        )
        scenario_title = ParagraphStyle(
            "ScenarioTitle",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            textColor=BLACK,
            spaceAfter=4,
        )
        section_label = ParagraphStyle(
            "SectionLabel",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=11,
            textColor=BLACK,
            spaceBefore=8,
            spaceAfter=4,
        )
        body = ParagraphStyle(
            "ChangeBody",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=8.5,
            leading=11,
            textColor=BLACK,
            alignment=TA_LEFT,
        )
        legend = ParagraphStyle(
            "Legend",
            parent=styles["Normal"],
            fontName="Helvetica-Oblique",
            fontSize=8,
            leading=10,
            textColor=LIGHT,
            spaceAfter=8,
        )
        meta = ParagraphStyle(
            "Meta",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=10,
            textColor=LIGHT,
        )

        story: list[object] = [
            Paragraph(report.title, title_style),
            Paragraph(report.subtitle, subtitle_style),
            Paragraph(
                "<strike>Strikethrough</strike> = removed text. <u>Underline</u> = added text.",
                legend,
            ),
            Paragraph(f"{len(report.scenarios)} scenario(s) in this report.", meta),
            Spacer(1, 0.15 * inch),
        ]

        for index, change in enumerate(report.scenarios):
            if index > 0:
                story.append(PageBreak())
            story.extend(self._scenario_flowables(change, scenario_title, section_label, body, meta))

        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        doc = SimpleDocTemplate(
            str(self.output_path),
            pagesize=letter,
            leftMargin=0.65 * inch,
            rightMargin=0.65 * inch,
            topMargin=0.6 * inch,
            bottomMargin=0.55 * inch,
            title=report.title,
        )
        doc.build(story)

    def _scenario_flowables(
        self,
        change: ScenarioChange,
        scenario_title: ParagraphStyle,
        section_label: ParagraphStyle,
        body: ParagraphStyle,
        meta: ParagraphStyle,
    ) -> list[object]:
        flowables: list[object] = [
            Paragraph(change.scenario_id, scenario_title),
        ]
        meta_bits = [bit for bit in (change.pr_ref, change.changed_at) if bit]
        if meta_bits:
            flowables.append(Paragraph(" · ".join(meta_bits), meta))
        flowables.append(Spacer(1, 0.08 * inch))
        flowables.append(Paragraph("Why this changed", section_label))
        flowables.append(Paragraph(change.explanation, body))
        flowables.append(Paragraph("Prompt", section_label))
        flowables.append(
            Paragraph(
                word_diff_markup(change.prompt_before, change.prompt_after),
                body,
            )
        )
        flowables.append(Paragraph("Expected response (reference)", section_label))
        flowables.append(
            Paragraph(
                word_diff_markup(change.reference_before, change.reference_after),
                body,
            )
        )
        return flowables
