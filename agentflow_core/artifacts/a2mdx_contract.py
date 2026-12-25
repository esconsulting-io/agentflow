"""Component contracts shared by A2MDX definition and runtime validation.

``a2mdx_component_contract.json`` is the single component contract, shipped byte-identical to the SPA. Each entry
declares the SPA renderer contract (``component``, ``attributes`` kinds, ``required``, ``children``, ``text``,
``binding``). A ``legacy`` basic-catalog component may also declare ``catalog``, the definition rules that only the
backend enforces: its accepted ``attributes`` (added to any renderer ``attributes``), ``required`` attributes,
attribute ``enums`` used to constrain bound data keys, and ``children`` (``none`` for components that take no child
components or text, ``required`` for containers that need at least one child component).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Never

from agentflow_core.artifacts.a2mdx_bindings import MISSING, lookup_data_path, match_binding, replace_bindings

COMPONENT_CONTRACT: dict[str, dict[str, Any]] = json.loads(
    Path(__file__).with_name("a2mdx_component_contract.json").read_text()
)
_BINDING = re.compile(r"^/[^/\s]+$")


@dataclass(slots=True)
class A2MdxLocation:
    """Optional source cursor for file-based diagnostics during definition validation."""

    offset: int = 0
    root_start: int = 0
    components: dict[str, int] = field(default_factory=dict)


@dataclass
class A2MdxNode:
    name: str
    attributes: dict[str, str]
    children: list[A2MdxNode] = field(default_factory=list)
    text: str = ""


def _fail(node: A2MdxNode, message: str) -> Never:
    raise ValueError(f"A2MDX component '{node.attributes['id']}': {message}")


def _text(raw: str, data: dict) -> str:
    def replace(match: re.Match) -> str:
        value = lookup_data_path(data, match.group(1).strip())
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value) if isinstance(value, (str, int, float)) else ""

    return replace_bindings(replace, raw)


def _options(node: A2MdxNode, value: Any) -> list[dict]:
    if not isinstance(value, list):
        _fail(node, "options must be an array.")
    seen = set()
    allowed = {"label", "value", "disabled"}
    if node.name == "RadioGroup":
        allowed.add("description")
    for option in value:
        if not isinstance(option, dict):
            _fail(node, "each option must be an object.")
        if (
            set(option) - allowed
            or not isinstance(option.get("value"), str)
            or not option["value"]
            or not isinstance(option.get("label"), str)
            or not option["label"].strip()
            or ("disabled" in option and type(option["disabled"]) is not bool)
            or ("description" in option and not isinstance(option["description"], str))
            or option["value"] in seen
        ):
            _fail(node, "invalid or duplicated option value, label, or attribute.")
        seen.add(option["value"])
    return value


def _decode(node: A2MdxNode, name: str, kind: str, raw: str, data: dict, *, structure_only: bool) -> Any:
    if kind == "path":
        if not _BINDING.fullmatch(raw):
            _fail(node, "bind must be a slash-prefixed flat key.")
        return raw
    full = match_binding(raw)
    interpolated = full is not None or "{{" in raw
    if structure_only and interpolated:
        return MISSING
    value = lookup_data_path(data, full.group(1).strip()) if full else _text(raw, data)
    if value is MISSING:
        _fail(node, f"missing {name} data.")
    if kind == "boolean":
        if not interpolated and value in ("true", "false"):
            value = value == "true"
        if type(value) is not bool:
            _fail(node, f"{name} must be a boolean.")
    elif kind == "integer":
        if not interpolated and isinstance(value, str) and re.fullmatch(r"[1-9]\d*", value):
            value = int(value)
        if type(value) is not int or value < 1 or value > 9_007_199_254_740_991:
            _fail(node, f"{name} must be a positive integer.")
    elif kind == "options":
        if not interpolated and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                _fail(node, "options must be valid JSON.")
        return _options(node, value)
    else:
        if not isinstance(value, str):
            _fail(node, f"{name} must be a string.")
        if kind.startswith("enum:") and value not in kind[5:].split(","):
            _fail(node, f"{name} is not a supported value.")
        if name in {"label", "name"} and not value.strip():
            _fail(node, f"{name} cannot be empty.")
    return value


def resolve_node_attributes(node: A2MdxNode, data: dict, *, structure_only: bool = False) -> dict[str, Any]:
    spec = COMPONENT_CONTRACT[node.name]
    attributes = spec.get("attributes", {})
    if not spec.get("legacy"):
        for key in node.attributes:
            if key != "id" and key not in attributes:
                _fail(node, f"unsupported attribute '{key}'.")
        for key in spec.get("required", []):
            if key not in node.attributes:
                _fail(node, f"missing required {key} attribute.")
        if spec["children"] == "none" and node.children:
            _fail(node, "children are not supported.")
        if not spec["text"] and node.text.strip():
            _fail(node, "text children are not supported.")
        if spec["children"] == "tooltip":
            text_trigger = bool(node.text.strip()) and not node.children
            button_trigger = not node.text.strip() and len(node.children) == 1 and node.children[0].name == "Button"
            if not text_trigger and not button_trigger:
                _fail(node, "Tooltip requires text or one Button child.")
    result = {
        name: _decode(node, name, kind, node.attributes[name], data, structure_only=structure_only)
        for name, kind in attributes.items()
        if name in node.attributes
    }
    if node.name == "Button":
        if "href" in node.attributes and "action" in node.attributes:
            _fail(node, "href and action cannot be combined.")
        if result.get("submit") is True and ("href" in node.attributes or "action" not in node.attributes):
            _fail(node, "submit requires an action without href.")
    if (
        node.name == "Icon"
        and result.get("decorative") is not True
        and "label" not in result
        and not (structure_only and "{{" in node.attributes.get("decorative", ""))
    ):
        _fail(node, "Icon requires a label unless decorative is true.")
    if node.name == "Field" and "labelWidth" in result and result.get("orientation") != "horizontal":
        _fail(node, "compact labelWidth requires horizontal orientation.")
    return result


def walk_nodes(root: A2MdxNode) -> Iterator[A2MdxNode]:
    yield root
    for child in root.children:
        yield from walk_nodes(child)


def validate_tree_structure(root: A2MdxNode, location: A2MdxLocation | None = None) -> None:
    bindings = set()

    def visit(node: A2MdxNode, *, bindings_rendered: bool) -> None:
        if location is not None:
            location.offset = location.components[node.attributes["id"]]
        attributes = resolve_node_attributes(node, {}, structure_only=True)
        spec = COMPONENT_CONTRACT[node.name]
        if spec.get("binding"):
            if not bindings_rendered:
                _fail(node, "binding cannot be inside a component that does not render children.")
            path = node.attributes["bind"]
            if path in bindings:
                _fail(node, "binding is duplicated.")
            bindings.add(path)
        child_bindings_rendered = bindings_rendered and _renders_children(node, attributes)
        for child in node.children:
            visit(child, bindings_rendered=child_bindings_rendered)

    visit(root, bindings_rendered=True)


def validate_node_data(node: A2MdxNode, data: dict, *, bindings_rendered: bool) -> bool:
    """Validate one node in its actual renderer data scope; return child binding visibility."""
    attributes = resolve_node_attributes(node, data)
    kind = COMPONENT_CONTRACT[node.name].get("binding")
    if kind:
        if not bindings_rendered:
            _fail(node, "binding cannot be inside a component that does not render children.")
        path = attributes["bind"]
        value = lookup_data_path(data, path)
        if value is MISSING:
            _fail(node, f"missing binding {path}.")
        expected = str if kind == "string" else bool
        nullable = node.name == "Dropdown" and attributes.get("nullable") is True
        if value is None and nullable:
            return bindings_rendered and _renders_children(node, attributes)
        if type(value) is not expected:
            _fail(node, f"binding {path} must be a {kind}.")
        if (
            "options" in attributes
            and value != ""
            and not any(option["value"] == value for option in attributes["options"])
        ):
            _fail(node, "binding must match an available option.")
        if node.name == "Dropdown" and attributes.get("save") == "change" and value == "":
            _fail(node, "saved selections must match an available option or explicitly allow null.")
    return bindings_rendered and _renders_children(node, attributes)


def _renders_children(node: A2MdxNode, attributes: dict[str, Any]) -> bool:
    return COMPONENT_CONTRACT[node.name]["children"] != "none" and not (
        node.name == "Empty" and attributes.get("loading") is True
    )
