"""Prepare embedded images before they reach the native Office converter.

SVG can load files/URLs inside an image without an External OOXML relationship.
Render the validated SVG tree with resvg (no resource directory or base URI), then
pass only PNG pixels to LibreOffice. Reject linked SVG assets rather than index missing content.
"""

from __future__ import annotations

import io
from pathlib import PurePosixPath
import posixpath
import zipfile

import lxml.etree as ElementTree
from PIL import Image
import resvg_py
import tinycss2
from tinycss2 import ast as css_ast

from agentflow_core.document_parsing.office_package import (
    MAX_EXPANDED_PACKAGE_BYTES,
    OfficePackageError,
    validate_package_directory as validate_office_package_directory,
)
from agentflow_core.document_parsing.slide_errors import SlidePreparationError

CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
MAX_PACKAGE_BYTES = MAX_EXPANDED_PACKAGE_BYTES
RASTER_FORMATS = frozenset({"PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP"})


def validate_package_directory(package: zipfile.ZipFile, *, max_bytes: int) -> list[zipfile.ZipInfo]:
    """Reject expansion and ambiguous members before any package contents are read."""
    try:
        return validate_office_package_directory(package, max_bytes=max_bytes, format_name="PowerPoint")
    except OfficePackageError as error:
        raise SlidePreparationError(str(error)) from error


def _read_xml(payload: bytes) -> ElementTree._Element:
    parser = ElementTree.XMLParser(resolve_entities=False, no_network=True, remove_comments=True, remove_pis=True)
    root = ElementTree.fromstring(payload, parser=parser)
    if root.getroottree().docinfo.doctype:
        raise SlidePreparationError("XML document declarations are unsupported. Re-save the deck with embedded images.")
    return root


def _validate_svg_css(value: str) -> None:
    tokens = list(tinycss2.parse_component_value_list(value, skip_comments=True))
    while tokens:
        token = tokens.pop()
        external = isinstance(token, css_ast.URLToken) and not token.value.startswith("#")
        if isinstance(token, css_ast.AtKeywordToken) and token.lower_value == "import":
            external = True
        if isinstance(token, css_ast.FunctionBlock):
            if token.lower_name == "url":
                arguments = [item for item in token.arguments if item.type not in {"whitespace", "comment"}]
                external = not (
                    len(arguments) == 1
                    and isinstance(arguments[0], css_ast.StringToken)
                    and arguments[0].value.startswith("#")
                )
            elif token.lower_name in {"image", "image-set", "-webkit-image-set", "src"}:
                external = True
            tokens.extend(token.arguments)
        if isinstance(token, css_ast.ParseError) or external:
            raise SlidePreparationError("SVG styles must embed their resources; linked resources are not loaded.")
        if isinstance(token, (css_ast.CurlyBracketsBlock, css_ast.SquareBracketsBlock, css_ast.ParenthesesBlock)):
            tokens.extend(token.content)


def _rasterize_svg(payload: bytes, *, max_image_side: int) -> bytes:

    if b"<!DOCTYPE" in payload.upper() or b"<!ENTITY" in payload.upper():
        raise SlidePreparationError("SVG document declarations are unsupported. Use an embedded PNG image.")
    root = _read_xml(payload)
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in {"script", "foreignObject"}:
            raise SlidePreparationError("Active SVG content is unsupported. Use an embedded PNG image.")
        if tag == "style":
            _validate_svg_css(element.text or "")
        for key, value in element.attrib.items():
            if key.rsplit("}", 1)[-1] in {"href", "src"}:
                if not value.startswith(("#", "data:image/png;base64,", "data:image/jpeg;base64,")):
                    raise SlidePreparationError(
                        "SVG images must embed their resources; linked resources are not loaded."
                    )
            else:
                _validate_svg_css(value)
    # Width and height bound the render box; resvg scales to fit while keeping the aspect ratio,
    # so the longer side is exactly max_image_side.
    return resvg_py.svg_to_bytes(
        svg_string=ElementTree.tostring(root, encoding="unicode"),
        width=max_image_side,
        height=max_image_side,
    )


