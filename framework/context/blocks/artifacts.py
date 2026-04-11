"""
Artifact catalog context block.

Auto-generates the list of available artifact ref tags from the ARTIFACTS
registry so agents always know which tags render as dedicated UI components.
"""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block


def _build_artifact_catalog() -> str:
    from framework.artifacts.artifact import ARTIFACTS

    entries: list[str] = []
    for spec in sorted(ARTIFACTS.values(), key=lambda s: s.type_name):
        if spec.type_name.startswith("draft_"):
            continue
        entries.append(f'  - `<{spec.type_name} ref="CACHE_ID" />` — {spec.label}')

    if not entries:
        return ""

    return (
        "**Available artifact tags:**\n"
        "When a tool result includes a `cache_id`, emit the matching self-closing ref tag. "
        "The frontend resolves the ref and renders a dedicated UI component.\n" + "\n".join(entries)
    )


@prompt_block(
    name="artifact_catalog",
    agent=[],
    tier="session",
    ttl=3600,
)
async def build_artifact_catalog_block() -> str:
    """List available artifact ref tags from the registry."""
    return _build_artifact_catalog()
