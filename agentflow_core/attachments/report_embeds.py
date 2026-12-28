"""Static, conversation-scoped representations of standalone report references."""

from collections.abc import Iterator
from copy import deepcopy
import io
import re
from typing import Any
from uuid import uuid4

from bs4 import BeautifulSoup, Tag
from PIL import Image, ImageDraw, ImageFont
from reportlab.graphics import renderPDF
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth

from agentflow_core.artifacts.inline_visuals import CombinedChartContent
from agentflow_core.artifacts.preview import compute_artifact_preview
from agentflow_core.artifacts.report_markdown import render_markdown_to_html
from agentflow_core.attachments.markdown_render import ATTACHMENT_URI_PREFIX
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.utils.pdf_pages import open_pdf, render_png


def _text(value: object) -> str:
    return str(value) if isinstance(value, (str, int, float)) else ""


def _records(value: object) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _block(doc: BeautifulSoup, tag: str, value: str) -> Tag:
    node = doc.new_tag(tag)
    node.string = value
    return node


def _table(doc: BeautifulSoup, columns: dict[str, str], rows: list[dict[str, Any]]) -> Tag:
    table = doc.new_tag("table", attrs={"class": "report-embed-table"})
    header = doc.new_tag("tr")
    for label in columns.values():
        cell = _block(doc, "th", label)
        cell["width"] = f"{100 / len(columns):.2f}%"
        header.append(cell)
    table.append(header)
    for row in rows:
        tr = doc.new_tag("tr")
        for key in columns:
            tr.append(_block(doc, "td", _text(row.get(key))))
        table.append(tr)
    return table


def _bars(rows: list[dict[str, Any]], label: str, measure: str, peak: float) -> bytes | None:
    """Compact single-series bars. The adjacent data table carries exact values for every chart."""
    values: list[int | float] = []
    for row in rows:
        value = row.get(measure)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value < float("inf"):
            return None
        values.append(value)
    if not peak:
        return None
    canvas = Image.new("RGB", (1000, 52 * len(rows) + 24), "white")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=24)
    for i, row in enumerate(rows):
        name = _text(row.get(label))
        if not name or draw.textlength(name, font=font) > 265:
            return None
        y = 12 + i * 52
        draw.text((0, y + 6), name, font=font, fill="#253245")
        if values[i]:
            draw.rounded_rectangle((280, y + 5, 280 + 700 * (values[i] / peak), y + 35), radius=4, fill="#1677db")
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


def _chart_image(doc: BeautifulSoup, images: dict[str, bytes], png: bytes) -> Tag:
    key = uuid4().hex
    images[key] = png
    return doc.new_tag("img", src=ATTACHMENT_URI_PREFIX + key, width="600")


def _combo_png(spec: CombinedChartContent) -> bytes:
    # The server runs without a browser. Use ReportLab's native mixed series and the shared PDF rasterizer.
    plot = VerticalBarChart()
    plot.x, plot.y, plot.width, plot.height = 56, 28, 418, 165
    plot.data = [line.data for line in spec.series]
    plot.categoryAxis.categoryNames = spec.categories
    plot.categoryAxis.style = "stacked" if spec.stacked else "parallel"
    plot.valueAxis.forceZero = True
    plot.valueAxis.visibleGrid = True
    plot.valueAxis.gridStrokeColor = HexColor("#e2e8f0")
    legend = Legend()
    legend.x, legend.y = 56, 211 + 14 * (len(spec.series) - 1)
    legend.deltay = 14
    legend.columnMaximum = len(spec.series)
    legend.colorNamePairs = []
    palette = ("#1677db", "#b45309", "#00796b", "#7244a8", "#ad3467", "#486172")
    for i, line in enumerate(spec.series):
        color = HexColor(palette[i])
        style = plot.bars[i]
        style.fillColor = color
        if line.type != "bar":
            style.isLine = True
            style.strokeColor = color
            style.strokeWidth = 2
        legend.colorNamePairs.append((color, line.name))
    drawing = Drawing(490, legend.y + 10)
    drawing.add(plot)
    drawing.add(legend)
    with open_pdf(renderPDF.drawToString(drawing)) as pdf:
        return render_png(pdf[0], 2)


def _amount(value: object, unit: str) -> str:
    if value is None:
        return ""
    if unit in ("$", "€", "£", "¥"):
        return unit + _text(value)
    if unit == "%":
        return _text(value) + "%"
    return " ".join(filter(None, (_text(value), unit)))


