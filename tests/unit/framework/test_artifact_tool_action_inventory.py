from __future__ import annotations

import ast
from pathlib import Path

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.specs import artifact_tool_action_configs_for_type

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

_PUBLIC_MUTATION_TOOL_MODULES = (
    "tools.emails",
    "tools.meetings",
    "tools.records",
    "tools.slack",
)


def test_artifact_endpoints_do_not_call_public_tools_directly() -> None:
    """App-owned artifact actions must execute public tools through ToolAction."""
    endpoints_root = Path("app/endpoints")
    endpoint_files = [endpoints_root / "artifacts.py", *endpoints_root.glob("_artifact*.py")]
    violations: list[str] = []

    for path in endpoint_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.module.startswith(_PUBLIC_MUTATION_TOOL_MODULES):
                    violations.append(f"{path}:{node.lineno} imports {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(_PUBLIC_MUTATION_TOOL_MODULES):
                        violations.append(f"{path}:{node.lineno} imports {alias.name}")

    assert violations == []


def test_bundled_reviewed_tool_action_inventory_is_declared() -> None:
    expected = {
        "crm_batch_change": {
            "apply": ("get_record", "batch_update_records"),
        },
        "crm_change": {
            "apply": ("get_record", "create_record", "update_record", "delete_record"),
        },
        "draft_custom_field": {
            "create": ("create_custom_field",),
        },
        "draft_meeting_invite": {
            "schedule": ("create_meeting",),
        },
    }

    actual: dict[str, dict[str, tuple[str, ...]]] = {}
    for artifact_type in expected:
        get_artifact_default(artifact_type)
        actual[artifact_type] = {
            config.action_name: config.tool_names for config in artifact_tool_action_configs_for_type(artifact_type)
        }

    assert actual == expected
