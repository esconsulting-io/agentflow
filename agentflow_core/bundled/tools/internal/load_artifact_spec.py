"""Artifact spec loading capability tool (Level-2 progressive disclosure).

The ``available_artifacts`` catalog block injects only each type's name +
one-line summary. Specs can place an advanced reference after a standalone
``<!-- agentflow:reference -->`` line. Request full=True for the entire body.
It mirrors ``load_skill``: it requires an agent
execution context and only serves artifact types bound to that agent via the
DB catalog, preventing cross-agent probing by guessed names or ids.
"""

from __future__ import annotations

from typing import Annotated, NoReturn

from pydantic import Field

from agentflow_core import tool
from agentflow_core.artifacts import get_artifact, is_llm_authored_artifact_type
from agentflow_core.artifacts.custom_artifact_prompt import build_custom_artifact_mdx_teaching_prompt
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.specs import artifact_spec_body_problem
from agentflow_core.bundled.tools.internal.load_skill import load_skill
from agentflow_core.context.tool_context import get_artifacts, get_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.first_party.brand.brand_profile_service import get_artifact_brand_guidance
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts

logger = get_logger()

TOOL_NAME = "load_artifact_spec"
MAX_ARTIFACT_TYPE_CHARS = 64
ARTIFACT_TYPE_PATTERN = r"^[a-z0-9_]+$"
MAX_NAMES_IN_ERROR = 40

ArtifactType = Annotated[str, Field(min_length=1, max_length=MAX_ARTIFACT_TYPE_CHARS, pattern=ARTIFACT_TYPE_PATTERN)]


def _raise_loader_error(error_type: str, message: str, name: str) -> NoReturn:
    logger.info(
        "load_artifact_spec rejected",
        event=f"{TOOL_NAME}.rejected",
        data={"error_type": error_type, "artifact_type": name},
    )
    raise ToolError(
        message=message,
        tool_name=TOOL_NAME,
        error_type=error_type,
        is_retryable=False,
        inputs={"name": name},
    )


@tool(
    parallel_safe=True,
    label="Load Artifact Spec",
    side_effects="none",
    tags=["artifact", "capability"],
    group="Agent Capabilities",
    icon="book",
    description=(
        "Load the format needed to display a requested item in chat. Use its exact name from <available_artifacts>."
    ),
    show_in_timeline=False,
    evictable=True,
)
async def load_artifact_spec(name: ArtifactType, full: bool = False) -> str:
    """Return the teaching body for an artifact type in this agent's catalog.

    Args:
        name: Artifact type name (the XML tag name) from the available
            artifacts catalog, e.g. ``report`` or ``draft_email``.
        full: Include the advanced reference for specialized requests.
    """
    agent_id = get_agent_id()
    if not agent_id:
        _raise_loader_error(
            "MISSING_CONTEXT", "load_artifact_spec requires an authenticated agent execution context.", name
        )

    if not is_llm_authored_artifact_type(name):
        _raise_loader_error(
            "ARTIFACT_TYPE_NOT_AUTHORED",
            f"'{name}' is produced by a tool, not authored as a tag; do not load or emit it.",
            name,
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
    spec = next((artifact for artifact in enabled if artifact.name == name), None)
    if spec is None:
        names = sorted(artifact.name for artifact in enabled if is_llm_authored_artifact_type(artifact.name))
        shown = ", ".join(names[:MAX_NAMES_IN_ERROR])
        if len(names) > MAX_NAMES_IN_ERROR:
            shown += f" (+{len(names) - MAX_NAMES_IN_ERROR} more)"
        catalog = f" Available: {shown}." if names else " This agent has no authored artifact types."
        _raise_loader_error(
            "ARTIFACT_TYPE_NOT_FOUND",
            f"Artifact type '{name}' is not in this agent's catalog.{catalog} "
            "Use an exact <name> from <available_artifacts>.",
            name,
        )

    # The run composition carries metadata only; read the teaching body for the one type requested.
    if not spec.body:
        spec = await get_artifact(db, spec.id)
        if spec is None:
            _raise_loader_error(
                "ARTIFACT_TYPE_NOT_FOUND",
                f"Artifact type '{name}' is no longer in this agent's catalog.",
                name,
            )
    related = ""
    if spec.mdx_source is not None and spec.example_data is not None:
        native = sorted(a.name for a in enabled if a.mdx_source is None and is_llm_authored_artifact_type(a.name))
        if native:
            related = f"Native formats available via load_artifact_spec: {', '.join(native)}.\n"

    # A packaged view changes presentation only. Its teaching contract still belongs to ARTIFACT.py.
    default = get_artifact_default(spec.name)
    packaged = default is not None and default.id == spec.id and default.mdx_source is not None
    if spec.mdx_source is not None and spec.example_data is not None and not packaged:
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
            f"Artifact type '{name}' has no loadable spec; do not emit it.",
            name,
        )
    else:
        body = spec.body
        if not full:
            guide, marker, _ = body.partition("\n<!-- agentflow:reference -->\n")
            if marker and guide.strip():
                body = guide.rstrip() + "\n\nFor the full reference call load_artifact_spec again with full=true."
    # Only the canonical artifact can opt into one scoped skill read, regardless of slide count.
    if default is not None and default.id == spec.id and default.authoring_skill is not None:
        body += "\n\n" + await load_skill(skill_name=default.authoring_skill)
    return (
        f"Format: {spec.label} (XML tag: {spec.name}).\n"
        f"{related}"
        "Emit each item once as raw XML. The app renders it without a file or image tool.\n\n"
        + body
        + await get_artifact_brand_guidance()
    )
