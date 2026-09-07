from __future__ import annotations

import importlib

import pytest

from framework.artifacts.custom_renderer import CustomArtifactDefinition

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_STORED_SOURCE = (
    "@surface renewal-scorecard catalog=basic\n\n"
    "@data\n"
    "{\n"
    '  "risk_level": "Medium",\n'
    '  "risk_tone": "warning"\n'
    "}\n\n"
    "@root\n"
    '<Card id="scorecard">\n'
    '  <Text id="risk_value" tone="{{/risk_tone}}">{{/risk_level}}</Text>\n'
    "</Card>"
)


def _migration():
    return importlib.import_module("migrations.versions.0214_a2mdx_single_data_source")


def test_migration_is_on_the_current_head() -> None:
    migration = _migration()

    assert migration.revision == "0214_a2mdx_single_data_source"
    assert migration.down_revision == "0213_byo_pricing_authorization"


def test_migration_rewrites_a_stored_document_into_a_valid_definition() -> None:
    rewritten = _migration().strip_inline_data_block(_STORED_SOURCE)

    assert rewritten == (
        "@surface renewal-scorecard catalog=basic\n\n"
        "@root\n"
        '<Card id="scorecard">\n'
        '  <Text id="risk_value" tone="{{/risk_tone}}">{{/risk_level}}</Text>\n'
        "</Card>"
    )
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": rewritten, "catalog_id": "basic"},
            "example_data": {"risk_level": "Medium", "risk_tone": "warning"},
        }
    )
    assert definition.mdx.source == rewritten
