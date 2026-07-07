from __future__ import annotations

import pytest

from framework.llm.response_formats import strict_json_schema

pytestmark = pytest.mark.unit


def test_strict_json_schema_requires_every_property() -> None:
    response_format = strict_json_schema(
        "guardrail_verdict",
        properties={
            "state": {"type": "integer"},
            "label": {"type": "string"},
            "evidence": {"type": ["string", "null"]},
        },
    )

    schema = response_format["json_schema"]["schema"]
    assert schema["required"] == ["state", "label", "evidence"]


def test_strict_json_schema_rejects_partial_required_list() -> None:
    with pytest.raises(ValueError, match="every property"):
        strict_json_schema(
            "guardrail_verdict",
            properties={
                "state": {"type": "integer"},
                "label": {"type": "string"},
                "evidence": {"type": ["string", "null"]},
            },
            required=["state", "label"],
        )


def test_strict_json_schema_rejects_empty_properties() -> None:
    with pytest.raises(ValueError, match="at least one property"):
        strict_json_schema("empty", properties={})
