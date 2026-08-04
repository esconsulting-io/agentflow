from pydantic import ValidationError
import pytest

from artifacts.crm_batch_change.schema import CrmBatchApplyResult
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
for _artifact_type in ("crm_batch_change", "crm_batch_result", "crm_change", "draft_custom_field"):
    get_artifact_default(_artifact_type)

summarize_crm_batch_change = get_summarizer("crm_batch_change")
summarize_crm_batch_result = get_summarizer("crm_batch_result")
summarize_crm_change = get_summarizer("crm_change")
summarize_draft_custom_field = get_summarizer("draft_custom_field")
CrmBatchChangeContent = get_content_schema("crm_batch_change")
CrmChangeContent = get_content_schema("crm_change")
DraftCustomFieldContent = get_content_schema("draft_custom_field")


def test_crm_drafts_declare_app_owned_backend_actions() -> None:
    assert get_artifact_default("crm_batch_change").backend_actions == ("apply", "discard")
    assert get_artifact_default("crm_change").backend_actions == ("apply", "discard")
    assert get_artifact_default("draft_custom_field").backend_actions == ("create", "discard")
    crm_action = get_artifact_tool_action_config("crm_change", "apply")
    assert crm_action is not None
    assert crm_action.tool_names == ("get_record", "create_record", "update_record", "delete_record")
    batch_action = get_artifact_tool_action_config("crm_batch_change", "apply")
    assert batch_action is not None
    assert batch_action.tool_names == ("get_record", "batch_update_records")
    assert batch_action.lease_timeout_seconds > records_tools.batch_update_records.timeout + 60
    assert ARTIFACT_REVIEW_APPROVAL_SOURCE == "artifact_review"
    assert resolve_artifact_action_surface("crm_change").action_metadata["apply"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/crm-change/apply",
        "tool_names": ["get_record", "create_record", "update_record", "delete_record"],
        "approval_source": "artifact_review",
    }
    assert resolve_artifact_action_surface("crm_batch_change").action_metadata["apply"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/crm-batch-change/apply",
        "tool_names": ["get_record", "batch_update_records"],
        "approval_source": "artifact_review",
    }


def test_crm_batch_change_schema_accepts_strict_editable_records() -> None:
    content = CrmBatchChangeContent.model_validate(
        {
            "operation": "update",
            "object_type": "accounts",
            "records": [
                {
                    "record_id": "acct-1",
                    "record_name": "Acme",
                    "changes": [
                        {
                            "field": "renewalRisk",
                            "field_id": "field-risk",
                            "label": "Renewal risk",
                            "field_type": "picklist",
                            "options": [
                                {"value": "low", "label": "Low"},
                                {"value": "high", "label": "High"},
                            ],
                            "old_value": "high",
                            "new_value": "low",
                        }
                    ],
                },
                {
                    "record_id": "acct-2",
                    "record_name": "Beta",
                    "changes": [
                        {
                            "field": "renewalRisk",
                            "field_id": "field-risk",
                            "label": "Renewal risk",
                            "field_type": "picklist",
                            "options": [
                                {"value": "low", "label": "Low"},
                                {"value": "high", "label": "High"},
                            ],
                            "old_value": "high",
                            "new_value": "low",
                        }
                    ],
                },
            ],
        }
    )

    assert summarize_crm_batch_change(content.model_dump()) == {
        "title": "Update 2 accounts",
        "subtitle": "2 field changes",
    }
    assert content.records[0].changes[0].options[0].value == "low"


def test_crm_batch_change_schema_requires_reviewed_field_mapping_ids() -> None:
    records = [
        {
            "record_id": f"acct-{index}",
            "record_name": f"Account {index}",
            "changes": [
                {
                    "field": "status",
                    **({"field_id": "field-status"} if index == 1 else {}),
                    "label": "Status",
                    "field_type": "text",
                    "old_value": "Inactive",
                    "new_value": "Active",
                }
            ],
        }
        for index in range(2)
    ]

    with pytest.raises(ValidationError, match="field_id"):
        CrmBatchChangeContent.model_validate({"operation": "update", "object_type": "accounts", "records": records})


