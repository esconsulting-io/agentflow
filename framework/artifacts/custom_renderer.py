"""Strict contracts for tenant-authored custom artifact definitions."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import json
import math
import re
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, field_validator, model_validator

from framework.artifacts.a2mdx_components import (
    FormInput,
    form_input_definition,
    resolve_component_value,
    validate_component_values,
)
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
# Keep trailing whitespace separate from attributes so malformed tags cannot
# repeatedly repartition a long whitespace run. Preserve the four capture groups.
_TAG_RE = re.compile(r"<\s*+(/?)\s*+([A-Za-z][A-Za-z0-9]*+)\b((?:[^<>]*[^<>\s/])?)\s*+(/?)\s*+>")
_ATTR_RE = re.compile(r"(?<![A-Za-z0-9_:-])([A-Za-z_][A-Za-z0-9_:-]*+)\s*+=\s*+([\"'])(.*?)\2", re.DOTALL)
_INTERPOLATION_RE = re.compile(r"\{\{([^{}]+)\}\}")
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
        "Audio",
        "Video",
        "Document",
        "File",
        "Button",
        "List",
        "BarChart",
        "LineChart",
        "DonutChart",
        "ScatterChart",
        "BubbleChart",
        "HeatmapChart",
        "Ticket",
        "Map",
        "Slot",
        "Grid",
        "Metric",
        "Table",
        "Link",
        "Accordion",
        "Threshold",
        "Tabs",
        "Tab",
        "Steps",
        "Step",
        "Status",
        "Progress",
        "Timeline",
        "Kanban",
        "Calendar",
        "Diagram",
        "Filter",
        "Form",
        "Input",
    }
)
_LEAF_COMPONENTS = frozenset(
    {
        "Audio",
        "Calendar",
        "Diagram",
        "Document",
        "File",
        "Image",
        "Input",
        "Kanban",
        "Progress",
        "Status",
        "Timeline",
        "Video",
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


@dataclass(slots=True)
class _FormNodes:
    attributes: dict[str, str]
    inputs: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _MdxBlocks:
    surface_id: str
    root: str
    forms: dict[str, _FormNodes]
    enum_bound_keys: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class CustomArtifactForm:
    id: str
    title: str
    inputs: tuple[FormInput, ...]

    def validate_values(self, values: dict[str, JsonValue]) -> None:
        if set(values) != {item.id for item in self.inputs}:
            raise ValueError("Form responses must contain exactly the declared input IDs")
        for item in self.inputs:
            item.validate_value(values[item.id], submitting=True)


def _reject_surrounding_whitespace(value: str) -> str:
    if value != value.strip():
        raise ValueError("must not include leading or trailing whitespace")
    return value


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _validate_json_value(value: JsonValue, *, path: str, example_arrays: bool = False) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            _validate_json_value(child, path=f"{path}.{key}", example_arrays=example_arrays)
        return
    if isinstance(value, list):
        if example_arrays and not value:
            raise ValueError(f"{path} arrays must contain at least one example item to declare their shape")
        for index, child in enumerate(value):
            if example_arrays and index:
                _validate_runtime_value(value[0], child, path=f"{path}[{index}]")
            else:
                _validate_json_value(child, path=f"{path}[{index}]", example_arrays=example_arrays)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path} must be a finite number")


def _parse_a2mdx_blocks(source: str) -> _MdxBlocks:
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
    forms, enum_bound_keys = _validate_component_tree(root)
    return _MdxBlocks(surface_id, root, forms, enum_bound_keys)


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


def _validate_component_tree(root: str) -> tuple[dict[str, _FormNodes], dict[str, tuple[str, ...]]]:
    """Validate the tree; return its forms and each data key bound to an enumerated catalog attribute."""
    matches = list(_TAG_RE.finditer(root))
    if not matches:
        raise ValueError("@root must contain one JSX-like component tree")
    stack: list[tuple[str, dict[str, str], list[str]]] = []
    forms: dict[str, _FormNodes] = {}
    enum_bound_keys: dict[str, tuple[str, ...]] = {}
    ids: set[str] = set()
    root_count = 0
    component_count = 0
    cursor = 0
    for match in matches:
        text = root[cursor : match.start()].strip()
        if (
            text
            and stack
            and (
                stack[-1][0] in _LEAF_COMPONENTS
                or (stack[-1][0] == "Button" and (stack[-1][1].get("action") == "copy" or "call" in stack[-1][1]))
            )
        ):
            raise ValueError(f"{stack[-1][0]} cannot contain child components or text")
        if text and (not stack or stack[-1][0] in {"Tabs", "Tab", "Steps", "Step", "Filter", "Form", "Map"}):
            raise ValueError("A2MDX text must be inside a content component")
        cursor = match.end()
        closing, component, raw_attributes, self_closing = match.groups()
        if component not in _KNOWN_COMPONENTS:
            raise ValueError(f"A2MDX component '{component}' is not in the basic catalog")
        if closing:
            if raw_attributes.strip() or self_closing:
                raise ValueError("A2MDX closing tags cannot declare attributes")
            if not stack or stack[-1][0] != component:
                raise ValueError(f"A2MDX closing tag '</{component}>' does not match the open component")
            name, attributes, children = stack.pop()
            if name in {"Tabs", "Tab", "Steps", "Step", "Filter", "Form"} and not children:
                raise ValueError(f"{name} requires child components")
            if name == "Form" and not forms[attributes["id"]].inputs:
                raise ValueError("Form requires at least one Input")
            if name in {"Tabs", "Steps"} and "initial" in attributes and attributes["initial"] not in children:
                item = "Tab" if name == "Tabs" else "Step"
                raise ValueError(f"{name}.initial must name one of its direct {item} children")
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
        parent = stack[-1][0] if stack else None
        if parent in _LEAF_COMPONENTS or (
            parent == "Button" and (stack[-1][1].get("action") == "copy" or "call" in stack[-1][1])
        ):
            raise ValueError(f"{parent} cannot contain child components or text")
        if component == "Map" and any(item[0] == "Map" for item in stack):
            raise ValueError("Map cannot be nested inside another Map")
        required_parent = {"Tab": "Tabs", "Step": "Steps"}.get(component)
        if required_parent is not None and parent != required_parent:
            raise ValueError(f"{component} must be a direct child of {required_parent}")
        required_child = {"Tabs": "Tab", "Steps": "Step"}.get(parent) if parent is not None else None
        if required_child is not None and component != required_child:
            raise ValueError(f"{parent} may contain only direct {required_child} children")
        if component == "Steps" and any(item[0] in {"Tabs", "Steps", "Form"} for item in stack):
            raise ValueError("Steps cannot be nested inside Tabs, Steps, or Form")
        if component == "Tabs" and any(item[0] == "Steps" for item in stack):
            raise ValueError("Tabs cannot be nested inside Steps")
        active_form = next((item[1]["id"] for item in reversed(stack) if item[0] == "Form"), None)
        if component == "Form":
            if active_form is not None:
                raise ValueError("Form cannot be nested inside another Form")
            forms[component_id] = _FormNodes(attributes)
        elif component == "Input":
            if active_form is None:
                raise ValueError("Input must be inside a Form")
            inputs = forms[active_form].inputs
            inputs.append(attributes)
            if len(inputs) > 20:
                raise ValueError("Form cannot contain more than 20 inputs")
        if stack:
            stack[-1][2].append(component_id)
        component_count += 1
        if component_count > _MAX_COMPONENTS:
            raise ValueError(f"A2MDX cannot contain more than {_MAX_COMPONENTS} components")
        if not stack:
            root_count += 1
        if not self_closing:
            stack.append((component, attributes, []))
            if len(stack) > _MAX_COMPONENT_DEPTH:
                raise ValueError(f"A2MDX cannot nest components deeper than {_MAX_COMPONENT_DEPTH} levels")
        elif component in {"Tabs", "Tab", "Steps", "Step", "Filter", "Form"}:
            raise ValueError(f"{component} requires child components")

    if stack:
        raise ValueError(f"A2MDX component '<{stack[-1][0]}>' is not closed")
    if root[cursor:].strip():
        raise ValueError("A2MDX text must be inside a content component")
    if root_count != 1:
        raise ValueError("@root must contain exactly one top-level component")
    return forms, enum_bound_keys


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
    document = _parse_a2mdx_blocks(source)
    for match in _TAG_RE.finditer(document.root):
        if match[1] or match[2] != "Map" or match[4]:
            continue
        closing = next(tag for tag in _TAG_RE.finditer(document.root, match.end()) if tag[1] and tag[2] == "Map")
        if document.root[match.end() : closing.start()].strip():
            binding = _INTERPOLATION_RE.fullmatch(_parse_attributes(match[3])["markers"])
            if binding and not example_data.get(binding[1].strip()[1:]):
                raise ValueError("Map detail layout requires at least one representative example marker")
    _validate_component_values(document.root, example_data, content=example_data)


_ComponentPaths = dict[str, tuple[str | int, ...]]
_ComponentScope = tuple[dict[str, JsonValue], _ComponentPaths, tuple[str | int, ...]]


def _component_contexts(
    root: str, data: dict[str, JsonValue], content: dict[str, JsonValue]
) -> Iterator[tuple[str, dict[str, str], dict[str, JsonValue], _ComponentPaths, tuple[str | int, ...]]]:
    """Yield component bindings and canonical content paths, including each map detail instance."""
    contexts: list[_ComponentScope] = [(data, {key: (key,) for key in content}, ())]
    stack: list[list[_ComponentScope]] = []
    cursor = 0
    for match in _TAG_RE.finditer(root):
        text = root[cursor : match.start()]
        for scope, _paths, _scope_path in contexts:
            for binding in _INTERPOLATION_RE.finditer(text):
                if _lookup_data_path(scope, binding[1].strip()) is _MISSING:
                    raise ValueError(f"A2MDX interpolation paths are missing example data: {binding[1].strip()}")
        cursor = match.end()
        closing, component, raw_attributes, self_closing = match.groups()
        if closing:
            contexts = stack.pop()
            continue
        attributes = _parse_attributes(raw_attributes)
        for scope, paths, scope_path in contexts:
            yield component, attributes, scope, paths, scope_path
        if self_closing:
            continue
        stack.append(contexts)
        if component == "Map":
            binding = _INTERPOLATION_RE.fullmatch(attributes["markers"])
            # A template with no children retains the existing inline-marker contract.
            closing_map = next(tag for tag in _TAG_RE.finditer(root, match.end()) if tag[1] and tag[2] == "Map")
            tail = root[match.end() : closing_map.start()]
            if not tail.strip():
                continue
            if binding is None or binding[1].strip()[1:] not in content:
                raise ValueError("Map with details must bind markers from example_data and runtime content")
            key = binding[1].strip()[1:]
            markers = cast(list[dict[str, JsonValue]], content[key])
            contexts = []
            for index, marker in enumerate(markers):
                details = marker.get("details")
                if not isinstance(details, dict):
                    raise ValueError("Map with detail components requires details on every marker")
                scope = {**data, **{f"point.{field}": value for field, value in details.items()}}
                paths: _ComponentPaths = {key: (key,) for key in content}
                paths.update({f"point.{field}": (key, index, "details", field) for field in details})
                contexts.append((scope, paths, (key, index, "details")))


def _validate_component_values(root: str, data: dict[str, JsonValue], *, content: dict[str, JsonValue]) -> None:
    for component, attributes, scope, paths, _scope_path in _component_contexts(root, data, content):
        validate_component_values(component, attributes, scope)
        if component == "Button" and "call" in attributes:
            for attribute in ("input", "result"):
                binding = _INTERPOLATION_RE.fullmatch(attributes[attribute])
                if binding is None or binding[1].strip()[1:] not in paths:
                    raise ValueError(f"Button.{attribute} must bind data from example_data and runtime content")
        if component in {"Audio", "Video", "Image", "Document", "File"}:
            for attribute in ("file", "captions"):
                if attribute not in attributes:
                    continue
                binding = _INTERPOLATION_RE.fullmatch(attributes[attribute])
                if binding is None or binding[1].strip()[1:] not in paths:
                    raise ValueError(f"{component}.{attribute} must bind data from example_data and runtime content")


def validate_custom_artifact_component_data(source: str, content: dict[str, JsonValue]) -> None:
    """Validate the saved layout against a runtime payload, including component value types."""
    document = _parse_a2mdx_blocks(source)
    _validate_component_values(document.root, content, content=content)


@dataclass(frozen=True)
class A2mdxAssetReference:
    component: Literal["Image", "Audio", "Video", "Caption", "Document", "File"]
    file_id: str
    path: tuple[str | int, ...]


def a2mdx_asset_references(source: str, content: dict[str, JsonValue]) -> list[A2mdxAssetReference]:
    """Collect attachment uses from an already validated component tree and payload."""
    document = _parse_a2mdx_blocks(source)
    references = []
    for component, attributes, scope, paths, _scope_path in _component_contexts(document.root, content, content):
        if component not in {"Image", "Audio", "Video", "Document", "File"}:
            continue
        for attribute in ("file", "captions"):
            if attribute not in attributes:
                continue
            binding = _INTERPOLATION_RE.fullmatch(attributes[attribute])
            assert binding is not None  # Component validation owns the binding contract.
            key = binding[1].strip()[1:]
            if attribute == "file":
                value = cast(dict[str, str], scope[key])
                references.append(
                    A2mdxAssetReference(
                        cast(Literal["Image", "Audio", "Video", "Document", "File"], component),
                        value["file_id"],
                        (*paths[key], "file_id"),
                    )
                )
            else:
                for index, track in enumerate(cast(list[dict[str, JsonValue]], scope[key])):
                    references.append(
                        A2mdxAssetReference(
                            "Caption",
                            cast(str, track["file_id"]),
                            (*paths[key], index, "file_id"),
                        )
                    )
    return references


def custom_artifact_maps(
    source: str, content: dict[str, JsonValue]
) -> dict[str, tuple[str, list[dict[str, JsonValue]]]]:
    """Resolve map identities and markers using the saved A2MDX binding rules."""
    document = _parse_a2mdx_blocks(source)
    data = content
    _validate_component_values(document.root, data, content=content)
    return {
        attributes["id"]: (
            attributes.get("title", "Locations"),
            cast(
                list[dict[str, JsonValue]],
                (
                    _lookup_data_path(scope, attributes["markers"][2:-2].strip())
                    if _INTERPOLATION_RE.fullmatch(attributes["markers"])
                    else json.loads(attributes["markers"])
                ),
            ),
        )
        for component, attributes, scope, _paths, _scope_path in _component_contexts(document.root, data, content)
        if component == "Map"
    }


def custom_artifact_visuals(source: str, content: dict[str, JsonValue]) -> dict[str, tuple[str, str]]:
    """Resolve declared visual identities using the same component scopes as rendering."""
    document = _parse_a2mdx_blocks(source)
    data = content
    return {
        attributes["id"]: (
            "Image" if component == "Image" else "Chart",
            attributes.get("alt", attributes.get("title", component)),
        )
        for component, attributes, _scope, _paths, _scope_path in _component_contexts(document.root, data, content)
        if component in {"Image", "BarChart", "LineChart", "DonutChart", "ScatterChart", "BubbleChart", "HeatmapChart"}
    }


def custom_artifact_component(
    source: str,
    content: dict[str, JsonValue],
    component_name: str,
    component_id: str,
    context_path: tuple[str | int, ...],
) -> tuple[dict[str, JsonValue], _ComponentPaths]:
    """Resolve one saved component in its exact data context for authorized user actions."""
    document = _parse_a2mdx_blocks(source)
    data = content
    _validate_component_values(document.root, data, content=content)
    for component, attributes, scope, paths, path in _component_contexts(document.root, data, content):
        if component == component_name and attributes["id"] == component_id and path == context_path:
            resolved = {name: resolve_component_value(value, scope) for name, value in attributes.items()}
            bindings = {}
            for name, value in attributes.items():
                binding = _INTERPOLATION_RE.fullmatch(value)
                if binding and binding[1].strip()[1:] in paths:
                    bindings[name] = paths[binding[1].strip()[1:]]
            return resolved, bindings
    raise ValueError("This artifact does not declare the component in the selected context")


def custom_artifact_forms(
    source: str, content: dict[str, JsonValue], context_path: tuple[str | int, ...] = ()
) -> dict[str, CustomArtifactForm]:
    """Resolve only forms actually declared by the validated saved definition."""
    document = _parse_a2mdx_blocks(source)
    data = content
    _validate_component_values(document.root, data, content=content)
    return {
        attributes["id"]: CustomArtifactForm(
            id=attributes["id"],
            title=str(resolve_component_value(attributes["title"], scope)),
            inputs=tuple(form_input_definition(item, scope) for item in document.forms[attributes["id"]].inputs),
        )
        for component, attributes, scope, _paths, path in _component_contexts(document.root, data, content)
        if component == "Form" and path == context_path
    }


def custom_artifact_button_form(
    source: str, content: dict[str, JsonValue], button_id: str, context_path: tuple[str | int, ...]
) -> CustomArtifactForm | None:
    """Use the containing Form's existing input contract for a button call."""
    document = _parse_a2mdx_blocks(source)
    stack: list[tuple[str, dict[str, str]]] = []
    for closing, component, raw, self_closing in _TAG_RE.findall(document.root):
        if closing:
            stack.pop()
            continue
        attributes = _parse_attributes(raw)
        if component == "Button" and attributes["id"] == button_id:
            form = next((attrs["id"] for name, attrs in reversed(stack) if name == "Form"), None)
            return custom_artifact_forms(source, content, context_path)[form] if form else None
        if not self_closing:
            stack.append((component, attributes))
    raise ValueError("This artifact does not declare the button")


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
        component_keys = {key for keys in component_data_contracts(self.mdx.source).values() for key in keys}
        for key, value in self.example_data.items():
            _validate_json_value(value, path=f"example_data.{key}", example_arrays=key not in component_keys)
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


