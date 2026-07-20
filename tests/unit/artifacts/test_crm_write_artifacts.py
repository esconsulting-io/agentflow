from pydantic import ValidationError
import pytest

from framework.artifacts.action_metadata import ARTIFACT_REVIEW_APPROVAL_SOURCE, resolve_artifact_action_surface
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.preview import compute_artifact_preview
from framework.artifacts.specs import get_artifact_tool_action_config, get_content_schema, normalize_artifact_content
from framework.artifacts.summarizers import get_summarizer
from framework.registry import tool_registry
from framework.streaming.artifact_parsers import parse_artifact_xml
from framework.tools.result_summarizers import _REGISTRY
from tools.records import records_tools  # noqa: F401 - imports CRM write tools into the registry for cross-checks

# Load these artifact types through discovery so their ``@artifact`` decorators
# register the summarizers and content schemas asserted below. A direct
# ``import artifacts.<type>.ARTIFACT`` would create a second module object under
# a divergent module name and trip the duplicate-registration guard once
# discovery has already run (see tests/unit/framework/test_artifact_state_updates.py).
for _artifact_type in ("crm_batch_result", "crm_change", "draft_custom_field"):
    get_artifact_default(_artifact_type)

summarize_crm_batch_result = get_summarizer("crm_batch_result")
summarize_crm_change = get_summarizer("crm_change")
summarize_draft_custom_field = get_summarizer("draft_custom_field")
CrmChangeContent = get_content_schema("crm_change")
DraftCustomFieldContent = get_content_schema("draft_custom_field")


def test_crm_drafts_declare_app_owned_backend_actions() -> None:
    assert get_artifact_default("crm_change").backend_actions == ("apply", "discard")
    assert get_artifact_default("draft_custom_field").backend_actions == ("create", "discard")
    crm_action = get_artifact_tool_action_config("crm_change", "apply")
    assert crm_action is not None
    assert crm_action.tool_names == ("get_record", "create_record", "update_record", "delete_record")
    assert ARTIFACT_REVIEW_APPROVAL_SOURCE == "artifact_review"
    assert resolve_artifact_action_surface("crm_change").action_metadata["apply"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/crm-change/apply",
        "tool_names": ["get_record", "create_record", "update_record", "delete_record"],
        "approval_source": "artifact_review",
    }


def test_crm_change_prompt_uses_canonical_writable_field_contract() -> None:
    prompt = get_artifact_default("crm_change").body

    assert "canonical field names" in prompt
    assert "field_id" in prompt
    assert "field_type" in prompt
    assert "options" in prompt
    assert "get_cached_result" in prompt
    assert "does not contain the field IDs, types, or options" in prompt
    assert "CRM-provider API names" in prompt
    assert "`writable=true`" in prompt
    assert "read/filter catalog does not authorize writes" in prompt


def test_crm_change_schema_accepts_and_summarizes_update():
    content = CrmChangeContent.model_validate(
        {
            "operation": "update",
            "object_type": "accounts",
            "record_id": "acct-1",
            "record_name": "Acme",
            "changes": [
                {
                    "field": "renewalDate",
                    "field_id": "field-17",
                    "label": "Renewal Date",
                    "field_type": "date",
                    "old_value": "2026-01-01",
                    "new_value": "2027-01-01",
                }
            ],
        }
    )

    summary = summarize_crm_change(content.model_dump())

    assert summary == {
        "title": "Update account: Acme",
        "subtitle": "1 field(s)",
    }
    assert content.changes[0].field_id == "field-17"
    assert content.changes[0].field_type == "date"


def test_crm_change_schema_requires_typed_editor_metadata_for_writes():
    with pytest.raises(ValidationError, match="field_type"):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "renewalDate",
                        "field_id": "field-17",
                        "old_value": "2026-01-01",
                        "new_value": "2027-01-01",
                    }
                ],
            }
        )


def test_crm_change_schema_preserves_picklist_options_for_review():
    content = CrmChangeContent.model_validate(
        {
            "operation": "update",
            "object_type": "accounts",
            "record_id": "acct-1",
            "record_name": "Acme",
            "changes": [
                {
                    "field": "renewalRisk",
                    "field_id": "field-18",
                    "field_type": "picklist",
                    "old_value": "medium",
                    "new_value": "low",
                    "options": [
                        {"value": "low", "label": "Low"},
                        {"value": "medium", "label": "Medium"},
                    ],
                }
            ],
        }
    )

    assert [option.model_dump() for option in content.changes[0].options or []] == [
        {"value": "low", "label": "Low", "color": None, "icon": None},
        {"value": "medium", "label": "Medium", "color": None, "icon": None},
    ]