@pytest.mark.parametrize(
    ("field_type", "options", "new_value", "message"),
    [
        (
            "picklist",
            [{"value": "low", "label": "Low"}],
            "Low",
            "exact option value",
        ),
        ("boolean", None, "false", "native JSON boolean"),
        ("currency", None, "100", "native JSON number"),
        (
            "multiselect",
            [{"value": "renewal", "label": "Renewal"}],
            "renewal",
            "native JSON array",
        ),
        ("text", None, " padded ", "non-empty exact string"),
    ],
)
def test_crm_batch_change_schema_rejects_repairable_new_values(field_type, options, new_value, message) -> None:
    records = [
        {
            "record_id": f"acct-{index}",
            "record_name": f"Account {index}",
            "changes": [
                {
                    "field": "reviewedField",
                    "field_id": "field-reviewed",
                    "label": "Reviewed field",
                    "field_type": field_type,
                    "options": options,
                    "old_value": None,
                    "new_value": new_value,
                }
            ],
        }
        for index in range(2)
    ]

    with pytest.raises(ValidationError, match=message):
        CrmBatchChangeContent.model_validate({"operation": "update", "object_type": "accounts", "records": records})


def test_crm_batch_change_schema_rejects_more_than_200_field_writes() -> None:
    records = [
        {
            "record_id": f"acct-{record_index}",
            "record_name": f"Account {record_index}",
            "changes": [
                {
                    "field": f"field_{record_index}_{field_index}",
                    "field_id": f"field-id-{record_index}-{field_index}",
                    "label": f"Field {record_index} {field_index}",
                    "field_type": "text",
                    "old_value": "Before",
                    "new_value": "After",
                }
                for field_index in range(field_count)
            ],
        }
        for record_index, field_count in enumerate((100, 101))
    ]

    with pytest.raises(ValidationError, match="more than 200 field changes"):
        CrmBatchChangeContent.model_validate({"operation": "update", "object_type": "accounts", "records": records})


@pytest.mark.parametrize(
    ("records", "message"),
    [
        (
            [
                {
                    "record_id": "acct-1",
                    "record_name": "Acme",
                    "changes": [
                        {
                            "field": "status",
                            "field_id": "field-status",
                            "label": "Status",
                            "field_type": "text",
                            "old_value": "Inactive",
                            "new_value": "Active",
                        }
                    ],
                }
            ],
            "at least 2",
        ),
        (
            [
                {
                    "record_id": "acct-1",
                    "record_name": "Acme",
                    "changes": [
                        {
                            "field": "status",
                            "field_id": "field-status",
                            "label": "Status",
                            "field_type": "text",
                            "old_value": "Inactive",
                            "new_value": "Active",
                        }
                    ],
                },
                {
                    "record_id": "acct-1",
                    "record_name": "Acme duplicate",
                    "changes": [
                        {
                            "field": "status",
                            "field_id": "field-status",
                            "label": "Status",
                            "field_type": "text",
                            "old_value": "Inactive",
                            "new_value": "Active",
                        }
                    ],
                },
            ],
            "duplicate record IDs",
        ),
    ],
)
def test_crm_batch_change_schema_rejects_non_batch_or_duplicate_records(records, message) -> None:
    with pytest.raises(ValidationError, match=message):
        CrmBatchChangeContent.model_validate({"operation": "update", "object_type": "accounts", "records": records})


def test_crm_batch_result_rejects_summary_that_disagrees_with_rows() -> None:
    with pytest.raises(ValidationError, match="per-record results"):
        CrmBatchApplyResult.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "summary": {
                    "requested": 2,
                    "succeeded": 1,
                    "with_issues": 1,
                    "failed": 0,
                    "outcome_unknown": 0,
                },
                "results": [
                    {
                        "index": 0,
                        "ok": True,
                        "syncly_persisted": True,
                        "outcome_unknown": False,
                        "id": "acct-1",
                        "error": None,
                        "name": "Acme",
                        "fields": {"status": "Active"},
                        "search_index_success": True,
                        "crm_writeback_partial": None,
                    },
                    {
                        "index": 1,
                        "ok": True,
                        "syncly_persisted": True,
                        "outcome_unknown": False,
                        "id": "acct-2",
                        "error": None,
                        "name": "Beta",
                        "fields": {"status": "Active"},
                        "search_index_success": True,
                        "crm_writeback_partial": None,
                    },
                ],
            }
        )


