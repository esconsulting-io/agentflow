from __future__ import annotations

import ast
from pathlib import Path

import pytest

from agentflow_core.artifacts.timeline_icons import TIMELINE_ICON_KEYS
from agentflow_core.knowledge.icon_contract import KB_UI_ICON_KEYS
from agentflow_core.ui_icon_contract import UI_ICON_KEYS

_ROOT = Path(__file__).resolve().parents[3]


def test_kb_write_icon_keys_are_exact_ui_icon_contract_keys() -> None:
    assert KB_UI_ICON_KEYS <= UI_ICON_KEYS
    assert {"book-open", "book_open", "document-text"}.isdisjoint(KB_UI_ICON_KEYS)


def test_timeline_icon_keys_are_exact_ui_icon_contract_keys() -> None:
    assert TIMELINE_ICON_KEYS <= UI_ICON_KEYS


@pytest.mark.parametrize(
    ("agent_path", "expected_icon"),
    (("agentflow_core/bundled/agents/slack_agent.py", "slack-agent"),),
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
        if keyword.arg == "icon" and isinstance(keyword.value, ast.Constant)
    }

    assert metadata == {"icon": expected_icon}
