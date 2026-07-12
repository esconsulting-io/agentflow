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
from framework.artifacts import NON_LLM_AUTHORED_ARTIFACT_TYPES, list_artifacts
from framework.context.tool_context import get_agent_id, get_artifacts
from framework.database.connection import get_database
from framework.exceptions import ToolError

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

    if (
        not isinstance(artifact_type, str)
        or not artifact_type
        or len(artifact_type) > MAX_ARTIFACT_TYPE_CHARS
        or any(char.isspace() for char in artifact_type)
    ):
        raise ToolError(
            message=(
                "artifact_type must be a non-empty type name without whitespace "
                f"and no longer than {MAX_ARTIFACT_TYPE_CHARS} characters."
            ),
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    agent_id = get_agent_id()
    if not agent_id:
        # Tools always run inside an agent's turn loop, which binds
        # ``current_agent_id`` before invoking us. Missing context = caller
        # bug, not LLM input — refuse loudly instead of leaking the tenant-wide
        # artifact catalog.
        raise ToolError(
            message="load_artifact_spec requires an agent execution context.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    if artifact_type in NON_LLM_AUTHORED_ARTIFACT_TYPES:
        raise ToolError(
            message=f"Artifact type '{artifact_type}' not found in this agent's authored artifact catalog.",
            tool_name="load_artifact_spec",
            error_type="ARTIFACT_SPEC_LOAD_ERROR",
            is_retryable=False,
            inputs=inputs,
        )

    db = await get_database()
    # Intersect by name against the agent's bound catalog (narrowed by the
    # per-call scope) so the LLM can't read artifact types outside its own
    # catalog by guessing names.
    spec = next(
        (a for a in await list_artifacts(db=db, agent_id=agent_id, scope=get_artifacts()) if a.name == artifact_type),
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

    if not spec.body.strip():
        # Legacy or customer-created catalog rows may still have no on-demand
        # teaching body. Built-in active artifacts should ship explicit bodies.
        return (
            f"Artifact type '{artifact_type}' ({spec.label}) has no separately-loadable spec — it is either "
            "produced by a tool/backend or its tag contract is already covered by your core instructions. "
            "Do not invent a tag contract; follow the owning tool's output or your core guidance."
        )
    return spec.body