def _combo_snapshot(doc: BeautifulSoup, spec: CombinedChartContent, images: dict[str, bytes]) -> Iterator[Tag]:
    columns = {"category": "Category", **{str(i): line.name for i, line in enumerate(spec.series)}}
    rows = [
        {"category": name, **{str(i): line.data[j] for i, line in enumerate(spec.series)}}
        for j, name in enumerate(spec.categories)
    ]
    if spec.unit:
        yield _block(doc, "p", spec.unit)
    if (
        any(line.type == "bar" for line in spec.series)
        and all(stringWidth(name, "Helvetica", 10) < 410 / len(rows) for name in spec.categories)
        and all(stringWidth(line.name, "Helvetica", 10) < 400 for line in spec.series)
    ):
        yield _chart_image(doc, images, _combo_png(spec))
    yield _table(doc, columns, rows)


def _dataset_snapshot(doc: BeautifulSoup, data: dict[str, Any], images: dict[str, bytes]) -> Iterator[Tag]:
    dataset = data.get("dataset")
    if isinstance(dataset, dict) and (rows := _records(dataset.get("rows"))):
        columns = {
            c["key"]: _text(c.get("label")) or c["key"]
            for c in _records(data.get("columns"))
            if isinstance(c.get("key"), str)
        }
        label = _text(data.get("label_key"))
        series = {
            s["key"]: _text(s.get("label")) or s["key"]
            for s in _records(data.get("series"))
            if isinstance(s.get("key"), str)
        }
        if label and series:
            columns = {label: label.replace("_", " ").capitalize(), **series}
            if data.get("kind") == "bar" and len(series) == 1:
                measure = next(iter(series))
                peak = max((v for row in rows if isinstance(v := row.get(measure), (int, float))), default=0)
                for offset in range(0, len(rows), 20):
                    if png := _bars(rows[offset : offset + 20], label, measure, peak):
                        yield _chart_image(doc, images, png)
        if not columns:
            columns = {c["name"]: c["name"] for c in _records(dataset.get("columns")) if isinstance(c.get("name"), str)}
        if columns:
            yield _table(doc, columns, rows)


def _snapshot(doc: BeautifulSoup, artifact: ArtifactData, images: dict[str, bytes]) -> Iterator[Tag]:
    kind, data = artifact.artifact_type, artifact.content
    if kind == "generated_image" and isinstance(data.get("image_file_id"), str):
        yield doc.new_tag("img", src=ATTACHMENT_URI_PREFIX + data["image_file_id"])
        return
    if kind == "chart" and data.get("kind") == "combo":
        yield from _combo_snapshot(doc, CombinedChartContent.model_validate(data), images)
        return
    if exhibit := list(_dataset_snapshot(doc, data, images)):
        yield from exhibit
        return
    if kind == "timeline" and (events := _records(data.get("items"))):
        for event in events:
            line = " · ".join(filter(None, (_text(event.get(k)) for k in ("date", "title", "status"))))
            yield _block(doc, "p", line)
            if description := _text(event.get("description")):
                yield _block(doc, "p", description)
        return
    if kind == "kpi_card" and (metrics := _records(data.get("kpis"))):
        fields = {"title": "Metric", "value": "Value", "target": "Target", "change": "Change", "period": "Period"}
        columns = {key: title for key, title in fields.items() if any(item.get(key) is not None for item in metrics)}
        rows = []
        for item in metrics:
            unit = _text(item.get("unit"))
            rows.append(
                {
                    **item,
                    "value": _amount(item.get("value"), unit),
                    "target": _amount(item.get("target"), unit),
                    "change": _amount(item.get("change"), "%"),
                }
            )
        yield _table(doc, columns, rows)
        return
    if kind == "quiz" and (questions := _records(data.get("questions"))):
        for index, question in enumerate(questions, 1):
            prompt = _block(doc, "p", f"{index}. {_text(question.get('question'))}")
            choices = ["True", "False"] if question.get("type") == "true_false" else question.get("options")
            if isinstance(choices, list):
                prompt["class"] = "report-quiz-prompt"
            yield prompt
            if isinstance(choices, list):
                yield _block(doc, "p", "   /   ".join(map(_text, choices)))
        return

    # Use display fields only. Never serialize arbitrary state, action payloads or answer keys.
    try:
        preview = compute_artifact_preview(kind, data)
    except (ValueError, TypeError):
        preview = None
    seen = set()
    for source, fields in [
        (data, ("subject", "description", "summary", "text", "body", "filename")),
        (preview, ("subtitle", "preview")),
    ]:
        if source:
            for field in fields:
                if (text := _text(source.get(field))) and text not in seen:
                    yield _block(doc, "p", text)
                    seen.add(text)
    display_fields = (
        "date",
        "author",
        "name",
        "title",
        "text",
        "description",
        "body",
        "status",
        "value",
        "word",
        "weight",
    )
    for field in (
        "items",
        "messages",
        "steps",
        "tasks",
        "articles",
        "events",
        "records",
        "words",
        "locations",
        "sections",
    ):
        for record in _records(data.get(field)):
            line = " · ".join(filter(None, (_text(record.get(k)) for k in display_fields)))
            if line:
                yield _block(doc, "p", line)
                seen.add(line)
    if not seen:
        yield _block(
            doc, "p", f"{kind.replace('_', ' ').capitalize()} · Open the original report for the interactive view."
        )


