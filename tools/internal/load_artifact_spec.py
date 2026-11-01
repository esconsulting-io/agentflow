"""Artifact spec loading capability tool (Level-2 progressive disclosure).

The ``available_artifacts`` catalog block injects only each type's name +
one-line summary. This tool serves the full teaching body — the exact tag
contract (required fields, attributes, examples) — on demand, so the cached
system prefix stays small. It mirrors ``load_skill``: it requires an agent
execution context and only serves artifact types bound to that agent via the
DB catalog, preventing cross-agent probing by guessed names or ids.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from framework import tool
from framework.artifacts import is_llm_authored_artifact_type, list_artifacts
from framework.context.tool_context import get_agent_id, get_artifacts, get_auth_principal
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.services.brand_profile_service import get_artifact_brand_guidance
from framework.services.custom_artifact_service import build_custom_artifact_mdx_teaching_prompt

MAX_ARTIFACT_TYPE_CHARS = 64
ARTIFACT_TYPE_PATTERN = r"^[a-z0-9_]+$"

ArtifactType = Annotated[str, Field(min_length=1, max_length=MAX_ARTIFACT_TYPE_CHARS, pattern=ARTIFACT_TYPE_PATTERN)]


@tool(
    label="Load Artifact Spec",
    tags=["artifact", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Load an artifact type's full tag contract (required fields, attributes, examples). "
        "Call this before emitting an artifact type listed in the available artifacts catalog "
        "for the first time in a conversation."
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
    inputs = {"artifact_type": artifact_type}

    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(
            message="load_artifact_spec requires an agent execution context.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    if not is_llm_authored_artifact_type(artifact_type):
        raise ToolError(
            message=f"Artifact type '{artifact_type}' not found in this agent's authored artifact catalog.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    db = await get_database()
    spec = next(
        (
            artifact
            for artifact in await list_artifacts(db=db, agent_id=agent_id, scope=get_artifacts())
            if artifact.name == artifact_type
            and runtime_resource_is_enabled(
                get_auth_principal(),
                resource_type="artifact_type",
                resource_name=artifact.name,
                resource_id=str(artifact.id),
            )
        ),
        None,
    )
    if spec is None:
        raise ToolError(
            message=f"Artifact type '{artifact_type}' not found in this agent's catalog.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    if spec.mdx_source is not None and spec.example_data is not None:
        body = build_custom_artifact_mdx_teaching_prompt(
            name=spec.name,
            label=spec.label,
            description=spec.description,
            example_data=spec.example_data,
            mdx_source=spec.mdx_source,
        )
    elif not spec.body.strip():
        raise ToolError(
            message=f"Artifact type '{artifact_type}' has an empty teaching body.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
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
