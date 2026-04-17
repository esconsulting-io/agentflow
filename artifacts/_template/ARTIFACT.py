"""
ARTIFACT.py — artifact type template.

Copy this folder to artifacts/<your_type_name>/ and edit the decorator
kwargs + docstring + function body.

One artifact per folder. The folder name and the decorator's ``type=``
kwarg must match (discovery validates this at startup). The decorated
function's docstring becomes the teaching prompt the LLM sees in
targeted agents' system prompts; the function body is the summarizer
(``(content, type) -> dict``) invoked by the context writer and
streaming middleware.

See existing artifacts (e.g. artifacts/draft_email/ARTIFACT.py) for
real-world examples of prompt conventions and summarizer shapes.
"""

from __future__ import annotations

from typing import Any

from framework.artifacts import artifact


@artifact(
    type="example_artifact",  # must equal the folder name
    label="Example",  # shown in UI panels and inline titles
    icon="sparkles",  # Material icon name
    agent=["MainAgent"],  # omit for "all agents aware of catalog but no teaching block"
    actions={"saved": "saved_at"},  # user-facing state transitions (optional)
    default_status="Draft",
    streaming_status="Composing",
    # supports_streaming=True,             # default: progressive markers as LLM streams
    # display_mode="panel",                # or "inline" for full render in chat
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Example:** `<example_artifact>...</example_artifact>`

    Teaching prompt body. Explain the XML schema the LLM should emit,
    which child elements are required vs optional, and how to revise
    (always: ``add id="art_xxx" attribute``).

    Typical structure:
    - Start with ``**{Label}:**`` and the tag syntax
    - List required/optional fields
    - Add any artifact-specific behavior rules
    - End with: ``To revise: add `id="art_xxx"` attribute.``
    """
    # Summarizer: return a compact dict preview for context parts and UI cards.
    return {"preview": str(content.get("text", ""))[:200]}
