"""Build the failure analysis PDF with internal links."""

from __future__ import annotations

from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    Flowable,
    HRFlowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from scripts.eval.failure_report.models import ExecutiveSummary, ScenarioReport

# Grayscale palette only
BLACK = colors.black
DARK = colors.HexColor("#222222")
MID = colors.HexColor("#555555")
LIGHT = colors.HexColor("#888888")
BORDER = colors.HexColor("#bbbbbb")
PANEL = colors.HexColor("#f4f4f4")

PANEL_PADDING = 10
PANEL_RADIUS = 6

_REF_PATTERN = re.compile(r"\[(\d+)\]")
_MAX_BODY_CHARS = 1800


def _short_model(model: str) -> str:
    if "/" in model:
        parts = model.split("/")
        return f"{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else parts[-1]
    return model


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>")


def _link(text: str, destination: str) -> str:
    safe_dest = destination.replace(" ", "_")
    return f'<link href="#{safe_dest}">{text}</link>'


def _destination(name: str) -> str:
    return f'<a name="{name.replace(" ", "_")}"/>'


def _linkify_report_refs(text: str, id_by_number: dict[int, str]) -> str:
    escaped = _escape(text)

    def _replace(match: re.Match[str]) -> str:
        number = int(match.group(1))
        scenario_id = id_by_number.get(number)
        if not scenario_id:
            return match.group(0)
        return _link(f"[{number}]", scenario_id)

    return _REF_PATTERN.sub(_replace, escaped)