_XML_PREFIXES = (b"<", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00<", b"\x00\x00\x00<")
_SVG_ROOT = "{http://www.w3.org/2000/svg}svg"


class _Budget:
    """Expanded bytes still allowed across a package and every package nested inside it."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining


def _resolve_part(base: str, target: str) -> str:
    """Resolve a relationship target to a package part name."""
    return posixpath.normpath(posixpath.join(base, target)) if not target.startswith("/") else target[1:]


def _content_types(types: ElementTree._Element) -> tuple[dict[str, str], dict[str, str]]:
    """Return the ``[Content_Types].xml`` extension defaults and per-part overrides."""
    defaults = {item.attrib["Extension"]: item.attrib["ContentType"] for item in types if item.tag.endswith("}Default")}
    overrides = {
        item.attrib["PartName"].lstrip("/"): item.attrib["ContentType"]
        for item in types
        if item.tag.endswith("}Override")
    }
    return defaults, overrides


def _read_relationships(package: zipfile.ZipFile, names: set[str]) -> tuple[dict[str, ElementTree._Element], set[str]]:
    """Parse every ``.rels`` part, refusing external and OLE links, and collect the image parts they name."""
    relationships: dict[str, ElementTree._Element] = {}
    images: set[str] = set()
    for name in sorted(names):
        if not name.endswith(".rels"):
            continue
        tree = _read_xml(package.read(name))
        base = posixpath.dirname(posixpath.dirname(name))
        for relationship in tree:
            kind = relationship.get("Type", "")
            if relationship.get("TargetMode") == "External":
                if not kind.endswith("/hyperlink"):
                    raise SlidePreparationError(
                        "Slide rendering requires embedded assets; externally linked resources are not loaded"
                    )
                continue
            part = _resolve_part(base, relationship.get("Target", ""))
            if kind.endswith("/image"):
                images.add(part)
            if kind.endswith("/oleObject"):
                raise SlidePreparationError("Embedded OLE objects are unsupported. Replace them with static images.")
        relationships[name] = tree
    return relationships, images


def _parse_xml_part(name: str, content: bytes, media_type: str) -> ElementTree._Element | None:
    """Parse a part that looks like XML; binary parts that only share an XML byte prefix return None."""
    if not content.lstrip(b" \t\r\n").startswith(_XML_PREFIXES):
        return None
    try:
        return _read_xml(content)
    except ElementTree.XMLSyntaxError:
        # Font/other binary parts can share a UTF byte prefix.
        # Actual image references are still validated below.
        if name.endswith((".xml", ".rels", ".svg")) or media_type.endswith("xml"):
            raise SlidePreparationError("An XML package part is invalid. Re-save the deck.") from None
        return None


def _collect_xml_part_images(
    name: str,
    tree: ElementTree._Element,
    relationships: dict[str, ElementTree._Element],
    images: set[str],
) -> None:
    """Add SVG parts and the embedded blip targets of one XML part to ``images``; refuse VML and linked blips."""
    if tree.tag == _SVG_ROOT:
        images.add(name)
    rel_name = posixpath.join(posixpath.dirname(name), "_rels", posixpath.basename(name) + ".rels")
    rels = {item.get("Id"): item for item in relationships.get(rel_name, [])}
    base = posixpath.dirname(name)
    for element in tree.iter():
        if element.tag.startswith("{urn:schemas-microsoft-com:vml}"):
            raise SlidePreparationError("VML drawings are unsupported. Use embedded PNG images.")
        if element.tag.rsplit("}", 1)[-1] not in {"blip", "svgBlip"}:
            continue
        for attribute, identifier in element.attrib.items():
            if attribute.rsplit("}", 1)[-1] not in {"embed", "link"}:
                continue
            relation = rels.get(identifier)
            if relation is None or relation.get("TargetMode") == "External":
                raise SlidePreparationError("Slide images must be embedded in the package.")
            images.add(_resolve_part(base, relation.get("Target", "")))


def _collect_part_images(
    package: zipfile.ZipFile,
    names: set[str],
    types: ElementTree._Element,
    relationships: dict[str, ElementTree._Element],
    images: set[str],
) -> None:
    """Walk every part in name order, adding the images each one declares or references."""
    defaults, overrides = _content_types(types)
    for name in sorted(names):
        media_type = overrides.get(name, defaults.get(PurePosixPath(name).suffix[1:], ""))
        tree = _parse_xml_part(name, package.read(name), media_type)
        if tree is not None:
            _collect_xml_part_images(name, tree, relationships, images)
        if media_type.startswith("image/"):
            images.add(name)
        if "vmlDrawing" in media_type:
            raise SlidePreparationError("VML drawings are unsupported. Replace them with embedded PNG images.")


def _is_supported_raster(image: bytes) -> bool:
    """True for a verified raster in an allowed format; False when the bytes are not a raster Pillow reads."""
    try:
        with Image.open(io.BytesIO(image)) as raster:
            if raster.format not in RASTER_FORMATS:
                raise SlidePreparationError("Unsupported embedded image format. Use PNG or JPEG images.")
            raster.verify()
    except SlidePreparationError:
        raise
    except (OSError, ValueError):
        return False
    return True


def _svg_replacement(name: str, image: bytes, names: set[str], *, max_image_side: int) -> tuple[str, bytes]:
    """Rasterize a non-raster image part, which must be an SVG document, to a new ``<name>.png`` part."""
    if b"<!DOCTYPE" in image.upper() or b"<!ENTITY" in image.upper():
        raise SlidePreparationError("SVG document declarations are unsupported. Use PNG images.")
    try:
        root = _read_xml(image)
    except ElementTree.XMLSyntaxError as exc:
        raise SlidePreparationError("Unsupported embedded image format. Use PNG or JPEG images.") from exc
    if root.tag != _SVG_ROOT:
        raise SlidePreparationError("Unsupported embedded image format. Use PNG or JPEG images.")
    new_name = name + ".png"
    if new_name in names:
        raise SlidePreparationError("Conflicting slide image identities. Re-save the deck before uploading.")
    return new_name, _rasterize_svg(image, max_image_side=max_image_side)


def _image_replacements(
    package: zipfile.ZipFile, names: set[str], images: set[str], *, max_image_side: int
) -> dict[str, tuple[str, bytes]]:
    """Check every referenced image and map each SVG part to its rasterized PNG name and bytes."""
    replacements: dict[str, tuple[str, bytes]] = {}
    for name in sorted(images):
        if name not in names:
            raise SlidePreparationError("A slide image is missing from the package. Embed all slide images.")
        image = package.read(name)
        if not _is_supported_raster(image):
            replacements[name] = _svg_replacement(name, image, names, max_image_side=max_image_side)
    return replacements


def _retarget_relationships(name: str, tree: ElementTree._Element, replacements: dict[str, tuple[str, bytes]]) -> bytes:
    """Point relationships at rasterized replacements and serialize the ``.rels`` part."""
    base = posixpath.dirname(posixpath.dirname(name))
    for relationship in tree:
        part = _resolve_part(base, relationship.get("Target", ""))
        if part in replacements:
            relationship.set("Target", posixpath.relpath(replacements[part][0], base or "."))
    return ElementTree.tostring(tree, encoding="utf-8", xml_declaration=True)


def _retype_replacements(types: ElementTree._Element, replacements: dict[str, tuple[str, bytes]]) -> bytes:
    """Swap replaced parts' content-type overrides for PNG overrides and serialize ``[Content_Types].xml``."""
    for item in list(types):
        if item.get("PartName", "").lstrip("/") in replacements:
            types.remove(item)
    for new_name, _ in replacements.values():
        ElementTree.SubElement(types, f"{{{CONTENT_TYPES}}}Override", PartName="/" + new_name, ContentType="image/png")
    return ElementTree.tostring(types, encoding="utf-8", xml_declaration=True)


def _prepare_package(payload: bytes, depth: int, budget: _Budget, *, max_image_side: int) -> bytes:
    """Prepare one package level; embedded packages recurse, sharing the expanded-size budget."""
    if depth > 2:
        raise SlidePreparationError("Nested Office assets exceed the supported depth. Embed static images instead.")
    with zipfile.ZipFile(io.BytesIO(payload)) as package:
        entries = validate_package_directory(package, max_bytes=budget.remaining)
        budget.remaining -= sum(info.file_size for info in entries)
        names = {info.filename for info in entries}
        types = _read_xml(package.read("[Content_Types].xml"))
        relationships, images = _read_relationships(package, names)
        _collect_part_images(package, names, types, relationships, images)
        replacements = _image_replacements(package, names, images, max_image_side=max_image_side)
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for info in entries:
                name = info.filename
                if name in replacements:
                    output.writestr(*replacements[name])
                    continue
                content = package.read(name)
                if name.endswith(".rels"):
                    content = _retarget_relationships(name, relationships[name], replacements)
                elif name == "[Content_Types].xml":
                    content = _retype_replacements(types, replacements)
                elif "/embeddings/" in name:
                    if not zipfile.is_zipfile(io.BytesIO(content)):
                        raise SlidePreparationError("Unsupported embedded object. Replace it with a static image.")
                    content = _prepare_package(content, depth + 1, budget, max_image_side=max_image_side)
                output.writestr(name, content)
        if len(result.getvalue()) > MAX_PACKAGE_BYTES:
            raise SlidePreparationError("Prepared PowerPoint package exceeds the rendering limit")
        return result.getvalue()


def prepare_render_package(payload: bytes, *, max_image_side: int) -> bytes:
    """Return a render-only copy. Retained originals and their hash stay unchanged."""
    return _prepare_package(payload, 0, _Budget(MAX_PACKAGE_BYTES), max_image_side=max_image_side)
