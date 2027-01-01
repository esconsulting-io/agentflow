"""Inspect native OPF schemas, render slides and preserve the inspected revision."""

import base64
from functools import cache
from statistics import fmean
from typing import Annotated, Any, Literal
from xml.etree import ElementTree

from pydantic import Field, ValidationError

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, search_attachment_files
from agentflow_core.artifacts.content_edits import ArtifactContentPatch, apply_artifact_content_patch
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.attachments.markdown_render import fetch_image_bytes_concurrent
from agentflow_core.bundled.artifacts.deck.content import read_preview, render, save_preview
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.core_paths import BUNDLED_ROOT
from agentflow_core.database import connection
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.document_parsing.native_parser import run_native_parser_bytes
from agentflow_core.document_parsing.presentation_worker import ENGINE
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party.brand.media import MAX_BYTES, reference_page_numbers, reference_pages
from agentflow_core.knowledge.sources.slide_deck import render_reference

_GALLERY = BUNDLED_ROOT / "artifacts" / "deck" / "references"
_CONTACT_SHEETS = {path.stem: path for path in sorted(_GALLERY.glob("*.png"))}


def native_block(figure: dict[str, Any]) -> dict[str, Any]:
    data = figure["content"]
    if figure["type"] == "kpi_card":
        return {
            "list": [
                {"text": f"{m['value']} {m.get('unit') or ''}".strip(), "description": m["title"]} for m in data["kpis"]
            ]
        }
    rows = data["dataset"]["rows"]
    if figure["type"] == "table":
        cols = data["columns"]
        return {
            "table": {
                "columns": [c.get("label") or c["key"] for c in cols],
                "rows": [["" if row[c["key"]] is None else str(row[c["key"]]) for c in cols] for row in rows],
            }
        }
    if figure["type"] == "metric":
        operation = data["aggregate"]
        value = len(rows)
        if operation != "count":
            values = [row[data["field"]] for row in rows]
            if not values:
                raise AuthoredArtifactValidationError("Cannot summarize an empty metric")
            value = {"sum": sum, "min": min, "max": max, "average": fmean}[operation](values)
        metric = {"label": data["label"], "value": value}
        if data.get("format") == "currency":
            metric["unit"] = data["currency"]
        if data.get("format") == "percent":
            metric["format"] = "0.##%"
        return {"metric": metric}
    kind = {"bar": "column", "line": "line", "pie": "pie", "area": "area", "donut": "doughnut"}[data["kind"]]
    series = data["series"]
    keys = [data["label_key"], *[c["key"] for c in series]]
    return {
        "chart": {
            "alt": data["title"],
            "type": kind,
            "data": {
                "columns": [keys[0], *[c.get("label") or c["key"] for c in series]],
                "rows": [[row[key] for key in keys] for row in rows],
            },
        }
    }


async def resolve_visuals(draft: dict[str, Any], conversation: str) -> dict[str, str]:
    figures = draft["snapshots"] or {}
    blocks = {}
    images = {}
    for ref, figure in figures.items():
        src = ("artifact:" if ref.startswith("art_") else "file:") + ref
        if figure["type"] == "generated_image":
            images[src] = figure["content"]["image_file_id"]
        else:
            try:
                blocks[src] = native_block(figure)
            except (KeyError, IndexError, TypeError) as exc:
                raise AuthoredArtifactValidationError(
                    f"Cannot convert {ref} to native OPF. Use its source data."
                ) from exc
    if blocks:

        def convert(value: Any) -> None:
            if isinstance(value, list):
                for child in value:
                    convert(child)
            if isinstance(value, dict):
                image = value.get("image")
                if isinstance(image, dict) and image.get("src") in blocks:
                    value.update(blocks[image["src"]])
                    del value["image"]
                for child in value.values():
                    convert(child)

        convert(draft["document"])
        draft["snapshots"] = {ref: f for ref, f in figures.items() if f["type"] == "generated_image"} or None
    pictures = await _pictures(images, conversation)
    return {src: f"data:{mime};base64,{encoded}" for src, (mime, encoded) in pictures.items()}