def _truncate(text: str, limit: int = _MAX_BODY_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


class RoundedPanel(Flowable):
    """Grey panel with rounded corners wrapping nested flowables."""

    def __init__(
        self,
        flowables: list[Flowable],
        width: float,
        *,
        padding: float = PANEL_PADDING,
        radius: float = PANEL_RADIUS,
        fill_color: colors.Color = PANEL,
        stroke_color: colors.Color = BORDER,
    ) -> None:
        super().__init__()
        self.flowables = flowables
        self.box_width = width
        self.padding = padding
        self.radius = radius
        self.fill_color = fill_color
        self.stroke_color = stroke_color
        self._sizes: list[tuple[float, float]] = []
        self._height = 0.0

    def wrap(self, availWidth: float, availHeight: float) -> tuple[float, float]:
        self.box_width = min(self.box_width, availWidth)
        inner_width = self.box_width - 2 * self.padding
        height = 0.0
        self._sizes = []
        for flowable in self.flowables:
            width, flowable_height = flowable.wrap(inner_width, max(availHeight - height, 0))
            self._sizes.append((width, flowable_height))
            height += flowable_height
        self._height = height + 2 * self.padding
        return self.box_width, self._height

    def draw(self) -> None:
        canvas = self.canv
        canvas.saveState()
        canvas.setFillColor(self.fill_color)
        canvas.setStrokeColor(self.stroke_color)
        canvas.setLineWidth(0.5)
        canvas.roundRect(0, 0, self.box_width, self._height, self.radius, fill=1, stroke=1)
        canvas.restoreState()

        y = self._height - self.padding
        for flowable, (_, flowable_height) in zip(self.flowables, self._sizes, strict=True):
            y -= flowable_height
            flowable.drawOn(canvas, self.padding, y)


class FailureReportPdfBuilder:
    """Render executive summary and per-scenario pages."""

    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        base = getSampleStyleSheet()
        self.title_style = ParagraphStyle(
            "Title",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=16,
            textColor=BLACK,
            spaceAfter=2,
        )
        self.heading_style = ParagraphStyle(
            "Heading",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=11,
            textColor=BLACK,
            spaceBefore=6,
            spaceAfter=4,
        )
        self.label_style = ParagraphStyle(
            "Label",
            parent=base["BodyText"],
            fontName="Helvetica-Bold",
            fontSize=8,
            textColor=MID,
            spaceBefore=0,
            spaceAfter=3,
        )
        self.body_style = ParagraphStyle(
            "Body",
            parent=base["BodyText"],
            fontSize=9,
            leading=12,
            textColor=DARK,
            alignment=TA_LEFT,
            wordWrap="LTR",
        )
        self.mono_style = ParagraphStyle(
            "Mono",
            parent=self.body_style,
            fontName="Courier",
            fontSize=8,
            leading=10.5,
            textColor=DARK,
        )
        self.small_style = ParagraphStyle(
            "Small",
            parent=self.body_style,
            fontSize=8,
            leading=10.5,
            textColor=MID,
        )
        self.right_style = ParagraphStyle(
            "Right",
            parent=self.body_style,
            fontSize=9,
            alignment=TA_RIGHT,
            textColor=DARK,
        )

    def build(
        self,
        *,
        dataset_id: str,
        models: list[str],
        executive: ExecutiveSummary,
        reports: list[ScenarioReport],
    ) -> Path:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        doc = SimpleDocTemplate(
            str(self.output_path),
            pagesize=letter,
            leftMargin=0.75 * inch,
            rightMargin=0.75 * inch,
            topMargin=0.75 * inch,
            bottomMargin=0.75 * inch,
            title=f"{dataset_id} Eval Failure Analysis",
        )
        self.width = doc.width

        id_by_number = {i: r.scenario_id for i, r in enumerate(reports, start=1)}

        story: list[object] = []
        story.extend(self._executive_page(dataset_id, models, executive, reports, id_by_number))
        for index, report in enumerate(reports, start=1):
            story.append(PageBreak())
            story.extend(self._scenario_page(report, index))
        doc.build(story)
        return self.output_path

    def _panel(self, flowables: list[Flowable]) -> RoundedPanel:
        return RoundedPanel(flowables, self.width)

    def _box(self, label: str, body: str, *, mono: bool = False) -> list[object]:
        style = self.mono_style if mono else self.body_style
        truncated = _truncate(body)
        note = ""
        if len(body.strip()) > len(truncated):
            note = f'<br/><font color="#888888"><i>(truncated — {len(body)} chars total)</i></font>'

        panel = self._panel(
            [
                Paragraph(label.upper(), self.label_style),
                Paragraph(_escape(truncated) + note, style),
            ]
        )
        return [panel, Spacer(1, 0.08 * inch)]

    def _labeled_panel(self, label: str, content: list[Flowable]) -> list[object]:
        return [self._panel([Paragraph(label.upper(), self.label_style), *content]), Spacer(1, 0.08 * inch)]

    def _executive_page(
        self,
        dataset_id: str,
        models: list[str],
        executive: ExecutiveSummary,
        reports: list[ScenarioReport],
        id_by_number: dict[int, str],
    ) -> list[object]:
        never = sum(1 for r in reports if r.pass_count == 0)
        elements: list[object] = [
            Paragraph("AgentFlow Eval Failure Analysis", self.title_style),
            Spacer(1, 0.1 * inch),
        ]

        elements.extend(
            self._labeled_panel(
                "Overview",
                [
                    Paragraph(
                        f"Dataset: <b>{_escape(dataset_id)}</b><br/>"
                        f"{len(reports)} scenarios below 100% pass &nbsp;·&nbsp; "
                        f"{never} never pass &nbsp;·&nbsp; {len(models)} models",
                        self.body_style,
                    )
                ],
            )
        )

        summary_content: list[Flowable] = []
        for index, paragraph in enumerate(executive.paragraphs):
            if index > 0:
                summary_content.append(Spacer(1, 0.12 * inch))
            summary_content.append(Paragraph(_linkify_report_refs(paragraph, id_by_number), self.body_style))
        elements.extend(self._labeled_panel("Executive summary", summary_content))

        cited = sorted({int(m.group(1)) for p in executive.paragraphs for m in _REF_PATTERN.finditer(p)})
        if cited:
            index_lines: list[Flowable] = []
            for number in cited:
                scenario_id = id_by_number.get(number, "?")
                report = reports[number - 1] if 1 <= number <= len(reports) else None
                pct = f"{report.pass_count}/{report.total_models} ({report.pass_rate:.0%})" if report else ""
                index_lines.append(
                    Paragraph(
                        f"{_link(f'[{number}]', scenario_id)} "
                        f'<font color="#555555">{_escape(scenario_id)} — {pct}</font>',
                        self.small_style,
                    )
                )
            elements.extend(self._labeled_panel("Scenario index", index_lines))

        return elements

    def _model_columns(self, report: ScenarioReport) -> RoundedPanel:
        inner_width = self.width - 2 * PANEL_PADDING
        half = inner_width / 2

        pass_lines = "<br/>".join(f"- {_escape(_short_model(m))}" for m in report.passing_models)
        fail_lines = "<br/>".join(f"- {_escape(_short_model(m))}" for m in report.failing_models)
        if not pass_lines:
            pass_lines = "<i>None</i>"
        if not fail_lines:
            fail_lines = "<i>None</i>"

        table = Table(
            [
                [
                    Paragraph(f"<b>Passing ({len(report.passing_models)})</b>", self.label_style),
                    Paragraph(f"<b>Failing ({len(report.failing_models)})</b>", self.label_style),
                ],
                [
                    Paragraph(pass_lines, self.small_style),
                    Paragraph(fail_lines, self.small_style),
                ],
            ],
            colWidths=[half, half],
        )
        table.setStyle(
            TableStyle(
                [
                    ("LINEBEFORE", (1, 0), (1, -1), 0.5, BORDER),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("LEFTPADDING", (0, 0), (0, -1), 0),
                    ("RIGHTPADDING", (1, 0), (1, -1), 0),
                    ("LEFTPADDING", (1, 0), (1, -1), 8),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        return self._panel([table])

    def _scenario_page(self, report: ScenarioReport, report_number: int) -> list[object]:
        dest = _destination(report.scenario_id)
        pass_pct = f"{report.pass_count}/{report.total_models} ({report.pass_rate:.0%})"
        tags = ", ".join(report.tags) if report.tags else "none"

        header = Table(
            [
                [
                    Paragraph(
                        f"{dest}<b>#{report_number} {_escape(report.scenario_id)}</b>",
                        self.heading_style,
                    ),
                    Paragraph(f"<b>{pass_pct}</b><br/>tags: {_escape(tags)}", self.right_style),
                ]
            ],
            colWidths=[self.width * 0.68, self.width * 0.32],
        )
        header.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )

        issue = report.issue_summary or str(report.llm_analysis.get("issue_summary") or "No summary available.")

        blocks: list[object] = [
            header,
            Spacer(1, 0.06 * inch),
            self._model_columns(report),
            Spacer(1, 0.1 * inch),
        ]

        blocks.extend(self._box("Prompt", report.user_message, mono=True))

        expected_content: list[Flowable] = [
            Paragraph("EXPECTED RESPONSE", self.label_style),
        ]
        truncated_response = _truncate(report.reference_response)
        response_note = ""
        if len(report.reference_response.strip()) > len(truncated_response):
            response_note = (
                f'<br/><font color="#888888"><i>(truncated — {len(report.reference_response)} chars total)</i></font>'
            )
        expected_content.append(Paragraph(_escape(truncated_response) + response_note, self.mono_style))
        if report.reference_tool_calls:
            tools = ", ".join(report.reference_tool_calls)
            expected_content.extend(
                [
                    Spacer(1, 0.1 * inch),
                    Paragraph("EXPECTED TOOLS", self.label_style),
                    Paragraph(_escape(tools), self.mono_style),
                ]
            )
        blocks.extend([self._panel(expected_content), Spacer(1, 0.08 * inch)])

        blocks.extend(self._box("Issue summary", issue))

        blocks.append(HRFlowable(width="100%", thickness=0.5, color=BORDER, spaceBefore=4, spaceAfter=2))
        blocks.append(
            Paragraph(
                f'<font color="#888888">#{report_number} · {_escape(report.scenario_id)}</font>',
                self.small_style,
            )
        )
        return blocks
