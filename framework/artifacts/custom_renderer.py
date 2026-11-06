"""Strict contracts for tenant-authored custom artifact definitions."""

from __future__ import annotations

import html
import json
import math
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, field_validator, model_validator

from framework.artifacts.a2mdx_contract import (
    COMPONENT_CONTRACT,
    A2MdxNode,
    required_paths,
    validate_tree_data,
    validate_tree_structure,
)
from framework.artifacts.state_models import ArtifactStreamStatus

CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY = "custom_artifact_authoring"
CUSTOM_ARTIFACT_DRAFT_TYPE = "draft_artifact_renderer"
CUSTOM_ARTIFACT_DEFAULT_CATALOG = "basic"
CUSTOM_ARTIFACT_MDX_MAX_BYTES = 65_536
CUSTOM_ARTIFACT_DATA_MAX_BYTES = 65_536
CUSTOM_ARTIFACT_TITLE_GUIDANCE = (
    "Include a top-level `title` string naming this particular artifact instance, for example "
    "`Alex Riviera Membership Freeze Form`. Use the person or subject and purpose supported by the conversation; "
    "never invent a name. `title` is optional presentation metadata accepted in addition to the example's fields, "
    "even when the example has no title. All other example keys and value types remain exact. "
    "If the example already defines `title`, preserve that field's declared value type."
)


def is_generated_custom_artifact_type(artifact_type: str) -> bool:
    return re.fullmatch(r"custom_artifact_[a-f0-9]{32}", artifact_type) is not None


_SURFACE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_COMPONENT_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
_DIRECTIVE_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_-]*)([^\n]*)$", re.MULTILINE)
_SURFACE_ARGS_RE = re.compile(r"^\s+([a-z][a-z0-9-]{0,63})(?:\s+catalog=(?:\"([^\"]+)\"|'([^']+)'|([^\s]+)))?\s*$")
_TAG_RE = re.compile(r"<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)\b([^<>]*?)(/?)\s*>")
_ATTR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_:-]*)\s*=\s*([\"'])(.*?)\2", re.DOTALL)
_INTERPOLATION_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")
_KNOWN_COMPONENTS = frozenset(COMPONENT_CONTRACT)
_MAX_COMPONENTS = 128
_MAX_COMPONENT_DEPTH = 32
_MISSING = object()


def _reject_surrounding_whitespace(value: str) -> str:
    if value != value.strip():
        raise ValueError("must not include leading or trailing whitespace")
    return value


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _validate_json_value(value: JsonValue, *, path: str, representative_arrays: bool = False) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            _validate_json_value(child, path=f"{path}.{key}", representative_arrays=representative_arrays)
        return
    if isinstance(value, list):
        if representative_arrays and len(value) != 1:
            raise ValueError(f"{path} arrays must contain exactly one representative item")
        for index, child in enumerate(value):
            _validate_json_value(child, path=f"{path}[{index}]", representative_arrays=representative_arrays)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path} must be a finite number")


def _parse_a2mdx_blocks(source: str) -> tuple[str, dict[str, JsonValue], A2MdxNode]:
    if len(source.encode()) > CUSTOM_ARTIFACT_MDX_MAX_BYTES:
        raise ValueError(f"A2MDX source cannot exceed {CUSTOM_ARTIFACT_MDX_MAX_BYTES} bytes")
    directives = list(_DIRECTIVE_RE.finditer(source))
    names = [match.group(1) for match in directives]
    if names not in (["surface", "root"], ["surface", "data", "root"]):
        raise ValueError("A2MDX directives must be exactly @surface, optional @data, then @root")
    if directives[0].start() != 0:
        raise ValueError("A2MDX source must begin with @surface")

    surface_match = _SURFACE_ARGS_RE.fullmatch(directives[0].group(2))
    if surface_match is None:
        raise ValueError("@surface must declare a kebab-case id and optional catalog=basic")
    surface_id = surface_match.group(1)
    if _SURFACE_ID_RE.fullmatch(surface_id) is None:
        raise ValueError("A2MDX surface id is invalid")
    catalog_id = next((value for value in surface_match.groups()[1:] if value is not None), None)
    if catalog_id is not None and catalog_id != CUSTOM_ARTIFACT_DEFAULT_CATALOG:
        raise ValueError("A2MDX supports only catalog=basic")

    blocks: dict[str, str] = {}
    for index, directive in enumerate(directives):
        body_start = directive.end() + (1 if source[directive.end() :].startswith("\n") else 0)
        body_end = directives[index + 1].start() if index + 1 < len(directives) else len(source)
        blocks[directive.group(1)] = source[body_start:body_end].strip("\n")

    data: dict[str, JsonValue] = {}
    if "data" in blocks:
        try:
            parsed_data = json.loads(blocks["data"])
        except json.JSONDecodeError as exc:
            raise ValueError(f"@data block is not valid JSON: {exc}") from exc
        if not isinstance(parsed_data, dict):
            raise ValueError("@data block must be a JSON object")
        data = parsed_data
        _validate_json_value(data, path="@data")

    root = blocks["root"]
    if not root:
        raise ValueError("@root must contain one component tree")
    return surface_id, data, _validate_component_tree(root)


