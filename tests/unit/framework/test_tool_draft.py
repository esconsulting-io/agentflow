"""Contract tests for reviewed generated tool drafts."""

from pydantic import ValidationError
import pytest

from framework.tools.draft import ToolDraftContent, ToolDraftState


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


def test_tool_draft_content_rejects_python_source() -> None:
    with pytest.raises(ValidationError, match="JavaScript function"):
        ToolDraftContent.model_validate(_draft(function_code="def lookup_account(): return {}"))


@pytest.mark.parametrize(
    "function_code",
    [
        "export function lookup_account() {} export function other() {}",
        "export function lookup_account() {} export const schema = {}",
        "function lookup_account() {}",
        "export default function lookup_account() {}",
    ],
)
def test_tool_draft_content_requires_one_named_export(function_code: str) -> None:
    with pytest.raises(ValidationError, match="export"):
        ToolDraftContent.model_validate(_draft(function_code=function_code))


@pytest.mark.parametrize(
    "function_code",
    [
        "export async function lookup_account() {}",
        "export const lookup_account = (account_name) => ({ account_name });",
        "export let lookup_account = async (account_name) => ({ account_name });",
    ],
)
def test_tool_draft_content_accepts_named_javascript_export_forms(function_code: str) -> None:
    draft = ToolDraftContent.model_validate(_draft(function_code=function_code))

    assert draft.export_name == "lookup_account"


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
