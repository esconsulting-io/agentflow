"""Strict contracts for tenant-authored custom artifact definitions."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import html
import json
import math
import re
from typing import Literal, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)

from agentflow_core.artifacts.a2mdx_bindings import MISSING, iter_bindings, lookup_data_path, match_binding
from agentflow_core.artifacts.a2mdx_components import (
    FormInput,
    form_input_definition,
    resolve_component_value,
    validate_component_values,
)
from agentflow_core.artifacts.a2mdx_contract import (
    COMPONENT_CONTRACT,
    A2MdxLocation,
    A2MdxNode,
    validate_node_data,
    validate_tree_structure,
    walk_nodes,
)
from agentflow_core.artifacts.state_models import ArtifactStreamStatus
from agentflow_core.utils.validation import is_unpadded_str

CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY = "custom_artifact_authoring"
CUSTOM_ARTIFACT_DRAFT_TYPE = "draft_artifact_renderer"
_CATALOG_ID = "basic"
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
# Keep trailing whitespace separate from attributes so malformed tags cannot
# repeatedly repartition a long whitespace run. Preserve the four capture groups.
_TAG_RE = re.compile(r"<\s*+(/?)\s*+([A-Za-z][A-Za-z0-9]*+)\b((?:[^<>]*[^<>\s/])?)\s*+(/?)\s*+>")
_ATTR_RE = re.compile(r"(?<![A-Za-z0-9_:-])([A-Za-z_][A-Za-z0-9_:-]*+)\s*+=\s*+([\"'])(.*?)\2", re.DOTALL)
_WHOLE_INTERPOLATION_RE = re.compile(r"\{\{\s*/([^}/\s]+)\s*\}\}")
_KNOWN_COMPONENTS = frozenset(COMPONENT_CONTRACT)
_CONTAINER_COMPONENTS = frozenset(
    name for name, spec in COMPONENT_CONTRACT.items() if spec.get("catalog", {}).get("children") == "required"
)
_LEAF_COMPONENTS = frozenset(
    name for name, spec in COMPONENT_CONTRACT.items() if spec.get("catalog", {}).get("children") == "none"
)
_CATALOG_ATTRIBUTE_ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    **{
        (component, attribute): tuple(values)
        for component, spec in COMPONENT_CONTRACT.items()
        for attribute, values in spec.get("catalog", {}).get("enums", {}).items()
    },
    **{
        (component, attribute): tuple(kind[5:].split(","))
        for component, spec in COMPONENT_CONTRACT.items()
        for attribute, kind in spec.get("attributes", {}).items()
        if kind.startswith("enum:")
    },
}
_MAX_COMPONENTS = 128
_MAX_COMPONENT_DEPTH = 32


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
    data: dict[str, JsonValue]
    tree: A2MdxNode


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


def reject_surrounding_whitespace(value: str) -> str:
    if not is_unpadded_str(value):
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


def _parse_a2mdx_blocks(source: str, location: A2MdxLocation | None = None) -> _MdxBlocks:
    if len(source.encode()) > CUSTOM_ARTIFACT_MDX_MAX_BYTES:
        raise ValueError(f"A2MDX source cannot exceed {CUSTOM_ARTIFACT_MDX_MAX_BYTES} bytes")
    directives = list(_DIRECTIVE_RE.finditer(source))
    names = [match.group(1) for match in directives]
    if names not in (["surface", "root"], ["surface", "data", "root"]):
        if location is not None:
            expected = ["surface", "data", "root"] if names[1:2] == ["data"] else ["surface", "root"]
            location.offset = next(
                (m.start() for i, m in enumerate(directives) if i >= len(expected) or m[1] != expected[i]),
                len(source.rstrip()),
            )
        raise ValueError("A2MDX directives must be exactly @surface, optional @data constants, then @root")
    if directives[0].start() != 0:
        raise ValueError("A2MDX source must begin with @surface")
    for directive in directives[1:]:
        if directive.group(2).strip():
            if location is not None:
                location.offset = directive.start()
            raise ValueError(f"@{directive.group(1)} must not declare arguments")

    surface_match = _SURFACE_ARGS_RE.fullmatch(directives[0].group(2))
    if surface_match is None:
        raise ValueError("@surface must declare a kebab-case id and optional catalog=basic")
    surface_id = surface_match.group(1)
    if _SURFACE_ID_RE.fullmatch(surface_id) is None:
        raise ValueError("A2MDX surface id is invalid")
    catalog_id = next((value for value in surface_match.groups()[1:] if value is not None), None)
    if catalog_id is not None and catalog_id != _CATALOG_ID:
        raise ValueError("A2MDX supports only catalog=basic")

    blocks: dict[str, str] = {}
    for index, directive in enumerate(directives):
        body_start = directive.end() + (1 if source[directive.end() :].startswith("\n") else 0)
        body_end = directives[index + 1].start() if index + 1 < len(directives) else len(source)
        blocks[directive.group(1)] = source[body_start:body_end].strip("\n")

    data: dict[str, JsonValue] = {}
    if "data" in blocks:
        if location is not None:
            location.offset = source.index(blocks["data"], directives[1].end())
        try:
            data = json.loads(blocks["data"])
        except json.JSONDecodeError as exc:
            if location is not None:
                location.offset += exc.pos
            raise ValueError(f"@data constants must be valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("@data constants must be a JSON object")
        _validate_json_value(data, path="@data")
    root = blocks["root"]
    if location is not None:
        location.root_start = source.index(root, directives[-1].end())
        location.offset = location.root_start
    if not root:
        raise ValueError("@root must contain one component tree")
    forms, enum_bound_keys, tree = _validate_component_tree(root, location)
    return _MdxBlocks(surface_id, root, forms, enum_bound_keys, data, tree)


def _rejects_children(component: str, attributes: dict[str, str]) -> bool:
    """Leaf components, copy buttons and call buttons render no child components or text."""
    return component in _LEAF_COMPONENTS or (
        component == "Button" and (attributes.get("action") == "copy" or "call" in attributes)
    )


def _bound_key(value: str) -> str | None:
    """The data key of a whole ``{{/key}}`` binding, or ``None`` when the value is not one binding."""
    binding = match_binding(value)
    return binding[1].strip()[1:] if binding is not None else None


def _decode_entities(value: str) -> str:
    return re.sub(r"&(?:#\d+|#x[\da-fA-F]+|amp|apos|gt|lt|quot);", lambda match: html.unescape(match.group()), value)


def _merged_data(document: _MdxBlocks, content: dict[str, JsonValue]) -> dict[str, JsonValue]:
    if collisions := document.data.keys() & content.keys():
        raise ValueError(f"@data constants cannot shadow payload keys: {', '.join(sorted(collisions))}")
    pending = [document.tree]
    while pending:
        node = pending.pop()
        if COMPONENT_CONTRACT[node.name].get("binding") and node.attributes["bind"][1:] in document.data:
            raise ValueError(
                "Input binding initial values belong in example_data and runtime payload, not @data constants"
            )
        pending.extend(node.children)
    return {**document.data, **content}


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


_OpenComponent = tuple[str, dict[str, str], list[str]]


def _check_text_placement(stack: list[_OpenComponent]) -> None:
    if stack and _rejects_children(stack[-1][0], stack[-1][1]):
        raise ValueError(f"{stack[-1][0]} cannot contain child components or text")
    if not stack or stack[-1][0] in _CONTAINER_COMPONENTS | {"Map"}:
        raise ValueError("A2MDX text must be inside a content component")


def _close_component(
    component: str,
    raw_attributes: str,
    self_closing: str,
    stack: list[_OpenComponent],
    node_stack: list[A2MdxNode],
    forms: dict[str, _FormNodes],
) -> None:
    if raw_attributes.strip() or self_closing:
        raise ValueError("A2MDX closing tags cannot declare attributes")
    if not stack or stack[-1][0] != component:
        raise ValueError(f"A2MDX closing tag '</{component}>' does not match the open component")
    name, attributes, children = stack.pop()
    node_stack.pop()
    if name in _CONTAINER_COMPONENTS and not children:
        raise ValueError(f"{name} requires child components")
    if name == "Form" and not forms[attributes["id"]].inputs:
        raise ValueError("Form requires at least one Input")
    if name in {"Tabs", "Steps"} and "initial" in attributes and attributes["initial"] not in children:
        item = "Tab" if name == "Tabs" else "Step"
        raise ValueError(f"{name}.initial must name one of its direct {item} children")


def _record_enum_bindings(
    component: str, attributes: dict[str, str], enum_bound_keys: dict[str, tuple[str, ...]]
) -> None:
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


def _check_component_placement(component: str, stack: list[_OpenComponent]) -> None:
    parent = stack[-1][0] if stack else None
    if parent is not None and _rejects_children(parent, stack[-1][1]):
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


def _register_form_member(
    component: str,
    component_id: str,
    attributes: dict[str, str],
    stack: list[_OpenComponent],
    forms: dict[str, _FormNodes],
) -> None:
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


def _validate_component_tree(
    root: str, location: A2MdxLocation | None
) -> tuple[dict[str, _FormNodes], dict[str, tuple[str, ...]], A2MdxNode]:
    """Validate the tree; return its forms and each data key bound to an enumerated catalog attribute."""
    matches = list(_TAG_RE.finditer(root))
    if not matches:
        raise ValueError("@root must contain one JSX-like component tree")
    stack: list[_OpenComponent] = []
    forms: dict[str, _FormNodes] = {}
    enum_bound_keys: dict[str, tuple[str, ...]] = {}
    ids: set[str] = set()
    node_stack: list[A2MdxNode] = []
    roots: list[A2MdxNode] = []
    root_count = 0
    component_count = 0
    cursor = 0
    for match in matches:
        if location is not None:
            location.offset = location.root_start + match.start()
        raw_text = _decode_entities(root[cursor : match.start()])
        text = raw_text.strip()
        if node_stack:
            node_stack[-1].text += raw_text
        if text:
            if location is not None:
                location.offset = location.root_start + cursor + len(raw_text) - len(raw_text.lstrip())
            _check_text_placement(stack)
            if location is not None:
                location.offset = location.root_start + match.start()
        cursor = match.end()
        closing, component, raw_attributes, self_closing = match.groups()
        if component not in _KNOWN_COMPONENTS:
            raise ValueError(f"A2MDX component '{component}' is not in the basic catalog")
        if closing:
            _close_component(component, raw_attributes, self_closing, stack, node_stack, forms)
            continue
        attributes = _parse_attributes(raw_attributes)
        component_id = attributes.get("id")
        if component_id is None or not _COMPONENT_ID_RE.fullmatch(component_id):
            raise ValueError(f"A2MDX component '{component}' must declare a valid stable id")
        if component_id in ids:
            raise ValueError(f"A2MDX component id '{component_id}' is duplicated")
        ids.add(component_id)
        if location is not None:
            location.components[component_id] = location.offset
        _record_enum_bindings(component, attributes, enum_bound_keys)
        _check_component_placement(component, stack)
        _register_form_member(component, component_id, attributes, stack, forms)
        if stack:
            stack[-1][2].append(component_id)
        component_count += 1
        if component_count > _MAX_COMPONENTS:
            raise ValueError(f"A2MDX cannot contain more than {_MAX_COMPONENTS} components")
        node = A2MdxNode(component, attributes)
        if node_stack:
            node_stack[-1].children.append(node)
        else:
            roots.append(node)
            root_count += 1
        if not self_closing:
            node_stack.append(node)
            stack.append((component, attributes, []))
            if len(stack) > _MAX_COMPONENT_DEPTH:
                raise ValueError(f"A2MDX cannot nest components deeper than {_MAX_COMPONENT_DEPTH} levels")
        elif component in _CONTAINER_COMPONENTS:
            raise ValueError(f"{component} requires child components")

    if stack:
        if location is not None:
            location.offset = location.components[stack[-1][1]["id"]]
        raise ValueError(f"A2MDX component '<{stack[-1][0]}>' is not closed")
    if root[cursor:].strip():
        raise ValueError("A2MDX text must be inside a content component")
    if root_count != 1:
        raise ValueError("@root must contain exactly one top-level component")
    validate_tree_structure(roots[0], location)
    return forms, enum_bound_keys, roots[0]


_ComponentPaths = dict[str, tuple[str | int, ...]]
_ComponentScope = tuple[dict[str, JsonValue], _ComponentPaths, tuple[str | int, ...], bool]


def _component_contexts(
    document: _MdxBlocks,
    data: dict[str, JsonValue],
    content: dict[str, JsonValue],
    location: A2MdxLocation | None = None,
) -> Iterator[tuple[str, dict[str, str], dict[str, JsonValue], _ComponentPaths, tuple[str | int, ...]]]:
    """Yield component bindings and canonical content paths, including each map detail instance."""
    root = document.root
    nodes = {node.attributes["id"]: node for node in walk_nodes(document.tree)}
    contexts: list[_ComponentScope] = [(data, {key: (key,) for key in content}, (), True)]
    stack: list[list[_ComponentScope]] = []
    cursor = 0
    for match in _TAG_RE.finditer(root):
        text = _decode_entities(root[cursor : match.start()])
        for scope, _paths, _scope_path, _rendered in contexts:
            for binding in iter_bindings(text):
                if lookup_data_path(scope, binding[1].strip()) is MISSING:
                    if location is not None:
                        location.offset = location.root_start + cursor + binding.start()
                    raise ValueError(f"A2MDX interpolation paths are missing example data: {binding[1].strip()}")
        cursor = match.end()
        closing, component, raw_attributes, self_closing = match.groups()
        if closing:
            contexts = stack.pop()
            continue
        attributes = _parse_attributes(raw_attributes)
        if location is not None:
            location.offset = location.root_start + match.start()
        child_contexts = []
        for scope, paths, scope_path, rendered in contexts:
            child_rendered = validate_node_data(nodes[attributes["id"]], scope, bindings_rendered=rendered)
            child_contexts.append((scope, paths, scope_path, child_rendered))
            yield component, attributes, scope, paths, scope_path
        if self_closing:
            continue
        stack.append(contexts)
        contexts = child_contexts
        if component == "Map":
            # Empty paired tags and self-closing tags have the same no-children contract.
            closing_map = next(tag for tag in _TAG_RE.finditer(root, match.end()) if tag[1] and tag[2] == "Map")
            tail = root[match.end() : closing_map.start()]
            if not tail.strip():
                continue
            if "artifact_id" in attributes:
                raise ValueError("Referenced maps cannot have detail children")
            key = _bound_key(attributes["markers"])
            if key is None or key not in content:
                raise ValueError("Map with details must bind markers from example_data and runtime content")
            markers = cast(list[dict[str, JsonValue]], content[key])
            rendered = contexts[0][3]
            contexts = []
            for index, marker in enumerate(markers):
                details = marker.get("details")
                if not isinstance(details, dict):
                    raise ValueError("Map with detail components requires details on every marker")
                scope = {**data, **{f"point.{field}": value for field, value in details.items()}}
                paths: _ComponentPaths = {key: (key,) for key in content}
                paths.update({f"point.{field}": (key, index, "details", field) for field in details})
                contexts.append((scope, paths, (key, index, "details"), rendered))


def _validate_component_values(
    document: _MdxBlocks,
    data: dict[str, JsonValue],
    *,
    content: dict[str, JsonValue],
    location: A2MdxLocation | None = None,
) -> None:
    for component, attributes, scope, paths, _scope_path in _component_contexts(document, data, content, location):
        validate_component_values(component, attributes, scope)
        if component == "Button" and "call" in attributes:
            for attribute in ("input", "result"):
                if _bound_key(attributes[attribute]) not in paths:
                    raise ValueError(f"Button.{attribute} must bind data from example_data and runtime content")
        if component in {"Audio", "Video", "Image", "Document", "File"}:
            for attribute in ("file", "captions"):
                if attribute not in attributes:
                    continue
                if _bound_key(attributes[attribute]) not in paths:
                    raise ValueError(f"{component}.{attribute} must bind data from example_data and runtime content")


def validate_custom_artifact_component_data(source: str, content: dict[str, JsonValue]) -> None:
    """Validate the saved layout against a runtime payload, including component value types."""
    document = _parse_a2mdx_blocks(source)
    data = _merged_data(document, content)
    _validate_component_values(document, data, content=content)


@dataclass(frozen=True)
class A2mdxAssetReference:
    component: Literal["Image", "Audio", "Video", "Caption", "Document", "File"]
    file_id: str
    path: tuple[str | int, ...]


def a2mdx_asset_references(source: str, content: dict[str, JsonValue]) -> list[A2mdxAssetReference]:
    """Collect attachment uses from an already validated component tree and payload."""
    document = _parse_a2mdx_blocks(source)
    references = []
    for component, attributes, scope, paths, _scope_path in _component_contexts(
        document, _merged_data(document, content), content
    ):
        if component not in {"Image", "Audio", "Video", "Document", "File"}:
            continue
        for attribute in ("file", "captions"):
            if attribute not in attributes:
                continue
            key = _bound_key(attributes[attribute])
            assert key is not None  # Component validation owns the binding contract.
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


def a2mdx_map_artifact_references(source: str, content: dict[str, JsonValue]) -> set[str]:
    """Resolve proper map references from the actual scoped payload, not constants."""
    document = _parse_a2mdx_blocks(source)
    references = set()
    for component, attributes, scope, paths, _ in _component_contexts(
        document, _merged_data(document, content), content
    ):
        if component != "Map" or "artifact_id" not in attributes:
            continue
        if _bound_key(attributes["artifact_id"]) not in paths:
            raise ValueError("Map.artifact_id must reference saved runtime payload data")
        references.add(cast(str, resolve_component_value(attributes["artifact_id"], scope)))
    return references


def custom_artifact_maps(
    source: str, content: dict[str, JsonValue]
) -> dict[str, tuple[str, list[dict[str, JsonValue]]]]:
    """Resolve map identities and markers using the saved A2MDX binding rules."""
    document = _parse_a2mdx_blocks(source)
    data = _merged_data(document, content)
    _validate_component_values(document, data, content=content)
    return {
        attributes["id"]: (
            attributes.get("title", "Locations"),
            cast(
                list[dict[str, JsonValue]],
                (
                    resolve_component_value(attributes["markers"], scope)
                    if match_binding(attributes["markers"])
                    else json.loads(attributes["markers"])
                ),
            ),
        )
        for component, attributes, scope, _paths, _scope_path in _component_contexts(document, data, content)
        if component == "Map" and "artifact_id" not in attributes
    }


def custom_artifact_visuals(source: str, content: dict[str, JsonValue]) -> dict[str, tuple[str, str]]:
    """Resolve declared visual identities using the same component scopes as rendering."""
    document = _parse_a2mdx_blocks(source)
    data = _merged_data(document, content)
    return {
        attributes["id"]: (
            "Image" if component == "Image" else "Chart",
            attributes.get("alt", attributes.get("title", component)),
        )
        for component, attributes, _scope, _paths, _scope_path in _component_contexts(document, data, content)
        if component
        in {
            "Image",
            "BarChart",
            "LineChart",
            "DonutChart",
            "ScatterChart",
            "BubbleChart",
            "HeatmapChart",
            "WaterfallChart",
            "BeeswarmChart",
        }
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
    data = _merged_data(document, content)
    _validate_component_values(document, data, content=content)
    for component, attributes, scope, paths, path in _component_contexts(document, data, content):
        if component == component_name and attributes["id"] == component_id and path == context_path:
            resolved = {name: resolve_component_value(value, scope) for name, value in attributes.items()}
            bindings = {}
            for name, value in attributes.items():
                key = _bound_key(value)
                if key in paths:
                    bindings[name] = paths[key]
            return resolved, bindings
    raise ValueError("This artifact does not declare the component in the selected context")


def custom_artifact_forms(
    source: str, content: dict[str, JsonValue], context_path: tuple[str | int, ...] = ()
) -> dict[str, CustomArtifactForm]:
    """Resolve only forms actually declared by the validated saved definition."""
    document = _parse_a2mdx_blocks(source)
    data = _merged_data(document, content)
    _validate_component_values(document, data, content=content)
    return {
        attributes["id"]: CustomArtifactForm(
            id=attributes["id"],
            title=str(resolve_component_value(attributes["title"], scope)),
            inputs=tuple(form_input_definition(item, scope) for item in document.forms[attributes["id"]].inputs),
        )
        for component, attributes, scope, _paths, path in _component_contexts(document, data, content)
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
    def validate_document(self, info: ValidationInfo) -> CustomArtifactMdxDocument:
        _parse_a2mdx_blocks(self.source, info.context if isinstance(info.context, A2MdxLocation) else None)
        return self


class CustomArtifactAuthoringContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=1024)
    available: bool = Field(default=True, strict=True)

    @field_validator("label", "description")
    @classmethod
    def reject_surrounding_whitespace(cls, value: str) -> str:
        return reject_surrounding_whitespace(value)


class CustomArtifactDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mdx: CustomArtifactMdxDocument
    example_data: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_definition(self, info: ValidationInfo) -> CustomArtifactDefinition:
        location = info.context if isinstance(info.context, A2MdxLocation) else None
        if location is not None:
            location.offset = 0
        component_keys = {key for keys in component_data_contracts(self.mdx.source).values() for key in keys}
        for key, value in self.example_data.items():
            _validate_json_value(value, path=f"example_data.{key}", example_arrays=key not in component_keys)
        if _json_size(self.example_data) > CUSTOM_ARTIFACT_DATA_MAX_BYTES:
            raise ValueError(f"example_data cannot exceed {CUSTOM_ARTIFACT_DATA_MAX_BYTES} bytes")
        document = _parse_a2mdx_blocks(self.mdx.source)
        data = _merged_data(document, self.example_data)
        for match in _TAG_RE.finditer(document.root):
            if match[1] or match[2] != "Map" or match[4]:
                continue
            if location is not None:
                location.offset = location.root_start + match.start()
            closing = next(tag for tag in _TAG_RE.finditer(document.root, match.end()) if tag[1] and tag[2] == "Map")
            if document.root[match.end() : closing.start()].strip():
                attributes = _parse_attributes(match[3])
                if "artifact_id" in attributes:
                    raise ValueError("Referenced maps own their details; Map.artifact_id cannot have children")
                key = _bound_key(attributes["markers"])
                if key is not None and not self.example_data.get(key):
                    raise ValueError("Map detail layout requires at least one representative example marker")
        _validate_component_values(document, data, content=self.example_data, location=location)
        return self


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
        attributes = _parse_attributes(raw_attributes)
        if not closing and component == "Dropdown":
            contracts.setdefault(component, set()).add(attributes["bind"][1:])
        attribute = {
            "Calendar": "rows",
            "Timeline": "rows",
            "Kanban": "rows",
            "Map": "markers",
            "Diagram": "graph",
            "Video": "captions",
            "Table": "rows",
        }.get(component)
        if closing or attribute is None:
            continue
        attributes_to_check = (
            ("markers", "regions")
            if component == "Map"
            else ("rows", "columns")
            if component == "Table"
            else (attribute,)
        )
        for attribute_name in attributes_to_check:
            binding = match_binding(attributes.get(attribute_name, ""))
            if binding and binding[1].strip().startswith("/"):
                owner = (
                    "Map.regions"
                    if component == "Map" and attribute_name == "regions"
                    else "Table.columns"
                    if component == "Table" and attribute_name == "columns"
                    else component
                )
                contracts.setdefault(owner, set()).add(binding[1].strip()[1:])
    return contracts


def enum_bound_data_keys(source: str) -> dict[str, tuple[str, ...]]:
    """Return each data key the tree binds to an enumerated catalog attribute, with its allowed values."""
    return _parse_a2mdx_blocks(source).enum_bound_keys


def validate_custom_artifact_runtime_data(
    example_data: dict[str, JsonValue],
    content: dict[str, JsonValue],
    *,
    mdx_source: str,
) -> None:
    """Validate data against example_data and the source's components; explicit component schemas own their
    declared row shapes."""
    if "title" not in example_data and "title" in content:
        title = content["title"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError("artifact data.title must be a non-empty string")
        content = {key: value for key, value in content.items() if key != "title"}
    component_keys = {key for keys in component_data_contracts(mdx_source).values() for key in keys}
    _validate_runtime_value(example_data, content, path="data", component_keys=component_keys)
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
    "CUSTOM_ARTIFACT_DRAFT_TYPE",
    "CUSTOM_ARTIFACT_MDX_MAX_BYTES",
    "CUSTOM_ARTIFACT_TITLE_GUIDANCE",
    "CustomArtifactAuthoringContext",
    "CustomArtifactDefinition",
    "CustomArtifactDraftState",
    "CustomArtifactMdxDocument",
    "enum_bound_data_keys",
    "is_generated_custom_artifact_type",
    "validate_custom_artifact_runtime_data",
    "component_data_contracts",
    "a2mdx_asset_references",
]