def test_crm_batch_result_requires_syncly_values_for_confirmed_crm_rejection() -> None:
    with pytest.raises(ValidationError, match="Syncly-confirmed field values"):
        CrmBatchApplyResult.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "summary": {
                    "requested": 2,
                    "succeeded": 1,
                    "with_issues": 1,
                    "failed": 0,
                    "outcome_unknown": 0,
                },
                "results": [
                    {
                        "index": 0,
                        "ok": False,
                        "syncly_persisted": True,
                        "outcome_unknown": False,
                        "id": "acct-1",
                        "error": "Salesforce rejected the update",
                        "name": "Acme",
                        "fields": {},
                        "search_index_success": True,
                        "crm_writeback_partial": False,
                    },
                    {
                        "index": 1,
                        "ok": True,
                        "syncly_persisted": True,
                        "outcome_unknown": False,
                        "id": "acct-2",
                        "error": None,
                        "name": "Beta",
                        "fields": {"status": "Active"},
                        "search_index_success": True,
                        "crm_writeback_partial": None,
                    },
                ],
            }
        )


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
                    "label": "Renewal risk",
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


@pytest.mark.parametrize(
    ("field_type", "options", "new_value", "message"),
    [
        ("picklist", [{"value": "low", "label": "Low"}], "Low", "exact option value"),
        ("boolean", None, "true", "native JSON boolean"),
        ("number", None, "10", "native JSON number"),
        ("date", None, "tomorrow", "YYYY-MM-DD"),
        ("text", None, " padded ", "non-empty exact string"),
    ],
)
def test_crm_change_schema_rejects_repairable_new_values(field_type, options, new_value, message):
    with pytest.raises(ValidationError, match=message):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": "acct-1",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "reviewedField",
                        "field_id": "field-reviewed",
                        "label": "Reviewed field",
                        "field_type": field_type,
                        "options": options,
                        "old_value": None,
                        "new_value": new_value,
                    }
                ],
            }
        )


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
                "changes": [
                    {
                        "field": "accountName",
                        "label": "Account name",
                        "field_type": "text",
                        "old_value": None,
                        "new_value": "Acme",
                    }
                ],
            }
        )

    with pytest.raises(ValidationError, match="record_id cannot contain surrounding whitespace"):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": " acct-1 ",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "accountName",
                        "label": "Account name",
                        "field_type": "text",
                        "old_value": "Old",
                        "new_value": "Acme",
                    }
                ],
            }
        )

    with pytest.raises(ValidationError):
        CrmChangeContent.model_validate(
            {
                "operation": "update",
                "object_type": "accounts",
                "record_id": 123,
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "accountName",
                        "label": "Account name",
                        "field_type": "text",
                        "old_value": "Old",
                        "new_value": "Acme",
                    }
                ],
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
                "changes": [
                    {
                        "field": "accountName",
                        "label": "Account name",
                        "field_type": "text",
                        "old_value": "Acme",
                        "new_value": None,
                    }
                ],
            }
        )