def _references(doc: BeautifulSoup) -> list[tuple[Tag, str, str]]:
    refs = []
    for p in doc.find_all("p", recursive=False):
        link = p.find("a", recursive=False)
        if (
            link
            and link.get_text(strip=True)
            and all(child is link or isinstance(child, str) and not child.strip() for child in p.children)
        ):
            href = link.get("href")
            if isinstance(href, str) and re.fullmatch(r"#art_[A-Za-z0-9_-]{1,128}", href):
                refs.append((p, href[1:], link.get_text(strip=True)))
    return refs


def _nested_blocks(doc: BeautifulSoup, content: str) -> tuple[list[Tag], list[tuple[Tag, str, str]]]:
    # Use the report grammar, but never inject arbitrary nested HTML or chart sentinel indexes into the parent.
    _, html = render_markdown_to_html(content)
    nested = BeautifulSoup(html, "html.parser")
    refs = _references(nested)
    anchors = {id(p) for p, _, _ in refs}
    blocks = []
    for node in nested.find_all(recursive=False):
        if id(node) in anchors:
            blocks.append(node)
        elif node.name not in ("style", "script") and (text := node.get_text(" ", strip=True)):
            blocks.append(_block(doc, "h4" if node.name in ("h1", "h2", "h3") else "p", text))
    return blocks, refs


def _paginate_columns(doc: BeautifulSoup) -> None:
    """Repeat the identifying column on each band of a rectangular report table."""
    for table in doc.find_all("table"):
        rows = [row.find_all(["th", "td"], recursive=False) for row in table.find_all("tr")]
        if (
            not rows
            or not rows[0]
            or any(len(row) != len(rows[0]) for row in rows)
            or table.find(["th", "td"], attrs={"colspan": True})
            or table.find(["th", "td"], attrs={"rowspan": True})
        ):
            continue
        if rows[0][0].name == "th":
            table["repeat"] = "1"
        count = len(rows[0])
        if count <= 5:
            continue
        for start in range(1, count, 4):
            band = doc.new_tag("table")
            band.attrs.update(table.attrs)
            indices = [0, *range(start, min(start + 4, count))]
            for row in rows:
                tr = doc.new_tag("tr")
                for i in indices:
                    cell = deepcopy(row[i])
                    if cell.name == "th":
                        cell["width"] = f"{100 / len(indices):.2f}%"
                    tr.append(cell)
                band.append(tr)
            table.insert_before(band)
            if start + 4 < count:
                table.insert_before(_block(doc, "p", ""))
        table.decompose()


async def embed_saved_artifacts(doc: BeautifulSoup, conversation_id: str | None) -> dict[str, bytes]:
    """One scoped batch per nesting level. Bound both cycles and repeated fan-out."""
    images: dict[str, bytes] = {}
    pending = [(*ref, ()) for ref in _references(doc)]
    store = ArtifactReadStore(await get_database()) if pending and conversation_id else None
    saved: dict[str, ArtifactData] = {}
    remaining = 100
    while pending:
        ids = {key for _, key, _, path in pending if key not in path and len(path) < 5} - saved.keys()
        if ids and store and conversation_id:
            artifacts = await store.get_artifacts_by_ids(conversation_id, sorted(ids))
            saved.update({a.id: a for a in artifacts if a.conversation_id == conversation_id and a.id in ids})
        current, pending = pending, []
        for paragraph, key, label, path in current:
            item = saved.get(key)
            if not item or key in path or len(path) >= 5:
                paragraph.replace_with(_block(doc, "p", label + " · Preview unavailable"))
                continue
            preceding = paragraph.find_previous_sibling()
            if item.artifact_type == "report" and isinstance(content := item.content.get("content"), str):
                if remaining == 0:
                    paragraph.replace_with(_block(doc, "p", label + " · Preview unavailable"))
                    continue
                remaining -= 1
                blocks, children = _nested_blocks(doc, content)
                pending.extend((*child, (*path, key)) for child in children)
            else:
                blocks = list(_snapshot(doc, item, images))
            if not preceding or preceding.name not in ("h1", "h2", "h3", "h4", "h5", "h6"):
                blocks.insert(0, _block(doc, "h3", label))
            if (
                blocks
                and blocks[-1].name == "table"
                and (following := paragraph.find_next_sibling())
                and following.name == "p"
            ):
                classes = following.get_attribute_list("class")
                classes.append("after-report-table")
                following["class"] = classes
            paragraph.replace_with(*blocks)
    _paginate_columns(doc)
    return images