def _parse_attributes(raw: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    consumed = [False] * len(raw)
    for match in _ATTR_RE.finditer(raw):
        name = match.group(1)
        if name in attributes:
            raise ValueError(f"A2MDX component attribute '{name}' is duplicated")
        attributes[name] = _decode_entities(match.group(3))
        for index in range(match.start(), match.end()):
            consumed[index] = True
    remainder = "".join(character for index, character in enumerate(raw) if not consumed[index])
    if remainder.strip():
        raise ValueError("A2MDX component attributes must use quoted string values")
    return attributes


def _decode_entities(value: str) -> str:
    return re.sub(r"&(?:#\d+|#x[\da-fA-F]+|amp|apos|gt|lt|quot);", lambda match: html.unescape(match.group()), value)


def _validate_component_tree(root: str) -> A2MdxNode:
    matches = list(_TAG_RE.finditer(root))
    if not matches:
        raise ValueError("@root must contain one JSX-like component tree")
    stack: list[A2MdxNode] = []
    roots: list[A2MdxNode] = []
    ids: set[str] = set()
    component_count = 0
    cursor = 0

    def append_text(text: str) -> None:
        if stack:
            stack[-1].text += _decode_entities(text)
        elif text.strip():
            raise ValueError("@root must contain exactly one component tree")

    for match in matches:
        append_text(root[cursor : match.start()])
        cursor = match.end()
        closing, component, raw_attributes, self_closing = match.groups()
        if component not in _KNOWN_COMPONENTS:
            raise ValueError(f"A2MDX component '{component}' is not in the basic catalog")
        if closing:
            if raw_attributes.strip() or self_closing:
                raise ValueError("A2MDX closing tags cannot declare attributes")
            if not stack or stack.pop().name != component:
                raise ValueError(f"A2MDX closing tag '</{component}>' does not match the open component")
            continue
        attributes = _parse_attributes(raw_attributes)
        component_id = attributes.get("id")
        if component_id is None or not _COMPONENT_ID_RE.fullmatch(component_id):
            raise ValueError(f"A2MDX component '{component}' must declare a valid stable id")
        if component_id in ids:
            raise ValueError(f"A2MDX component id '{component_id}' is duplicated")
        ids.add(component_id)
        component_count += 1
        if component_count > _MAX_COMPONENTS:
            raise ValueError(f"A2MDX cannot contain more than {_MAX_COMPONENTS} components")
        node = A2MdxNode(component, attributes)
        if stack:
            stack[-1].children.append(node)
        else:
            roots.append(node)
        if not self_closing:
            stack.append(node)
            if len(stack) > _MAX_COMPONENT_DEPTH:
                raise ValueError(f"A2MDX cannot nest components deeper than {_MAX_COMPONENT_DEPTH} levels")
    append_text(root[cursor:])
    if stack:
        raise ValueError(f"A2MDX component '<{stack[-1].name}>' is not closed")
    if len(roots) != 1:
        raise ValueError("@root must contain exactly one top-level component")
    validate_tree_structure(roots[0])
    return roots[0]


def _lookup_data_path(data: dict[str, JsonValue], path: str) -> JsonValue | object:
    if not path.startswith("/") or len(path) == 1:
        return _MISSING
    return data.get(path[1:], _MISSING)


def validate_custom_artifact_mdx_definition(
    source: str,
    example_data: dict[str, JsonValue],
    *,
    catalog_id: str = CUSTOM_ARTIFACT_DEFAULT_CATALOG,
) -> None:
    if catalog_id != CUSTOM_ARTIFACT_DEFAULT_CATALOG:
        raise ValueError("A2MDX supports only catalog_id='basic'")
    if _json_size(example_data) > CUSTOM_ARTIFACT_DATA_MAX_BYTES:
        raise ValueError(f"example_data cannot exceed {CUSTOM_ARTIFACT_DATA_MAX_BYTES} bytes")
    _surface_id, inline_data, root = _parse_a2mdx_blocks(source)
    merged_data = {**inline_data, **example_data}
    interpolation_paths = required_paths(root)
    missing_paths = sorted(path for path in interpolation_paths if _lookup_data_path(merged_data, path) is _MISSING)
    if missing_paths:
        raise ValueError(f"A2MDX interpolation paths are missing example data: {', '.join(missing_paths)}")
    validate_tree_data(root, merged_data)


class CustomArtifactMdxDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=CUSTOM_ARTIFACT_MDX_MAX_BYTES)
    catalog_id: Literal["basic"]

    @model_validator(mode="after")
    def validate_document(self) -> CustomArtifactMdxDocument:
        _parse_a2mdx_blocks(self.source)
        return self


class CustomArtifactAuthoringContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=1024)
    available: bool = Field(default=True, strict=True)

    @field_validator("label", "description")
    @classmethod
    def reject_surrounding_whitespace(cls, value: str) -> str:
        return _reject_surrounding_whitespace(value)


class CustomArtifactDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mdx: CustomArtifactMdxDocument
    example_data: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_definition(self) -> CustomArtifactDefinition:
        _validate_json_value(self.example_data, path="example_data", representative_arrays=True)
        validate_custom_artifact_mdx_definition(
            self.mdx.source,
            self.example_data,
            catalog_id=self.mdx.catalog_id,
        )
        return self


CustomArtifactDraftContent = CustomArtifactDefinition


class CustomArtifactDraftState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    saved: bool = False
    saved_at: str | None = None
    saved_artifact_id: UUID | None = None
    assigned: StrictBool = False


def extract_mdx_data_block(source: str) -> dict[str, JsonValue]:
    """Return the validated inline ``@data`` object from an A2MDX document."""
    _surface_id, data, _root = _parse_a2mdx_blocks(source)
    return data


def validate_custom_artifact_runtime_data(
    example_data: dict[str, JsonValue],
    content: dict[str, JsonValue],
    *,
    source: str | None = None,
) -> None:
    """Validate runtime-only data against the catalog's representative shape."""
    if "title" not in example_data and "title" in content:
        title = content["title"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError("artifact data.title must be a non-empty string")
        content = {key: value for key, value in content.items() if key != "title"}
    _validate_runtime_value(example_data, content, path="data")
    if source is not None:
        _surface_id, inline_data, root = _parse_a2mdx_blocks(source)
        validate_tree_data(root, {**inline_data, **content})


def _validate_runtime_value(example: JsonValue, value: JsonValue, *, path: str) -> None:
    if isinstance(example, dict):
        if not isinstance(value, dict):
            raise ValueError(f"artifact {path} must be an object")
        missing = sorted(set(example) - set(value))
        unknown = sorted(set(value) - set(example))
        if missing or unknown:
            details = []
            if missing:
                details.append(f"missing: {', '.join(missing)}")
            if unknown:
                details.append(f"unknown: {', '.join(unknown)}")
            raise ValueError(f"artifact {path} keys must match example_data ({'; '.join(details)})")
        for key, child_example in example.items():
            _validate_runtime_value(child_example, value[key], path=f"{path}.{key}")
        return
    if isinstance(example, list):
        if not isinstance(value, list):
            raise ValueError(f"artifact {path} must be an array")
        if example:
            for index, item in enumerate(value):
                _validate_runtime_value(example[0], item, path=f"{path}[{index}]")
        return
    if isinstance(example, bool):
        if not isinstance(value, bool):
            raise ValueError(f"artifact {path} must be a boolean")
        return
    if isinstance(example, (int, float)) and not isinstance(example, bool):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"artifact {path} must be a finite number")
        return
    if example is None:
        if value is not None:
            raise ValueError(f"artifact {path} must be null")
        return
    if not isinstance(value, str):
        raise ValueError(f"artifact {path} must be a string")


__all__ = [
    "CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY",
    "CUSTOM_ARTIFACT_DATA_MAX_BYTES",
    "CUSTOM_ARTIFACT_DEFAULT_CATALOG",
    "CUSTOM_ARTIFACT_DRAFT_TYPE",
    "CUSTOM_ARTIFACT_MDX_MAX_BYTES",
    "CUSTOM_ARTIFACT_TITLE_GUIDANCE",
    "CustomArtifactAuthoringContext",
    "CustomArtifactDraftContent",
    "CustomArtifactDefinition",
    "CustomArtifactDraftState",
    "CustomArtifactMdxDocument",
    "extract_mdx_data_block",
    "is_generated_custom_artifact_type",
    "validate_custom_artifact_mdx_definition",
    "validate_custom_artifact_runtime_data",
]