def test_crm_change_schema_rejects_invalid_record_id_contracts():
    with pytest.raises(ValidationError, match="record_id is required"):
        CrmChangeContent.model_validate({"operation": "delete", "object_type": "accounts", "record_name": "Acme"})

    with pytest.raises(ValidationError, match="record_id must be omitted"):
        CrmChangeContent.model_validate(
            {
                "operation": "create",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [{"field": "accountName", "field_type": "text", "old_value": None, "new_value": "Acme"}],
            }
        )

    with pytest.raises(ValidationError, match="record_id cannot contain surrounding whitespace"):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": " acct-1 ",
                "record_name": "Acme",
                "changes": [{"field": "accountName", "field_type": "text", "old_value": "Old", "new_value": "Acme"}],
            }
        )

    with pytest.raises(ValidationError):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": 123,
                "record_name": "Acme",
                "changes": [{"field": "accountName", "field_type": "text", "old_value": "Old", "new_value": "Acme"}],
            }
        )


def test_crm_change_schema_enforces_operation_changes_contract():
    for operation in ("create", "update"):
        payload = {
            "operation": operation,
            "object_type": "accounts",
            "record_name": "Acme",
        }
        if operation == "update":
            payload["record_id"] = "acct-1"

        with pytest.raises(ValidationError, match="changes are required for create and update"):
            CrmChangeContent.model_validate(payload)

    with pytest.raises(ValidationError, match="changes must be empty for delete"):
        CrmChangeContent.model_validate(
            {
                "operation": "delete",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [{"field": "accountName", "field_type": "text", "old_value": "Acme", "new_value": None}],
            }
        )


def test_crm_change_schema_rejects_padded_field_names():
    with pytest.raises(ValidationError, match="field cannot contain surrounding whitespace"):
        CrmChangeContent.model_validate(
            {
                "operation": "create",
                "object_type": "accounts",
                "record_name": "Acme",
                "changes": [{"field": " accountName ", "field_type": "text", "old_value": None, "new_value": "Acme"}],
            }
        )


def test_crm_change_schema_rejects_duplicate_field_changes():
    with pytest.raises(ValidationError, match="duplicate field names"):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "renewalDate",
                        "field_type": "date",
                        "old_value": "2026-01-01",
                        "new_value": "2026-07-01",
                    },
                    {
                        "field": "renewalDate",
                        "field_type": "date",
                        "old_value": "2026-01-01",
                        "new_value": "2026-08-01",
                    },
                ],
            }
        )


def test_crm_change_schema_requires_reviewed_old_values():
    with pytest.raises(ValidationError, match="old_value"):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [{"field": "accountName", "field_type": "text", "new_value": "New Acme"}],
            }
        )

    with pytest.raises(ValidationError, match="create changes must use null old_value"):
        CrmChangeContent.model_validate(
            {
                "operation": "create",
                "object_type": "accounts",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "accountName",
                        "field_type": "text",
                        "old_value": "Old Acme",
                        "new_value": "Acme",
                    }
                ],
            }
        )


def test_draft_custom_field_schema_and_summary_enforce_options_contract():
    content = DraftCustomFieldContent.model_validate(
        {
            "object_type": "accounts",
            "label": "Migration Tier",
            "field_type": "picklist",
            "options": ["Gold", "Silver"],
        }
    )

    assert summarize_draft_custom_field(content.model_dump()) == {
        "title": "New account field: Migration Tier",
        "subtitle": "picklist · 2 options",
    }

    with pytest.raises(ValidationError, match="picklist and multi_picklist fields require options"):
        DraftCustomFieldContent.model_validate(
            {"object_type": "accounts", "label": "Migration Tier", "field_type": "picklist"}
        )

    with pytest.raises(ValidationError, match="options are only allowed"):
        DraftCustomFieldContent.model_validate(
            {"object_type": "accounts", "label": "Migration Tier", "field_type": "text", "options": ["Gold"]}
        )


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"label": " Renewal tier "}, "surrounding whitespace"),
        ({"description": " Help text "}, "surrounding whitespace"),
        ({"options": ["Gold", "Gold"]}, "duplicates"),
        ({"options": ["Gold", " Silver "]}, "exact strings"),
    ],
)
def test_custom_field_schema_matches_tool_validation(
    overrides: dict[str, object],
    message: str,
):
    with pytest.raises(ValidationError, match=message):
        DraftCustomFieldContent.model_validate(
            {
                "object_type": "accounts",
                "label": "Renewal tier",
                "field_type": "picklist",
                "description": "Help text",
                "options": ["Gold", "Silver"],
                **overrides,
            }
        )


