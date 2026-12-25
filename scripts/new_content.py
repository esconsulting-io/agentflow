"""Scaffold AgentFlow content primitives.

Examples:
    uv run python scripts/new_content.py prompt fiscal_year --agent MainAgent
    uv run python scripts/new_content.py skill qbr-prep --agent MainAgent
    uv run python scripts/new_content.py kb-template public_documentation --agent MainAgent
"""

from __future__ import annotations

import argparse
from pathlib import Path


def _write_new(path: Path, content: str) -> None:
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def scaffold_prompt(name: str, agent: str) -> list[Path]:
    path = Path("prompts") / name / "PROMPT.md"
    _write_new(
        path,
        f"""---
agents: [{agent}]
category: context
description: {name.replace("_", " ").title()} context
---

Add prompt guidance here.
""",
    )
    return [path]


def scaffold_skill(name: str, agent: str) -> list[Path]:
    path = Path("skills") / name / "SKILL.md"
    _write_new(
        path,
        f"""---
agents: [{agent}]
description: {name.replace("-", " ").replace("_", " ").title()} playbook
---

# {name.replace("-", " ").replace("_", " ").title()}

Add the playbook here.
""",
    )
    return [path]


def scaffold_kb_template(name: str, agent: str) -> list[Path]:
    path = Path("knowledge_bases") / name / "KB.yaml"
    _write_new(
        path,
        f"""schema_version: 1
kind: knowledge_base_template
template_only: true
name: {name.replace("_", " ").title()}
description: Describe this knowledge base recipe.
agents: [{agent}]
source:
  type: website
  url_from: tenant.website_url
  crawl:
    max_depth: 3
    max_pages: 20
    delay_seconds: 1.0
defaults:
  group: Customer
  icon: web-crawl
  icon_color: blue
  chunking:
    strategy: html
    chunk_size: 1200
    overlap_percentage: 0.125
""",
    )
    return [path]


def scaffold_artifact(name: str, agent: str) -> list[Path]:
    path = Path("artifacts") / name / "ARTIFACT.py"
    label = name.replace("_", " ").title()
    _write_new(
        path,
        f'''from typing import Any

from agentflow_core.artifacts import artifact


@artifact(
    name="{name}",
    label="{label}",
    icon="sparkles",
    description="Describe this artifact.",
    agent=["{agent}"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**{label}:** `<{name}>...</{name}>`
    Explain when the LLM should emit this artifact.
    """
    return {{"title": "{label}"}}
''',
    )
    return [path]


SCAFFOLDERS = {
    "prompt": scaffold_prompt,
    "skill": scaffold_skill,
    "kb-template": scaffold_kb_template,
    "artifact": scaffold_artifact,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Scaffold an AgentFlow content primitive.")
    parser.add_argument("kind", choices=sorted(SCAFFOLDERS))
    parser.add_argument("name")
    parser.add_argument("--agent", default="MainAgent")
    args = parser.parse_args()

    created = SCAFFOLDERS[args.kind](args.name, args.agent)
    for path in created:
        print(path)


if __name__ == "__main__":
    main()
