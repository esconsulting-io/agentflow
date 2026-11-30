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
import tinycss2
from tinycss2 import ast as css_ast

from framework.document_parsing.office_package import (
    MAX_EXPANDED_PACKAGE_BYTES,
    OfficePackageError,
    validate_package_directory as validate_office_package_directory,
)
from framework.knowledge.sources.slide_errors import SlidePreparationError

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
    import resvg_py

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


def prepare_render_package(payload: bytes, *, max_image_side: int) -> bytes:
    """Return a render-only copy. Retained originals and their hash stay unchanged."""
    remaining = MAX_PACKAGE_BYTES

    def prepare(payload: bytes, depth: int) -> bytes:
        nonlocal remaining
        if depth > 2:
            raise SlidePreparationError("Nested Office assets exceed the supported depth. Embed static images instead.")
        with zipfile.ZipFile(io.BytesIO(payload)) as package:
            entries = validate_package_directory(package, max_bytes=remaining)
            remaining -= sum(info.file_size for info in entries)
            names = {info.filename for info in entries}
            types = _read_xml(package.read("[Content_Types].xml"))
            defaults = {
                item.attrib["Extension"]: item.attrib["ContentType"] for item in types if item.tag.endswith("}Default")
            }
            overrides = {
                item.attrib["PartName"].lstrip("/"): item.attrib["ContentType"]
                for item in types
                if item.tag.endswith("}Override")
            }
            relationships = {}
            images = set()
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
                    target = relationship.get("Target", "")
                    part = (
                        posixpath.normpath(posixpath.join(base, target)) if not target.startswith("/") else target[1:]
                    )
                    if kind.endswith("/image"):
                        images.add(part)
                    if kind.endswith("/oleObject"):
                        raise SlidePreparationError(
                            "Embedded OLE objects are unsupported. Replace them with static images."
                        )
                relationships[name] = tree
            for name in sorted(names):
                media_type = overrides.get(name, defaults.get(PurePosixPath(name).suffix[1:], ""))
                content = package.read(name)
                leading = content.lstrip(b" \t\r\n")
                if leading.startswith((b"<", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00<", b"\x00\x00\x00<")):
                    try:
                        tree = _read_xml(content)
                    except ElementTree.XMLSyntaxError:
                        # Font/other binary parts can share a UTF byte prefix.
                        # Actual image references are still validated below.
                        if name.endswith((".xml", ".rels", ".svg")) or media_type.endswith("xml"):
                            raise SlidePreparationError("An XML package part is invalid. Re-save the deck.") from None
                        tree = None
                    if tree is not None:
                        if tree.tag == "{http://www.w3.org/2000/svg}svg":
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
                                target = relation.get("Target", "")
                                images.add(
                                    posixpath.normpath(posixpath.join(base, target))
                                    if not target.startswith("/")
                                    else target[1:]
                                )
                if media_type.startswith("image/"):
                    images.add(name)
                if "vmlDrawing" in media_type:
                    raise SlidePreparationError("VML drawings are unsupported. Replace them with embedded PNG images.")
            replacements: dict[str, tuple[str, bytes]] = {}
            for name in sorted(images):
                if name not in names:
                    raise SlidePreparationError("A slide image is missing from the package. Embed all slide images.")
                image = package.read(name)
                try:
                    with Image.open(io.BytesIO(image)) as raster:
                        if raster.format not in RASTER_FORMATS:
                            raise SlidePreparationError("Unsupported embedded image format. Use PNG or JPEG images.")
                        raster.verify()
                except SlidePreparationError:
                    raise
                except (OSError, ValueError):
                    if b"<!DOCTYPE" in image.upper() or b"<!ENTITY" in image.upper():
                        raise SlidePreparationError(
                            "SVG document declarations are unsupported. Use PNG images."
                        ) from None
                    try:
                        root = _read_xml(image)
                    except ElementTree.XMLSyntaxError as exc:
                        raise SlidePreparationError(
                            "Unsupported embedded image format. Use PNG or JPEG images."
                        ) from exc
                    if root.tag != "{http://www.w3.org/2000/svg}svg":
                        raise SlidePreparationError(
                            "Unsupported embedded image format. Use PNG or JPEG images."
                        ) from None
                    new_name = name + ".png"
                    if new_name in names:
                        raise SlidePreparationError(
                            "Conflicting slide image identities. Re-save the deck before uploading."
                        ) from None
                    replacements[name] = (new_name, _rasterize_svg(image, max_image_side=max_image_side))
            result = io.BytesIO()
            with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as output:
                for info in entries:
                    name = info.filename
                    if name in replacements:
                        new_name, image = replacements[name]
                        output.writestr(new_name, image)
                        continue
                    content = package.read(name)
                    if name.endswith(".rels"):
                        tree = relationships[name]
                        base = posixpath.dirname(posixpath.dirname(name))
                        for relationship in tree:
                            target = relationship.get("Target", "")
                            part = (
                                posixpath.normpath(posixpath.join(base, target))
                                if not target.startswith("/")
                                else target[1:]
                            )
                            if part in replacements:
                                relationship.set("Target", posixpath.relpath(replacements[part][0], base or "."))
                        content = ElementTree.tostring(tree, encoding="utf-8", xml_declaration=True)
                    elif name == "[Content_Types].xml":
                        for item in list(types):
                            if item.get("PartName", "").lstrip("/") in replacements:
                                types.remove(item)
                        for new_name, _ in replacements.values():
                            ElementTree.SubElement(
                                types, f"{{{CONTENT_TYPES}}}Override", PartName="/" + new_name, ContentType="image/png"
                            )
                        content = ElementTree.tostring(types, encoding="utf-8", xml_declaration=True)
                    elif "/embeddings/" in name:
                        if not zipfile.is_zipfile(io.BytesIO(content)):
                            raise SlidePreparationError("Unsupported embedded object. Replace it with a static image.")
                        content = prepare(content, depth + 1)
                    output.writestr(name, content)
            if len(result.getvalue()) > MAX_PACKAGE_BYTES:
                raise SlidePreparationError("Prepared PowerPoint package exceeds the rendering limit")
            return result.getvalue()

    return prepare(payload, 0)
