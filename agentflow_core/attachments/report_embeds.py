"""Static, conversation-scoped representations of standalone report references."""

from collections.abc import Iterator
import io
import re
from typing import Any
from uuid import uuid4

from bs4 import BeautifulSoup, Tag
from PIL import Image, ImageDraw, ImageFont

from agentflow_core.artifacts.preview import compute_artifact_preview
from agentflow_core.attachments.markdown_render import ATTACHMENT_URI_PREFIX
from agentflow_core.attachments.report_preview import render_markdown_to_text
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database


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


def _bars(rows: list[dict[str, Any]], label: str, measure: str) -> bytes | None:
    """Compact single-series bars. The adjacent data table carries exact values for every chart."""
    if len(rows) > 16:
        return None
    values: list[int | float] = []
    for row in rows:
        value = row.get(measure)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value < float("inf"):
            return None
        values.append(value)
    peak = max(values, default=0)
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


def _snapshot(doc: BeautifulSoup, artifact: ArtifactData, images: dict[str, bytes]) -> Iterator[Tag]:
    kind, data = artifact.artifact_type, artifact.content
    if kind == "generated_image" and isinstance(data.get("image_file_id"), str):
        yield doc.new_tag("img", src=ATTACHMENT_URI_PREFIX + data["image_file_id"])
        return
    if kind == "report" and isinstance(data.get("content"), str):
        # Do not re-enter referenced reports or follow cycles.
        yield _block(doc, "p", render_markdown_to_text(data["content"]))
        return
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
            if data.get("kind") == "bar" and len(series) == 1 and (png := _bars(rows, label, next(iter(series)))):
                key = uuid4().hex
                images[key] = png
                yield doc.new_tag("img", src=ATTACHMENT_URI_PREFIX + key, width="600")
        if not columns:
            columns = {c["name"]: c["name"] for c in _records(dataset.get("columns")) if isinstance(c.get("name"), str)}
        if columns:
            yield _table(doc, columns, rows)
            return
    if kind == "timeline" and (events := _records(data.get("items"))):
        for event in events:
            line = " · ".join(filter(None, (_text(event.get(k)) for k in ("date", "title", "status"))))
            yield _block(doc, "p", line)
            if description := _text(event.get("description")):
                yield _block(doc, "p", description)
        return
    if kind == "kpi_card" and (metrics := _records(data.get("kpis"))):
        yield _table(
            doc,
            {"title": "Metric", "amount": "Value"},
            [
                {
                    "title": item.get("title"),
                    "amount": " ".join(filter(None, (_text(item.get("value")), _text(item.get("unit"))))),
                }
                for item in metrics
            ],
        )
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


async def embed_saved_artifacts(doc: BeautifulSoup, conversation_id: str | None) -> dict[str, bytes]:
    """Resolve only whole, top-level link paragraphs. Local chart images never go to attachment storage."""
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
    if not refs:
        return {}
    saved = {}
    if conversation_id:
        store = ArtifactReadStore(await get_database())
        artifacts = await store.get_artifacts_by_ids(conversation_id, sorted({key for _, key, _ in refs}))
        saved = {item.id: item for item in artifacts if item.conversation_id == conversation_id}
    images: dict[str, bytes] = {}
    for paragraph, key, label in refs:
        item = saved.get(key)
        if not item:
            paragraph.replace_with(_block(doc, "p", label + " · Preview unavailable"))
            continue
        preceding = paragraph.find_previous_sibling()
        blocks = list(_snapshot(doc, item, images))
        if not preceding or preceding.name not in ("h1", "h2", "h3", "h4", "h5", "h6"):
            blocks.insert(0, _block(doc, "h3", label))
        if (
            blocks
            and blocks[-1].name == "table"
            and (following := paragraph.find_next_sibling())
            and following.name == "p"
        ):
            following["class"] = [*following.get_attribute_list("class", []), "after-report-table"]
        paragraph.replace_with(*blocks)
    return images
