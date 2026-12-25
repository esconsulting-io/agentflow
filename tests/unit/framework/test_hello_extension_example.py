from __future__ import annotations

from pathlib import Path

from agentflow_core.knowledge.kb_templates import scan_kb_template_root

_REPO_ROOT = Path(__file__).resolve().parents[3]


_EXAMPLE_ROOT = _REPO_ROOT / "examples" / "hello_extension"


def test_example_extension_kb_template_parses_strictly() -> None:
    templates = scan_kb_template_root(_EXAMPLE_ROOT / "hello_extension" / "content" / "knowledge_bases")

    assert [(template.name, template.template_only, template.agents) for template in templates] == [
        ("Hello Extension Docs", True, ("HelloAgent",))
    ]
