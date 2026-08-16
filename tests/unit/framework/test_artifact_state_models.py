from __future__ import annotations

from pydantic import ValidationError
import pytest

from framework.artifacts import get_content_schema, normalize_artifact_state
from framework.artifacts.defaults import load_artifact_defaults

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

load_artifact_defaults()


def test_draft_skill_state_accepts_stream_completion():
    normalized = normalize_artifact_state("draft_skill", {"stream_status": "complete"})

    assert normalized["stream_status"] == "complete"


def test_draft_skill_state_accepts_assignment():
    normalized = normalize_artifact_state("draft_skill", {"assigned": True})

    assert normalized["assigned"] is True


def test_draft_artifact_renderer_state_accepts_saved_artifact():
    normalized = normalize_artifact_state(
        "draft_artifact_renderer",
        {
            "saved": True,
            "saved_at": "2026-07-15T12:00:00+00:00",
            "saved_artifact_id": "11111111-2222-3333-4444-555555555555",
        },
    )

    assert normalized["saved"] is True
    assert normalized["saved_artifact_id"] == "11111111-2222-3333-4444-555555555555"


def test_draft_artifact_renderer_state_accepts_assignment():
    normalized = normalize_artifact_state("draft_artifact_renderer", {"assigned": True})

    assert normalized["assigned"] is True


def test_draft_tool_state_accepts_created_tool():
    normalized = normalize_artifact_state(
        "draft_tool",
        {
            "created": True,
            "created_at": "2026-07-15T12:00:00+00:00",
            "tool_id": "tool-1",
            "assigned": True,
        },
    )

    assert normalized["created"] is True
    assert normalized["tool_id"] == "tool-1"
    assert normalized["assigned"] is True


@pytest.mark.parametrize("artifact_type", ["draft_skill", "draft_artifact_renderer"])
def test_draft_states_persist_assignment(artifact_type: str):
    normalized = normalize_artifact_state(artifact_type, {"assigned": True})

    assert normalized["assigned"] is True


def test_draft_tool_content_requires_the_deno_javascript_contract():
    content = {
        "name": "lookup_account",
        "description": "Return an account handoff.",
        "function_code": "export function lookup_account(account_name) { return { account_name }; }",
        "args_schema": {
            "type": "object",
            "properties": {"account_name": {"type": "string"}},
            "required": ["account_name"],
        },
        "tags": [],
        "group": None,
        "require_approval": False,
        "sandbox_mode": "deno",
        "export_name": "lookup_account",
    }

    schema = get_content_schema("draft_tool")
    assert schema is not None
    normalized = schema.model_validate(content).model_dump()
    assert normalized["sandbox_mode"] == "deno"
    assert normalized["export_name"] == "lookup_account"


def test_draft_tool_content_rejects_python_function_code():
    schema = get_content_schema("draft_tool")
    assert schema is not None

    with pytest.raises(ValidationError):
        schema.model_validate(
            {
                "name": "lookup_account",
                "description": "Return an account handoff.",
                "function_code": 'def lookup_account(account_name):\n    return {"account_name": account_name}',
                "args_schema": {"type": "object", "properties": {}},
                "tags": [],
                "group": None,
                "require_approval": False,
                "sandbox_mode": "deno",
                "export_name": "lookup_account",
            },
        )
