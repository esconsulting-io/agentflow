"""Strict contracts for tenant-authored custom artifact definitions."""

from __future__ import annotations

import json
import math
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, field_validator, model_validator

from framework.artifacts.state_models import ArtifactStreamStatus

CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY = "custom_artifact_authoring"
CUSTOM_ARTIFACT_DRAFT_TYPE = "draft_artifact_renderer"
CUSTOM_ARTIFACT_DEFAULT_CATALOG = "basic"
CUSTOM_ARTIFACT_MDX_MAX_BYTES = 65_536
CUSTOM_ARTIFACT_DATA_MAX_BYTES = 65_536

_SURFACE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_COMPONENT_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
_DIRECTIVE_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_-]*)([^\n]*)$", re.MULTILINE)
_SURFACE_ARGS_RE = re.compile(r"^\s+([a-z][a-z0-9-]{0,63})(?:\s+catalog=(?:\"([^\"]+)\"|'([^']+)'|([^\s]+)))?\s*$")
_TAG_RE = re.compile(r"<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)\b([^<>]*?)(/?)\s*>")
_ATTR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_:-]*)\s*=\s*([\"'])(.*?)\2", re.DOTALL)
_INTERPOLATION_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")
_WHOLE_INTERPOLATION_RE = re.compile(r"\{\{\s*/([^}/\s]+)\s*\}\}")
_KNOWN_COMPONENTS = frozenset(
    {
        "Column",
        "Row",
        "Card",
        "Text",
        "Markdown",
        "Divider",
        "Image",
        "Button",
        "List",
        "BarChart",
        "Ticket",
        "Map",
        "Slot",
    }
)
_CATALOG_ATTRIBUTE_ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("Text", "variant"): ("h1", "h2", "h3", "caption", "body", "eyebrow", "monospace"),
    ("Text", "tone"): ("neutral", "positive", "warning", "critical", "info"),
    ("Column", "gap"): ("none", "xs", "sm", "md", "lg"),
    ("Row", "align"): ("start", "center", "end"),
    ("Row", "justify"): ("start", "center", "end", "between"),
    ("Button", "variant"): ("primary", "secondary", "ghost"),
}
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


def _parse_a2mdx_blocks(source: str) -> tuple[str, str, dict[str, tuple[str, ...]]]:
    if len(source.encode()) > CUSTOM_ARTIFACT_MDX_MAX_BYTES:
        raise ValueError(f"A2MDX source cannot exceed {CUSTOM_ARTIFACT_MDX_MAX_BYTES} bytes")
    directives = list(_DIRECTIVE_RE.finditer(source))
    names = [match.group(1) for match in directives]
    if names != ["surface", "root"]:
        raise ValueError("A2MDX directives must be exactly @surface then @root")
    if directives[0].start() != 0:
        raise ValueError("A2MDX source must begin with @surface")
    if directives[1].group(2).strip():
        raise ValueError("@root must not declare arguments")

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

    root = blocks["root"]
    if not root:
        raise ValueError("@root must contain one component tree")
    return surface_id, root, _validate_component_tree(root)


def _parse_attributes(raw: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    consumed = [False] * len(raw)
    for match in _ATTR_RE.finditer(raw):
        name = match.group(1)
        if name in attributes:
            raise ValueError(f"A2MDX component attribute '{name}' is duplicated")
        attributes[name] = match.group(3)
        for index in range(match.start(), match.end()):
            consumed[index] = True
    remainder = "".join(character for index, character in enumerate(raw) if not consumed[index])
    if remainder.strip():
        raise ValueError("A2MDX component attributes must use quoted string values")
    return attributes


def _validate_component_tree(root: str) -> dict[str, tuple[str, ...]]:
    """Validate the tree and return each data key bound to an enumerated catalog attribute."""
    matches = list(_TAG_RE.finditer(root))
    if not matches:
        raise ValueError("@root must contain one JSX-like component tree")
    stack: list[str] = []
    ids: set[str] = set()
    enum_bound_keys: dict[str, tuple[str, ...]] = {}
    root_count = 0
    component_count = 0
    for match in matches:
        closing, component, raw_attributes, self_closing = match.groups()
        if component not in _KNOWN_COMPONENTS:
            raise ValueError(f"A2MDX component '{component}' is not in the basic catalog")
        if closing:
            if raw_attributes.strip() or self_closing:
                raise ValueError("A2MDX closing tags cannot declare attributes")
            if not stack or stack.pop() != component:
                raise ValueError(f"A2MDX closing tag '</{component}>' does not match the open component")
            continue

        attributes = _parse_attributes(raw_attributes)
        component_id = attributes.get("id")
        if component_id is None or _COMPONENT_ID_RE.fullmatch(component_id) is None:
            raise ValueError(f"A2MDX component '{component}' must declare a valid stable id")
        if component_id in ids:
            raise ValueError(f"A2MDX component id '{component_id}' is duplicated")
        ids.add(component_id)
        for attribute, value in attributes.items():
            allowed = _CATALOG_ATTRIBUTE_ENUMS.get((component, attribute))
            binding = _WHOLE_INTERPOLATION_RE.fullmatch(value)
            if allowed is None or binding is None:
                continue
            key = binding.group(1)
            shared_values = tuple(value for value in enum_bound_keys.get(key, allowed) if value in allowed)
            if not shared_values:
                raise ValueError(f"A2MDX data key '{key}' is bound to attributes with no common allowed values")
            enum_bound_keys[key] = shared_values
        component_count += 1
        if component_count > _MAX_COMPONENTS:
            raise ValueError(f"A2MDX cannot contain more than {_MAX_COMPONENTS} components")
        if not stack:
            root_count += 1
        if not self_closing:
            stack.append(component)
            if len(stack) > _MAX_COMPONENT_DEPTH:
                raise ValueError(f"A2MDX cannot nest components deeper than {_MAX_COMPONENT_DEPTH} levels")

    if stack:
        raise ValueError(f"A2MDX component '<{stack[-1]}>' is not closed")
    if root_count != 1:
        raise ValueError("@root must contain exactly one top-level component")
    return enum_bound_keys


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
    _surface_id, _root, _enum_bound_keys = _parse_a2mdx_blocks(source)
    interpolation_paths = {match.group(1).strip() for match in _INTERPOLATION_RE.finditer(source)}
    missing_paths = sorted(path for path in interpolation_paths if _lookup_data_path(example_data, path) is _MISSING)
    if missing_paths:
        raise ValueError(f"A2MDX interpolation paths are missing example data: {', '.join(missing_paths)}")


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


def enum_bound_data_keys(source: str) -> dict[str, tuple[str, ...]]:
    """Return each data key the tree binds to an enumerated catalog attribute, with its allowed values."""
    _surface_id, _root, enum_bound_keys = _parse_a2mdx_blocks(source)
    return enum_bound_keys


def validate_custom_artifact_runtime_data(
    example_data: dict[str, JsonValue],
    content: dict[str, JsonValue],
) -> None:
    """Validate runtime-only data against the catalog's representative shape."""
    _validate_runtime_value(example_data, content, path="data")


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
    "CustomArtifactAuthoringContext",
    "CustomArtifactDraftContent",
    "CustomArtifactDefinition",
    "CustomArtifactDraftState",
    "CustomArtifactMdxDocument",
    "enum_bound_data_keys",
    "validate_custom_artifact_mdx_definition",
    "validate_custom_artifact_runtime_data",
]
