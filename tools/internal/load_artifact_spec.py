"""Artifact spec loading capability tool (Level-2 progressive disclosure).

The ``available_artifacts`` catalog block injects only each type's name +
one-line summary. This tool serves the full teaching body — the exact tag
contract (required fields, attributes, examples) — on demand, so the cached
system prefix stays small. It mirrors ``load_skill``: it requires an agent
execution context and only serves artifact types bound to that agent via the
DB catalog, preventing cross-agent probing by guessed names or ids.
"""

from __future__ import annotations

from typing import Annotated, NoReturn

from pydantic import Field

from framework import tool
from framework.artifacts import get_artifact, is_llm_authored_artifact_type
from framework.artifacts.runtime import list_runtime_artifacts
from framework.artifacts.specs import artifact_spec_body_problem
from framework.context.tool_context import get_agent_id, get_artifacts, get_auth_principal
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.logging.enhanced_logger import get_logger
from framework.services.brand_profile_service import get_artifact_brand_guidance
from framework.services.custom_artifact_service import build_custom_artifact_mdx_teaching_prompt

logger = get_logger()

TOOL_NAME = "load_artifact_spec"
MAX_ARTIFACT_TYPE_CHARS = 64
ARTIFACT_TYPE_PATTERN = r"^[a-z0-9_]+$"
MAX_NAMES_IN_ERROR = 40

ArtifactType = Annotated[str, Field(min_length=1, max_length=MAX_ARTIFACT_TYPE_CHARS, pattern=ARTIFACT_TYPE_PATTERN)]


def _raise_loader_error(error_type: str, message: str, artifact_type: str) -> NoReturn:
    logger.info(
        "load_artifact_spec rejected",
        event=f"{TOOL_NAME}.rejected",
        data={"error_type": error_type, "artifact_type": artifact_type},
    )
    raise ToolError(
        message=message,
        tool_name=TOOL_NAME,
        error_type=error_type,
        is_retryable=False,
        inputs={"artifact_type": artifact_type},
    )


@tool(
    label="Load Artifact Spec",
    tags=["artifact", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Return the full tag contract (required fields, attributes, examples) of an authored artifact type "
        "listed in <available_artifacts>, as markdown. Call it before you first emit that type's tag in a "
        "conversation, passing artifact_type exactly as the <name> shown there; ARTIFACT_TYPE_NOT_FOUND lists "
        "the valid names. Not needed for a type already loaded in this conversation, for a self-closing ref "
        "tag over a cached tool result, or for tool-produced types (ARTIFACT_TYPE_NOT_AUTHORED): for an HTML "
        "canvas call create_html_canvas or create_motion_html_canvas when you have them. "
        "ARTIFACT_SPEC_INVALID means the type cannot be emitted. Use load_skill for playbooks and reference "
        "files. Read-only."
    ),
    show_in_timeline=False,
    evictable=True,
)
async def load_artifact_spec(artifact_type: ArtifactType) -> str:
    """Return the full teaching body for an artifact type in this agent's catalog.

    Args:
        artifact_type: Artifact type name (the XML tag name) from the available
            artifacts catalog, e.g. ``report`` or ``draft_email``.
    """
    agent_id = get_agent_id()
    if not agent_id:
        _raise_loader_error(
            "MISSING_CONTEXT", "load_artifact_spec requires an authenticated agent execution context.", artifact_type
        )

    if not is_llm_authored_artifact_type(artifact_type):
        _raise_loader_error(
            "ARTIFACT_TYPE_NOT_AUTHORED",
            f"'{artifact_type}' is produced by a tool, not authored as a tag; do not load or emit it.",
            artifact_type,
        )

    db = await get_database()
    principal = get_auth_principal()
    enabled = [
        artifact
        for artifact in await list_runtime_artifacts(db=db, agent_id=agent_id, scope=get_artifacts())
        if runtime_resource_is_enabled(
            principal,
            resource_type="artifact_type",
            resource_name=artifact.name,
            resource_id=str(artifact.id),
        )
    ]
    spec = next((artifact for artifact in enabled if artifact.name == artifact_type), None)
    if spec is None:
        names = sorted(artifact.name for artifact in enabled if is_llm_authored_artifact_type(artifact.name))
        shown = ", ".join(names[:MAX_NAMES_IN_ERROR])
        if len(names) > MAX_NAMES_IN_ERROR:
            shown += f" (+{len(names) - MAX_NAMES_IN_ERROR} more)"
        catalog = f" Available: {shown}." if names else " This agent has no authored artifact types."
        _raise_loader_error(
            "ARTIFACT_TYPE_NOT_FOUND",
            f"Artifact type '{artifact_type}' is not in this agent's catalog.{catalog} "
            "Use an exact <name> from <available_artifacts>.",
            artifact_type,
        )

    # The run composition carries metadata only; read the teaching body for the one type requested.
    if not spec.body:
        spec = await get_artifact(db, spec.id)
        if spec is None:
            _raise_loader_error(
                "ARTIFACT_TYPE_NOT_FOUND",
                f"Artifact type '{artifact_type}' is no longer in this agent's catalog.",
                artifact_type,
            )
    if spec.mdx_source is not None and spec.example_data is not None:
        body = build_custom_artifact_mdx_teaching_prompt(
            name=spec.name,
            label=spec.label,
            description=spec.description,
            example_data=spec.example_data,
            mdx_source=spec.mdx_source,
        )
    # Producers cap the body; a legacy row that predates the cap is refused, never truncated.
    elif artifact_spec_body_problem(spec.body) is not None:
        _raise_loader_error(
            "ARTIFACT_SPEC_INVALID",
            f"Artifact type '{artifact_type}' has no loadable spec; do not emit it.",
            artifact_type,
        )
    else:
        body = spec.body
    return (
        body
        + """

When read_artifact and update_artifact are available, edit a saved instance by its exact ID.
read_artifact supports a JSON pointer path to select a field.
Use the returned whole-content hash with update_artifact. Its patch accepts format=text (operations: path,
unique old_text, new_text) or format=json_patch (RFC 6902 operations). Read exact relevant text, preserve
unrelated data, and reread on ambiguity or conflict. For a deliberate full rewrite, read every page and
supply content instead of patch. Editing this instance does not change the artifact type or publish a draft.
"""
        + await get_artifact_brand_guidance()
    )
