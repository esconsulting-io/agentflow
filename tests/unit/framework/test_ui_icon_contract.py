from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
import re

import pytest

from framework.artifacts.timeline_icons import TIMELINE_ICON_KEYS
from framework.knowledge.icon_contract import KB_UI_ICON_KEYS
from tests.utils.source_index import repository_python_trees

pytestmark = pytest.mark.unit

BUILTIN_UI_ICON_KEYS = frozenset(
    {
        "agentic-playbook",
        "artificial-intelligence",
        "article",
        "aws_s3",
        "bar_chart",
        "beaker",
        "bell_alert",
        "bolt",
        "book",
        "building_office",
        "business_center",
        "calculator",
        "calendar",
        "calendar_days",
        "calendar_month",
        "calendar_today",
        "chat",
        "chat_bubble_left_right",
        "chats",
        "check_circle",
        "checklist",
        "circle_stack",
        "clipboard_document_check",
        "clock",
        "cloud",
        "code_bracket",
        "command_line",
        "cpu_chip",
        "currency_dollar",
        "dashboard",
        "database",
        "description",
        "document_magnifying_glass",
        "document_text",
        "email",
        "error",
        "event_available",
        "eye",
        "film",
        "flag",
        "folder",
        "globe_alt",
        "gmail",
        "google_calendar",
        "google_drive",
        "group",
        "image",
        "insights",
        "keyword-tag",
        "kpi",
        "linear",
        "link",
        "list_bullet",
        "lock",
        "magnifying_glass",
        "map",
        "map_pin",
        "mark_email_unread",
        "newspaper",
        "paid",
        "pause",
        "pencil_square",
        "perplexity",
        "person",
        "phone",
        "pie_chart",
        "play",
        "plug-2",
        "plus",
        "plus_circle",
        "presentation_chart_bar",
        "progress-circle-3-of-4",
        "python_brand",
        "queue_list",
        "save",
        "search",
        "sec_seal",
        "show_chart",
        "slack",
        "slack-agent",
        "snowflake_brand",
        "sparkles",
        "table",
        "table_cells",
        "timeline",
        "trash",
        "ui-card",
        "user",
        "user_circle",
        "user_plus",
        "view_column",
        "waveform-lines",
        "warning",
        "web-crawl",
        "wrench_screwdriver",
        "x_circle",
        "youtube",
    }
)

_ROOT = Path(__file__).resolve().parents[3]
_PYTHON_ICON_ROOTS = ("agents", "app", "artifacts", "content_packs", "framework", "tools")
_YAML_ICON_ROOTS = ("content_packs", "knowledge_bases")
_YAML_ICON_PATTERN = re.compile(r"^\s*icon:\s*[\"']?([^\"'\s#]+)")


def _literal_strings(node: ast.AST) -> Iterable[tuple[str, int]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value, node.lineno
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _literal_strings(value)
    elif isinstance(node, ast.IfExp):
        yield from _literal_strings(node.body)
        yield from _literal_strings(node.orelse)
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg == "default":
                yield from _literal_strings(keyword.value)


def _target_is_icon(target: ast.AST) -> bool:
    if isinstance(target, ast.Name):
        return target.id == "icon" or target.id.endswith(("_ICON", "_icon"))
    if isinstance(target, ast.Attribute):
        return target.attr == "icon"
    return False


def _python_icon_literals(tree: ast.Module) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "icon":
                    yield from _literal_strings(keyword.value)

        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "icon":
                    # This one dictionary maps an input field named ``icon``
                    # to an output field named ``display_icon``; the value is
                    # not itself an icon key.
                    if isinstance(value, ast.Constant) and value.value == "display_icon":
                        continue
                    yield from _literal_strings(value)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            positional_args = [*node.args.posonlyargs, *node.args.args]
            default_args = positional_args[-len(node.args.defaults) :] if node.args.defaults else []
            for argument, default in zip(default_args, node.args.defaults, strict=True):
                if argument.arg == "icon":
                    yield from _literal_strings(default)
            for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if argument.arg == "icon" and default is not None:
                    yield from _literal_strings(default)

        if (
            isinstance(node, ast.Assign)
            and any(_target_is_icon(target) for target in node.targets)
            or isinstance(node, ast.AnnAssign)
            and _target_is_icon(node.target)
            and node.value is not None
        ):
            yield from _literal_strings(node.value)


def _bundled_icon_literals() -> dict[str, list[str]]:
    locations: dict[str, list[str]] = defaultdict(list)

    python_roots = tuple(_ROOT / root_name for root_name in _PYTHON_ICON_ROOTS)
    for path, tree in repository_python_trees(_ROOT):
        if not any(path.is_relative_to(source_root) for source_root in python_roots):
            continue
        for icon, line in _python_icon_literals(tree):
            locations[icon].append(f"{path.relative_to(_ROOT)}:{line}")

    for root_name in _YAML_ICON_ROOTS:
        for suffix in ("*.yaml", "*.yml"):
            for path in (_ROOT / root_name).rglob(suffix):
                for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                    match = _YAML_ICON_PATTERN.match(line)
                    if match:
                        locations[match.group(1)].append(f"{path.relative_to(_ROOT)}:{line_number}")

    return locations


def test_bundled_icon_literals_are_approved_wire_contract_keys() -> None:
    locations = _bundled_icon_literals()
    unsupported = {icon: paths for icon, paths in sorted(locations.items()) if icon not in BUILTIN_UI_ICON_KEYS}

    assert unsupported == {}, (
        "Bundled icon metadata must use exact snc-spa SIcon.iconMap keys. "
        "Fix the producer; do not add normalization or compatibility aliases."
    )


def test_kb_write_icon_keys_are_exact_sicon_contract_keys() -> None:
    assert KB_UI_ICON_KEYS <= BUILTIN_UI_ICON_KEYS
    assert {"book-open", "book_open", "document-text"}.isdisjoint(KB_UI_ICON_KEYS)


def test_timeline_icon_keys_are_exact_sicon_contract_keys() -> None:
    assert TIMELINE_ICON_KEYS <= BUILTIN_UI_ICON_KEYS


@pytest.mark.parametrize(
    ("agent_path", "expected_icon"),
    (("agents/slack_agent.py", "slack-agent"),),
)
def test_communication_agents_use_product_identity_icons(agent_path: str, expected_icon: str) -> None:
    tree = ast.parse((_ROOT / agent_path).read_text(encoding="utf-8"), filename=agent_path)
    decorator = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sub_agent"
    )
    metadata = {
        keyword.arg: keyword.value.value
        for keyword in decorator.keywords
        if keyword.arg in {"icon", "icon_type"} and isinstance(keyword.value, ast.Constant)
    }

    assert metadata == {"icon": expected_icon, "icon_type": "heroicon"}
