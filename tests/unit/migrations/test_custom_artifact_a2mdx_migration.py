from __future__ import annotations

from copy import deepcopy
import importlib
import json
from pathlib import Path

import pytest

from agentflow_core.artifacts.custom_renderer import CustomArtifactDefinition, validate_custom_artifact_runtime_data

MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0431_custom_artifact_a2mdx")


FIXTURE = json.loads((Path(__file__).parents[2] / "fixtures/semantic_artifact.json").read_text())


def test_frozen_converter_covers_precision_options_and_refuses_oversize_definitions():
    for places in range(5):
        fixture = deepcopy(FIXTURE)
        for field in fixture["render_spec"]["sections"][0]["fields"][:3]:
            field["decimal_places"] = places
        source = MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": fixture["example_content"]}
        )
        validate_custom_artifact_runtime_data(fixture["example_content"], fixture["content"], mdx_source=source)
    fixture = deepcopy(FIXTURE)
    field = fixture["render_spec"]["sections"][0]["fields"][0]
    old_key = field["key"]
    field["key"] = "_display_0"
    for key in ("example_content", "content"):
        fixture[key]["_display_0"] = fixture[key].pop(old_key)
    source = MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
    CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": fixture["example_content"]}
    )
    validate_custom_artifact_runtime_data(fixture["example_content"], fixture["content"], mdx_source=source)
    fixture = deepcopy(FIXTURE)
    fixture["example_content"]["summary"] = "x" * 65537
    with pytest.raises(ValueError, match="64KiB"):
        MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