def component_data_contracts(mdx_source: str) -> dict[str, set[str]]:
    """Datasets owned by explicit component schemas instead of representative row shapes."""
    contracts: dict[str, set[str]] = {}
    for match in _TAG_RE.finditer(_parse_a2mdx_blocks(mdx_source).root):
        closing, component, raw_attributes, _ = match.groups()
        attribute = {
            "Calendar": "rows",
            "Timeline": "rows",
            "Kanban": "rows",
            "Map": "markers",
            "Diagram": "graph",
            "Video": "captions",
        }.get(component)
        if closing or attribute is None:
            continue
        attributes = _parse_attributes(raw_attributes)
        for attribute_name in ("markers", "regions") if component == "Map" else (attribute,):
            binding = _INTERPOLATION_RE.fullmatch(attributes.get(attribute_name, ""))
            if binding and binding[1].strip().startswith("/"):
                owner = "Map.regions" if component == "Map" and attribute_name == "regions" else component
                contracts.setdefault(owner, set()).add(binding[1].strip()[1:])
    return contracts


def enum_bound_data_keys(source: str) -> dict[str, tuple[str, ...]]:
    """Return each data key the tree binds to an enumerated catalog attribute, with its allowed values."""
    return _parse_a2mdx_blocks(source).enum_bound_keys


def validate_custom_artifact_runtime_data(
    example_data: dict[str, JsonValue],
    content: dict[str, JsonValue],
    *,
    mdx_source: str | None = None,
) -> None:
    """Validate declared data; Explicit component schemas own their declared row shapes."""
    contracts = component_data_contracts(mdx_source) if mdx_source is not None else {}
    component_keys = {key for keys in contracts.values() for key in keys}
    _validate_runtime_value(example_data, content, path="data", component_keys=component_keys)
    if mdx_source is not None:
        validate_custom_artifact_component_data(mdx_source, content)


def _validate_runtime_value(
    example: JsonValue, value: JsonValue, *, path: str, component_keys: set[str] | None = None
) -> None:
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
            if path == "data" and component_keys is not None and key in component_keys:
                continue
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
    "A2mdxAssetReference",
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
    "component_data_contracts",
    "a2mdx_asset_references",
]