async def _pictures(images: dict[str, str], conversation: str) -> dict[str, tuple[str, str]]:
    if not images:
        return {}
    if len(images) > 24:
        raise AuthoredArtifactValidationError("At most 24 distinct images per preview")
    files = await fetch_image_bytes_concurrent(
        set(images.values()),
        tenant=get_tenant_id(),
        conversation_id=conversation,
        max_images=len(images),
        max_image_bytes=MAX_BYTES,
    )
    if sum(map(len, files.values())) > 32_000_000:
        raise AuthoredArtifactValidationError("Use at most 32 MB of images per presentation")
    pictures = {}
    for src, file in images.items():
        blob = files.get(file)
        if not blob or not blob.startswith((b"\x89PNG", b"\xff\xd8")):
            raise AuthoredArtifactValidationError(
                f"Unavailable image {src}. Use a conversation PNG or JPEG up to 4 MB."
            )
        mime = "image/png" if blob.startswith(b"\x89PNG") else "image/jpeg"
        pictures[src] = (mime, base64.b64encode(blob).decode())
    return pictures


async def preview(
    document: dict[str, Any],
    conversation: str,
    start: int,
    previous: dict[str, Any] | None = None,
    view: str = "slides",
) -> dict[str, Any]:
    draft = await AuthoredArtifactContent(conversation).prepare(
        "deck", {"title": "Preview", "document": document}, previous=previous
    )
    pictures = await resolve_visuals(draft, conversation)
    slides = draft["document"]["slides"]
    if start > len(slides):
        raise AuthoredArtifactValidationError("Start exceeds the number of slides")
    result = await render(draft["document"], start, pictures=pictures, view=view)
    selected = slides if view == "overview" else slides[start - 1 : start + 3]
    if view == "powerpoint":
        # Impress omits hidden slides. Keep start and the diagnostics in the original OPF numbering.
        visible = [slide for slide in slides if not slide.get("hidden")]
        selected = [slide for slide in selected if not slide.get("hidden")]
        if not selected:
            raise ValueError("This range has no visible slides. Choose another start or inspect with view=slides.")
        pdf, style = await render_reference(base64.b64decode(result.pop("powerpoint")))
        if style["total"] != len(visible):
            raise ValueError("PowerPoint visible slide count differs from the authored presentation")
        first = visible.index(selected[0]) + 1
        numbers = list(range(first, first + len(selected)))
        pages = await run_native_parser_bytes("pdf_render", pdf, numbers=numbers, crop=None)
        if len(pages) != len(selected):
            raise ValueError("PowerPoint preview did not render every requested slide")
        result["images"] = [base64.b64encode(page).decode() for page in pages]
    token = await save_preview(conversation, draft)
    return {
        "pages": [s["id"] for s in selected],
        "total": len(slides),
        "preview_id": token,
        **result,
    }


@cache
def acorn_icons() -> dict[str, str]:
    # Trusted package asset, the same Tabler sprite used by the Acorn viewer.
    sprite = ElementTree.parse(ENGINE / "tabler-icons.svg").getroot()
    return {symbol.attrib["id"]: symbol[0].attrib["d"] for symbol in sprite}


async def inspect_picture(src: str, conversation: str) -> dict[str, Any]:
    if not src.startswith("file:"):
        raise ValueError("Use the file:UUID from topic=images or import_presentation_image")
    file_id = validate_attachment_file_id(src[5:])
    mime, encoded = (await _pictures({src: file_id}, conversation))[src]
    return {"src": src, "mime_type": mime, "images": [encoded]}


