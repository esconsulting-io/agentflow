"""Validation capability for Settings-authored A2MDX custom artifacts."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from framework import tool
from framework.artifacts.custom_renderer import CustomArtifactDefinition


@tool(
    label="Validate Artifact",
    tags=["artifact", "capability"],
    group="Agent Capabilities",
    icon="check_circle",
    description=(
        "Validate a complete draft_artifact_renderer definition against the exact server persistence schema. "
        "Call before emitting each draft; fix any reported errors and validate the revised definition."
    ),
    show_in_timeline=False,
)
def validate_artifact(definition: dict[str, Any]) -> dict[str, Any]:
    """Validate the exact JSON object intended for a custom artifact draft.

    Args:
        definition: Complete ``{mdx: {source, catalog_id}, example_data}``
            object, with actual newline characters in ``mdx.source``.

    Returns:
        A validation report. On success, ``artifact_body_json`` contains the
        schema-validated JSON body serialized for direct use in the artifact
        tag. This validates the server contract and A2MDX source structure; it
        does not run the SPA renderer.
    """
    try:
        validated = CustomArtifactDefinition.model_validate(definition)
    except ValidationError as exc:
        return {
            "valid": False,
            "errors": [
                {
                    "path": ".".join(str(part) for part in error["loc"]) or "$",
                    "message": error["msg"],
                }
                for error in exc.errors(include_input=False, include_url=False)
            ],
        }

    return {
        "valid": True,
        "artifact_body_json": json.dumps(validated.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")),
        "visual_rendering": "not_run",
    }
