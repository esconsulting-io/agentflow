"""Contract tests for reviewed generated tool drafts."""

from pydantic import ValidationError
import pytest

from framework.tools.draft import (
    ToolDraftContent,
    ToolDraftGenerationError,
    ToolDraftState,
    validate_generated_tool_draft,
)
from framework.tools.sandbox.deno_argv import deno_executable_ready


def _draft(**overrides: object) -> dict:
    value: dict = {
        "name": "lookup_account",
        "description": "Return a compact account handoff.",
        "function_code": (
            "/** @description Return details. @param account_name - Account name. */\n"
            "export function lookup_account(account_name) { return { account_name }; }"
        ),
        "args_schema": {"type": "object", "properties": {}},
        "tags": [],
        "group": "Records",
        "approval_required": False,
        "sandbox_mode": "deno",
        "export_name": "lookup_account",
    }
    value.update(overrides)
    return value


def test_tool_draft_content_accepts_the_registration_shape() -> None:
    draft = ToolDraftContent.model_validate(_draft(tags=["CRM/Accounts"]))

    assert draft.name == "lookup_account"
    assert draft.sandbox_mode == "deno"
    assert draft.tags == ["CRM/Accounts"]


@pytest.mark.parametrize("name", ["LookupAccount", "lookup-account", "1lookup"])
def test_tool_draft_content_rejects_non_canonical_names(name: str) -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(_draft(name=name))


@pytest.mark.parametrize("approval_required", ["false", 0, 1])
def test_tool_draft_content_rejects_coerced_approval_values(approval_required: object) -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(_draft(approval_required=approval_required))


@pytest.mark.parametrize("sandbox_mode", ["auto", "restricted"])
def test_tool_draft_content_rejects_unsupported_sandbox_modes(sandbox_mode: str) -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(_draft(sandbox_mode=sandbox_mode))


def test_tool_draft_content_requires_argument_schema() -> None:
    draft = _draft()
    draft.pop("args_schema")

    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(draft)


@pytest.mark.parametrize(
    "args_schema",
    [
        {},
        {"type": "array", "properties": {}},
        {"type": "object"},
        {"type": "object", "properties": {}, "required": [1]},
    ],
)
def test_tool_draft_content_rejects_malformed_argument_schema(args_schema: dict) -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(_draft(args_schema=args_schema))


def test_tool_draft_content_rejects_partial_content_before_summary() -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate({"name": "lookup_account"})


@pytest.mark.skipif(not deno_executable_ready(), reason="Requires the provisioned Deno parser")
@pytest.mark.parametrize(
    "source",
    [
        "def lookup_account(): return {}",
        "export function lookup_account() {} export function other() {}",
        "export function lookup_account() {} export const schema = {}",
        "export default function lookup_account() {}",
    ],
)
def test_generated_draft_requires_one_named_callable_export(source: str) -> None:
    with pytest.raises(ToolDraftGenerationError):
        validate_generated_tool_draft(_draft(function_code=source))


@pytest.mark.skipif(not deno_executable_ready(), reason="Requires the provisioned Deno parser")
def test_comment_and_literal_export_examples_do_not_invalidate_a_real_draft() -> None:
    source = """// Example: export function example() {}
export const lookup_account = async () => "export const unrelated = 1";"""
    validate_generated_tool_draft(_draft(function_code=source))


def test_tool_draft_content_requires_matching_export_name() -> None:
    with pytest.raises(ValidationError, match="export_name"):
        ToolDraftContent.model_validate(_draft(export_name="different_tool"))


@pytest.mark.parametrize(
    ("field", "value"),
    [("description", "x" * 4001), ("function_code", "x" * 50001)],
    ids=["description", "function_code"],
)
def test_tool_draft_content_matches_tool_registration_limits(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        ToolDraftContent.model_validate(_draft(**{field: value}))


def test_tool_draft_state_rejects_coerced_created_value() -> None:
    with pytest.raises(ValidationError):
        ToolDraftState.model_validate({"created": "true"})


def test_generated_tool_validation_returns_field_feedback_without_source_or_input() -> None:
    with pytest.raises(ToolDraftGenerationError) as error:
        validate_generated_tool_draft(_draft(export_name="wrong", approval_required="false"))
    message = str(error.value)
    assert "export_name: Value error, export_name must match name" in message
    assert "approval_required: Input should be a valid boolean" in message
    assert "function_code" not in message
    assert "input_value" not in message