@tool(
    parallel_safe=False,
    label="Preview presentation",
    side_effects="none",
    description=(
        "Browse rendered examples with reference=gallery. Open a returned key or a key from find_presentation_images. "
        "Omit start to sample a reference across the deck, or specify start for consecutive slides. "
        "Try topic=index for OPF, topic=Chart.highlight,ChartSeries for definitions or topic=images for files. "
        "Inspect a file with image_src=file:UUID. Use topic=icons or icon:NAME for Acorn vector shapes. "
        "Pass code_result_id from execute_code when its result is an OPF document. "
        "Render four slides from document or preview_id, view=overview for a contact sheet or "
        "view=powerpoint for exported slides via LibreOffice. "
        "With overview, set compare_with to a gallery key to see the draft first and reference second. "
        "Patch a preview or selected template page before "
        "rendering. Publish the returned immutable preview_id in document instead of retyping slides."
    ),
    tags=["artifact"],
    group="Agent Capabilities",
    icon="presentation_chart_bar",
    auth=None,
    supports_async=False,
    cache="never",
    show_in_timeline=False,
    evictable=True,
)
async def preview_presentation(
    document: dict[str, Any] | None = None,
    start: Annotated[int, Field(ge=1, le=60)] | None = None,
    topic: Annotated[str, Field(min_length=1, max_length=100)] | None = None,
    preview_id: str | None = None,
    code_result_id: Annotated[str, Field(pattern=ARTIFACT_ID_PATTERN.pattern)] | None = None,
    image_src: str | None = None,
    reference: str | None = None,
    compare_with: str | None = None,
    view: Literal["slides", "overview", "powerpoint"] = "slides",
    patch: ArtifactContentPatch | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    conversation = runtime.conversation.conversation_id
    try:
        if (
            not conversation
            or sum(v is not None for v in (document, preview_id, code_result_id, topic, image_src, reference)) != 1
            or (
                patch is not None
                and preview_id is None
                and not (reference and reference.startswith("templates/") and start)
            )
            or (
                view == "overview"
                and (start is not None or (document is None and preview_id is None and code_result_id is None))
            )
        ):
            raise ValueError(
                "Choose document, code_result_id, preview_id with optional patch, image_src, reference, or topic."
            )
        if compare_with is not None and (view != "overview" or compare_with not in _CONTACT_SHEETS):
            raise ValueError("Use compare_with with view=overview and a built-in gallery key")
        if reference is not None:
            if reference == "gallery":
                if start is not None:
                    raise ValueError("Choose a reference from the gallery before selecting a page")
                return {
                    "references": list(_CONTACT_SHEETS),
                    "images": [base64.b64encode(path.read_bytes()).decode() for path in _CONTACT_SHEETS.values()],
                }
            if reference in _CONTACT_SHEETS:
                slides = sorted((_GALLERY / reference).glob("*.png"))
                pages = reference_page_numbers(len(slides), start)
                return {
                    "total": len(slides),
                    "pages": pages,
                    "images": [base64.b64encode(slides[i - 1].read_bytes()).decode() for i in pages],
                }
            sample = await reference_pages(get_tenant_id(), reference, start)
            if patch is not None:
                document = apply_artifact_content_patch(sample["example"], patch)
                return await preview(document, conversation, 1, view=view)
            return sample
        if image_src is not None:
            return await inspect_picture(image_src, conversation)
        if topic == "icons":
            return {"icons": sorted(acorn_icons())}
        if topic and topic.startswith("icon:"):
            path = acorn_icons().get(topic[5:])
            if not path:
                raise ValueError("Choose an Acorn name from topic=icons")
            return {
                "shape": {
                    "path": {"d": path, "viewBox": "0 0 24 24"},
                    "fill": "none",
                    "stroke": {"color": "text", "width": 2},
                }
            }
        if topic == "images":
            uploads = await search_attachment_files(conversation_id=conversation, limit=100)
            return {
                "files": [
                    {"name": u["original_name"], "src": "file:" + u["file_id"]}
                    for u in uploads
                    if u.get("file_type") in {".png", ".jpg", ".jpeg"}
                ]
            }
        if topic is not None:
            return await render({}, topic=topic)
        if code_result_id is not None:
            store = ArtifactReadStore(await connection.get_database())
            rows = await store.get_artifacts_by_ids(conversation, [code_result_id])
            if (
                not rows
                or rows[0].artifact_type != "code_execution_result"
                or rows[0].state.get("discarded")
                or rows[0].content.get("status") != "success"
                or not isinstance(rows[0].content.get("result"), dict)
            ):
                raise ValueError(
                    "Choose a successful execute_code result containing an OPF object in this conversation"
                )
            document = rows[0].content["result"]
        previous = None
        if preview_id is not None:
            previous = await read_preview(conversation, preview_id)
            document = previous["document"]
            if patch is not None:
                document = apply_artifact_content_patch(previous["document"], patch)
        if document is None:
            raise ValueError("Missing presentation document")
        result = await preview(document, conversation, 1 if start is None else start, previous, view)
        if compare_with is not None:
            result["images"].append(base64.b64encode(_CONTACT_SHEETS[compare_with].read_bytes()).decode())
            result["image_order"] = ["draft", compare_with]
        return result
    except ValueError as exc:
        message = (
            str(exc.errors(include_input=False, include_context=False, include_url=False)[:3])
            if isinstance(exc, ValidationError)
            else str(exc)
        )
        raise ToolError(message, tool_name="preview_presentation") from exc
