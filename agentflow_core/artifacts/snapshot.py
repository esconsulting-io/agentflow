"""Read-only, provider-independent views for data already present in a conversation."""

import json
from pathlib import Path

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.custom_artifact_prompt import build_custom_artifact_mdx_teaching_prompt


def register_snapshot(module: str, label: str, description: str, *, draft: bool = False) -> None:
    directory = Path(module).parent
    name = directory.name
    spec = build_custom_artifact_mdx_teaching_prompt(
        name=name,
        label=label,
        description=f"{description} Use supplied evidence only. This view performs no external actions.",
        example_data=json.loads((directory / "EXAMPLE.json").read_text(encoding="utf-8")),
        mdx_source=(directory / "VIEW.a2mdx").read_text(encoding="utf-8"),
    )

    @artifact(
        name=name,
        label=label,
        description=description,
        default_status="Draft" if draft else "Ready",
        in_progress_status="Drafting" if draft else "Preparing",
        supports_streaming=False,
        display_mode="inline",
        spec=spec,
        agent=["MainAgent"],
    )
    def summarize(content: dict) -> dict:
        return {"title": content.get("title") or label, "preview": json.dumps(content, ensure_ascii=False)[:240]}