def test_crm_change_schema_rejects_padded_field_names():
    with pytest.raises(ValidationError, match="field cannot contain surrounding whitespace"):
        CrmChangeContent.model_validate(
            {
                "operation": "create",
                "object_type": "accounts",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": " accountName ",
                        "label": "Account name",
                        "field_type": "text",
                        "old_value": None,
                        "new_value": "Acme",
                    }
                ],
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
                        "label": "Renewal date",
                        "field_type": "date",
                        "old_value": "2026-01-01",
                        "new_value": "2026-07-01",
                    },
                    {
                        "field": "renewalDate",
                        "label": "Renewal date",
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
                "changes": [
                    {"field": "accountName", "label": "Account name", "field_type": "text", "new_value": "New Acme"}
                ],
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
                        "label": "Account name",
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
            "crm_batch_change",
            """
<crm_batch_change>
  <operation>update</operation>
  <object_type>accounts</object_type>
  <records>[
    {
      "record_id":"acct-1","record_name":"Acme",
      "changes":[{
        "field":"renewalRisk","field_id":"field-risk","label":"Renewal risk",
        "field_type":"picklist","options":[{"value":"low","label":"Low"}],
        "old_value":"high","new_value":"low"
      }]
    },
    {
      "record_id":"acct-2","record_name":"Beta",
      "changes":[{
        "field":"renewalRisk","field_id":"field-risk","label":"Renewal risk",
        "field_type":"picklist","options":[{"value":"low","label":"Low"}],
        "old_value":"high","new_value":"low"
      }]
    }
  ]</records>
</crm_batch_change>
""",
            lambda content: len(content["records"]) == 2 and content["records"][1]["changes"][0]["new_value"] == "low",
        ),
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
    {"field":"firstName","label":"First name","field_type":"text","old_value":null,"new_value":"Ada"},
    {"field":"lastName","label":"Last name","field_type":"text","old_value":null,"new_value":"Lovelace"}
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
        "summary": {
            "requested": 3,
            "succeeded": 2,
            "with_issues": 0,
            "failed": 1,
            "outcome_unknown": 0,
        },
        "results": [
            {
                "index": 0,
                "ok": True,
                "syncly_persisted": True,
                "outcome_unknown": False,
                "id": "contact-1",
                "error": None,
                "fields": {"email": "one@example.com"},
                "search_index_success": True,
                "crm_writeback_partial": None,
            },
            {
                "index": 1,
                "ok": False,
                "syncly_persisted": False,
                "outcome_unknown": False,
                "id": "contact-2",
                "error": "bad picklist",
                "fields": {},
                "search_index_success": None,
                "crm_writeback_partial": None,
            },
            {
                "index": 2,
                "ok": True,
                "syncly_persisted": True,
                "outcome_unknown": False,
                "id": "contact-3",
                "error": None,
                "fields": {"email": "three@example.com"},
                "search_index_success": True,
                "crm_writeback_partial": None,
            },
        ],
    }

    summary = summarize_crm_batch_result(result)

    assert summary["title"] == "Updated 2 of 3 contacts"
    assert summary["subtitle"] == "1 failed"
    assert summary["failed_preview"][0]["id"] == "contact-2"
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
        "summary": {
            "requested": 2,
            "succeeded": 2,
            "with_issues": 0,
            "failed": 0,
            "outcome_unknown": 0,
        },
        "results": [
            {
                "index": index,
                "ok": True,
                "syncly_persisted": True,
                "outcome_unknown": False,
                "id": f"contact-{index + 1}",
                "error": None,
                "fields": {"email": f"contact-{index + 1}@example.com"},
                "search_index_success": True,
                "crm_writeback_partial": None,
            }
            for index in range(2)
        ],
        "_cache_id": "cache-1",
    }

    assert normalize_artifact_content("crm_batch_result", payload)["summary"] == {
        "requested": 2,
        "succeeded": 2,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 0,
    }


def test_crm_batch_result_summarizer_handles_empty_preview_probe():
    assert summarize_crm_batch_result({}) == {
        "title": "Batch CRM changes",
        "subtitle": "No results yet",
        "operation": None,
        "object_type": None,
        "summary": {
            "requested": 0,
            "succeeded": 0,
            "with_issues": 0,
            "failed": 0,
            "outcome_unknown": 0,
        },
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
        "summary": {
            "requested": 0,
            "succeeded": 0,
            "with_issues": 0,
            "failed": 0,
            "outcome_unknown": 0,
        },
        "failed_preview": [],
    }