@pytest.mark.parametrize(
    ("artifact_type", "xml", "assertion"),
    [
        (
            "crm_change",
            """
<crm_change>
  <operation>update</operation>
  <object_type>accounts</object_type>
  <record_id>acct-1</record_id>
  <record_name>Acme</record_name>
  <changes>[
    {"field":"renewalDate","field_id":"field-17","label":"Renewal Date","field_type":"date",
     "old_value":"2026-01-01","new_value":"2027-01-01"}
  ]</changes>
</crm_change>
""",
            lambda content: len(content["changes"]) == 1 and content["changes"][0]["field"] == "renewalDate",
        ),
        (
            "crm_change",
            """
<crm_change>
  <operation>create</operation>
  <object_type>contacts</object_type>
  <record_name>Ada Lovelace</record_name>
  <changes>[
    {"field":"firstName","field_type":"text","old_value":null,"new_value":"Ada"},
    {"field":"lastName","field_type":"text","old_value":null,"new_value":"Lovelace"}
  ]</changes>
</crm_change>
""",
            lambda content: len(content["changes"]) == 2 and content["record_id"] is None,
        ),
        (
            "crm_change",
            """
<crm_change>
  <operation>delete</operation>
  <object_type>accounts</object_type>
  <record_id>acct-1</record_id>
  <record_name>Acme Test Account</record_name>
</crm_change>
""",
            lambda content: content["changes"] == [] and content["record_id"] == "acct-1",
        ),
        (
            "draft_custom_field",
            """
<draft_custom_field>
  <object_type>accounts</object_type>
  <label>Migration Tier</label>
  <field_type>picklist</field_type>
  <field_kind>custom</field_kind>
  <description>Customer migration priority tier.</description>
  <options>["Gold","Silver","Bronze"]</options>
</draft_custom_field>
""",
            lambda content: content["options"] == ["Gold", "Silver", "Bronze"],
        ),
    ],
)
def test_crm_write_prompt_examples_round_trip_parser_contract(artifact_type, xml, assertion):
    parsed = parse_artifact_xml(artifact_type, xml)
    normalized = normalize_artifact_content(artifact_type, parsed)

    assert assertion(normalized)


def test_crm_batch_result_summarizer_and_cache_registration():
    result = {
        "success": True,
        "operation": "update",
        "object_type": "contacts",
        "summary": {"requested": 3, "succeeded": 2, "failed": 1},
        "results": [
            {"index": 0, "ok": True, "id": "contact-1", "error": None},
            {"index": 1, "ok": False, "id": None, "error": "bad picklist"},
            {"index": 2, "ok": True, "id": "contact-3", "error": None},
        ],
    }

    summary = summarize_crm_batch_result(result)

    assert summary["title"] == "Updated 2 of 3 contacts"
    assert summary["subtitle"] == "1 failed"
    assert summary["failed_preview"] == [{"index": 1, "ok": False, "error": "bad picklist"}]
    for tool_name in ("batch_create_records", "batch_update_records", "batch_delete_records"):
        assert _REGISTRY[tool_name].summarizer is summarize_crm_batch_result
        registered_tool = tool_registry.get_tool(tool_name)
        assert registered_tool is not None
        assert registered_tool.cache == "always"


def test_crm_batch_result_ref_resolved_payload_accepts_cache_metadata():
    payload = {
        "success": True,
        "operation": "update",
        "object_type": "contacts",
        "summary": {"requested": 1, "succeeded": 1, "failed": 0},
        "results": [{"index": 0, "ok": True, "id": "contact-1", "error": None}],
        "_cache_id": "cache-1",
    }

    assert normalize_artifact_content("crm_batch_result", payload)["summary"] == {
        "requested": 1,
        "succeeded": 1,
        "failed": 0,
    }


def test_crm_batch_result_summarizer_handles_empty_preview_probe():
    assert summarize_crm_batch_result({}) == {
        "title": "Batch CRM changes",
        "subtitle": "No results yet",
        "operation": None,
        "object_type": None,
        "summary": {"requested": 0, "succeeded": 0, "failed": 0},
        "failed_preview": [],
    }
    preview = compute_artifact_preview("crm_batch_result", {})
    assert preview is not None
    assert preview["title"] == "Batch CRM changes"
    assert preview["subtitle"] == "No results yet"


def test_crm_batch_result_summarizer_tolerates_malformed_preview_probe():
    assert summarize_crm_batch_result({"operation": "updated", "object_type": "contacts", "results": []}) == {
        "title": "Batch CRM changes",
        "subtitle": "No results yet",
        "operation": "updated",
        "object_type": "contacts",
        "summary": {"requested": 0, "succeeded": 0, "failed": 0},
        "failed_preview": [],
    }
