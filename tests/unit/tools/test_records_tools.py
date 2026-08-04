import asyncio
from contextlib import ExitStack, contextmanager
import json
import re
from unittest.mock import AsyncMock, patch
from uuid import UUID

from graphql import parse
from graphql.language import FieldNode, OperationDefinitionNode
import pytest

from framework.context.tool_context import clear_context, ensure_request_cache
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tools import _record_metadata
from tools.records.custom_objects import CUSTOM_OBJECT_FILTER_OPERATORS
from tools.records.field_mapping import (
    _field_options_from_mapping,
    _require_limit,
    _require_offset,
)
from tools.records.queries import (
    BATCH_CREATE_RECORDS_MUTATION,
    BATCH_DELETE_RECORDS_MUTATION,
    CREATE_CUSTOM_FIELD_MUTATION,
    CREATE_RECORD_MUTATION,
    DELETE_RECORD_MUTATION,
    METRIC_DRILLDOWN_QUERY,
)
from tools.records.records_tools import (
    batch_create_records,
    batch_delete_records,
    batch_update_records,
    create_custom_field,
    create_record,
    delete_record,
    describe_picklist,
    get_record,
    get_record_fields,
    get_view,
    list_custom_object_schemas,
    list_records,
    list_views,
    record_metric_drilldown,
    search_custom_objects,
    search_records,
    update_account_owner,
    update_contact_account,
    update_record,
    update_record_field,
)
from tools.records.search import FIELD_FILTER_OPERATORS, _compact_search_record
from tools.records.value_coercion import _coerce_update_value, _validate_temporal_value
from tools.records.views import _days_from_date_preset


@pytest.fixture(autouse=True)
def clear_request_context():
    clear_context()
    yield
    clear_context()


@contextmanager
def patch_graphql(mock_execute: AsyncMock):
    """Patch the `execute_graphql` call sites used by records tools.

    `records_tools` calls it directly for its own queries; the shared metadata
    loader and split records helper modules call it for metadata, search/detail,
    and custom-object queries. Tests need them patched against the same mock so
    a single AsyncMock controls every GraphQL hop.
    """
    with ExitStack() as stack:
        stack.enter_context(patch("tools.records.records_tools.execute_graphql", mock_execute))
        stack.enter_context(patch("tools.records.search.execute_graphql", mock_execute))
        stack.enter_context(patch("tools.records.custom_objects.execute_graphql", mock_execute))
        stack.enter_context(patch("tools._record_metadata.execute_graphql", mock_execute))
        yield mock_execute


def record_runtime(call_id: str = "record-tool-call"):
    return build_tool_runtime_context(call_id=call_id)


def record_lifecycle_payload(
    *,
    object_type: str = "accounts",
    record_id: str = "acct-1",
    record: object = None,
    success: bool = True,
    crm_source_system: str | None = "salesforce",
    crm_writeback_success: bool | None = True,
    crm_writeback_error: str | None = None,
    crm_writeback_partial: bool | None = None,
    outcome_unknown: bool = False,
    es_index_success: bool = True,
):
    return {
        "success": success,
        "record": record,
        "objectType": object_type,
        "recordId": record_id,
        "crmSourceSystem": crm_source_system,
        "crmWritebackSuccess": crm_writeback_success,
        "crmWritebackError": crm_writeback_error,
        "crmWritebackPartial": crm_writeback_partial,
        "outcomeUnknown": outcome_unknown,
        "esIndexSuccess": es_index_success,
    }


def field_writeback_payload(
    *,
    success: bool = True,
    crm_writeback_success: bool | None = True,
    crm_writeback_error: str | None = None,
    crm_writeback_partial: bool | None = None,
    outcome_unknown: bool = False,
    es_index_success: bool | None = True,
):
    return {
        "success": success,
        "crmWritebackSuccess": crm_writeback_success,
        "crmWritebackError": crm_writeback_error,
        "crmWritebackPartial": crm_writeback_partial,
        "outcomeUnknown": outcome_unknown,
        "esIndexSuccess": es_index_success,
    }


def test_metric_drilldown_query_uses_current_email_identifier_contract():
    assert "emails {\n        emailId" in METRIC_DRILLDOWN_QUERY
    assert "emails {\n        id" not in METRIC_DRILLDOWN_QUERY


def _top_level_field_selection(query: str, field_name: str) -> tuple[str, ...]:
    document = parse(query)
    for definition in document.definitions:
        if not isinstance(definition, OperationDefinitionNode):
            continue
        for selection in definition.selection_set.selections:
            if not isinstance(selection, FieldNode) or selection.name.value != field_name:
                continue
            if selection.selection_set is None:
                return ()
            return tuple(
                child.name.value for child in selection.selection_set.selections if isinstance(child, FieldNode)
            )
    raise AssertionError(f"Query does not select top-level field {field_name!r}")


def test_record_metadata_field_mapping_queries_stay_in_sync():
    assert _top_level_field_selection(_record_metadata.GET_FIELD_MAPPINGS_QUERY, "getFieldMappings") == (
        _top_level_field_selection(_record_metadata.GET_RECORD_METADATA_QUERY, "getFieldMappings")
    )


@pytest.mark.parametrize(
    ("query", "field_name", "required_fields"),
    [
        (
            CREATE_RECORD_MUTATION,
            "createRecord",
            {"success", "record", "recordId", "outcomeUnknown", "esIndexSuccess"},
        ),
        (
            DELETE_RECORD_MUTATION,
            "deleteRecord",
            {"success", "recordId", "outcomeUnknown", "esIndexSuccess"},
        ),
        (
            BATCH_CREATE_RECORDS_MUTATION,
            "batchCreateRecords",
            {"results", "succeeded", "failed", "outcomeUnknown"},
        ),
        (
            BATCH_DELETE_RECORDS_MUTATION,
            "batchDeleteRecords",
            {"results", "succeeded", "failed", "outcomeUnknown"},
        ),
    ],
)
def test_record_lifecycle_queries_select_confirmed_outcomes(query, field_name, required_fields):
    assert required_fields.issubset(_top_level_field_selection(query, field_name))
    assert "outbox" not in query


def _tool_required_fields(tool_func) -> set[str]:
    schema_model = tool_func._tool.args_schema
    if hasattr(schema_model, "model_json_schema"):
        schema = schema_model.model_json_schema()
        return set(schema.get("required", []))
    return set(getattr(schema_model, "required", []))


def _collect_schema_enums(node) -> list[list[str]]:
    if isinstance(node, list):
        enums = []
        for item in node:
            enums.extend(_collect_schema_enums(item))
        return enums
    if not isinstance(node, dict):
        return []
    enums = [node["enum"]] if isinstance(node.get("enum"), list) else []
    for value in node.values():
        enums.extend(_collect_schema_enums(value))
    return enums


_DOCUMENTED_RECORD_KEYS_PATTERN = re.compile(r"records: \[\{(?P<keys>[^}]*)}]")


def _documented_record_keys(tool_func) -> set[str]:
    description = tool_func._tool.description
    match = _DOCUMENTED_RECORD_KEYS_PATTERN.search(description)
    assert match is not None, f"{tool_func._tool.name} description must document records item keys"
    return {part.strip() for part in match.group("keys").split(",") if part.strip() != "..."}


def test_records_tool_descriptions_match_compact_record_keys():
    compact_records = [
        _compact_search_record(
            "accounts",
            {
                "accountId": "acct-1",
                "accountName": "Acme",
                "website": "https://example.com",
            },
        ),
        _compact_search_record(
            "contacts",
            {
                "contactId": "contact-1",
                "firstName": "Ada",
                "lastName": "Lovelace",
            },
        ),
        _compact_search_record(
            "opportunities",
            {
                "opportunityId": "opp-1",
                "name": "Acme Renewal",
            },
        ),
    ]
    documented_search_keys = _documented_record_keys(search_records)
    documented_list_keys = _documented_record_keys(list_records)

    assert documented_search_keys == {"id", "display_name", "object_type"}
    assert documented_list_keys == {"id", "display_name"}
    for compact_record in compact_records:
        compact_keys = set(compact_record)
        assert documented_search_keys <= compact_keys
        assert documented_list_keys <= compact_keys
    assert "display_name" in search_records._tool.description
    assert "display_name" in list_records._tool.description
    assert "has_more: bool" in list_records._tool.description
    assert "hasMore" not in list_records._tool.description


def test_records_tool_schema_has_specific_param_descriptions():
    tool_funcs = [
        search_records,
        list_records,
        get_record_fields,
        get_record,
        list_views,
        get_view,
        record_metric_drilldown,
        create_record,
        update_record,
        delete_record,
        update_record_field,
        update_account_owner,
        update_contact_account,
        batch_create_records,
        batch_update_records,
        batch_delete_records,
        create_custom_field,
        describe_picklist,
        list_custom_object_schemas,
        search_custom_objects,
    ]

    generic_descriptions = []
    for tool_func in tool_funcs:
        properties = tool_func._tool.input_schema_openai["properties"]
        for param_name, param_schema in properties.items():
            if param_name == "blocking":
                continue
            description = param_schema.get("description", "")
            if description.startswith("Parameter "):
                generic_descriptions.append(f"{tool_func._tool.name}.{param_name}")

    assert generic_descriptions == []
    create_fields_description = create_record._tool.input_schema_openai["properties"]["fields"]["description"]
    batch_records_description = batch_create_records._tool.input_schema_openai["properties"]["records"]["description"]
    batch_updates_description = batch_update_records._tool.input_schema_openai["properties"]["updates"]["description"]
    batch_fields_description = batch_create_records._tool.input_schema_openai["properties"]["records"]["items"][
        "description"
    ]
    for description in (create_fields_description, batch_fields_description):
        compact_description = " ".join(description.split())
        assert "Canonical field name" in compact_description
        assert "non-field prose" in compact_description
        assert "get_record_fields" in compact_description
    assert "accountName/website" in create_fields_description
    assert "firstName/lastName/email" in create_fields_description
    assert "provider API names" in create_fields_description
    assert "accountName/website" in batch_fields_description
    for tool_func in (create_record, update_record, batch_create_records, batch_update_records):
        assert "canonical" in tool_func._tool.description
    assert "canonical field" in batch_records_description
    assert "canonical field" in batch_updates_description
    assert "human-readable" not in batch_records_description
    assert "human-readable" not in batch_updates_description

    for tool_func, parameter_name, single_tool_name in (
        (batch_create_records, "records", "create_record"),
        (batch_update_records, "updates", "update_record"),
        (batch_delete_records, "record_ids", "delete_record"),
    ):
        parameter_schema = tool_func._tool.input_schema_openai["properties"][parameter_name]
        assert parameter_schema["minItems"] == 2
        assert single_tool_name in tool_func._tool.description


def test_describe_picklist_object_type_schema_uses_record_object_enum():
    object_type_schema = describe_picklist._tool.input_schema_openai["properties"]["object_type"]
    enum_values = {value for enum in _collect_schema_enums(object_type_schema) for value in enum}

    assert enum_values == {"accounts", "contacts", "opportunities"}


def test_records_field_id_parameter_descriptions_reference_get_record_fields_id_key():
    for tool_func in (record_metric_drilldown, update_record_field):
        description = tool_func._tool.input_schema_openai["properties"]["field_id"]["description"]
        assert "`id` value from get_record_fields" in description
        assert "`field_id` from get_record_fields" not in description


def test_describe_picklist_schema_is_direct_lookup_not_fallback():
    description = describe_picklist._tool.description

    assert "Fallback" not in description
    assert "by name" in description


@pytest.mark.asyncio
async def test_get_record_fields_loads_plural_object_type():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "17",
                    "name": "renewal_status",
                    "label": "Renewal Status",
                    "type": "text",
                    "fieldStorage": "EAV",
                    "sourceSystem": "salesforce",
                    "sourceFieldPath": "Renewal_Status__c",
                    "crmApiFieldName": "Renewal_Status__c",
                    "snowflakeColumnName": "renewal_status",
                    "isActive": True,
                    "readonly": False,
                    "systemLocked": False,
                    "metadata": {},
                }
            ],
            "getSynclyObjectDefinition": [
                {
                    "name": "accountName",
                    "label": "Account Name",
                    "type": "text",
                    "mysqlColumnName": "accountName",
                    "snowflakeColumnName": "account_name",
                }
            ],
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record_fields(object_type="accounts", field_names=None)

    variables = mock_execute.await_args.args[2]
    assert variables == {
        "targetTableName": "accounts",
        "objectType": "accounts",
        "fieldNames": None,
        "fieldIds": None,
    }
    assert result["object_type"] == "accounts"
    assert result["counts"]["built_in_fields"] == 1


@pytest.mark.asyncio
async def test_get_record_fields_preserves_every_exact_name_match():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "17",
                    "name": "website",
                    "label": "Website",
                    "type": "text",
                    "fieldStorage": "EAV",
                    "isActive": True,
                    "readonly": False,
                    "systemLocked": False,
                    "metadata": {},
                },
                {
                    "id": "18",
                    "name": "website",
                    "label": "Partner website",
                    "type": "text",
                    "fieldStorage": "EAV",
                    "isActive": True,
                    "readonly": False,
                    "systemLocked": False,
                    "metadata": {},
                },
            ],
            "getSynclyObjectDefinition": [
                {
                    "name": "website",
                    "label": "Website",
                    "type": "text",
                    "mysqlColumnName": "website",
                    "snowflakeColumnName": "website",
                }
            ],
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record_fields(
            object_type="accounts",
            field_names=["website"],
        )

    assert mock_execute.await_args.args[2] == {
        "targetTableName": "accounts",
        "objectType": "accounts",
        "fieldNames": ["website"],
        "fieldIds": None,
    }
    assert [field["id"] for field in result["built_in_fields"]] == ["website"]
    assert [field["id"] for field in result["fields"]] == ["17", "18"]


@pytest.mark.asyncio
async def test_get_record_fields_rejects_non_exact_or_duplicate_names_before_io():
    mock_execute = AsyncMock()

    with patch_graphql(mock_execute):
        with pytest.raises(ToolError, match="cannot contain surrounding whitespace"):
            await get_record_fields(object_type="accounts", field_names=[" website"])
        with pytest.raises(ToolError, match="must not contain duplicates"):
            await get_record_fields(
                object_type="accounts",
                field_names=["website", "website"],
            )

    mock_execute.assert_not_awaited()


def test_search_records_schema_requires_objects():
    assert "objects" in _tool_required_fields(search_records)


def test_records_pagination_helpers_reject_bool_values():
    with pytest.raises(ToolError, match="limit must be an integer"):
        _require_limit(True, tool_name="list_records")

    with pytest.raises(ToolError, match="offset must be an integer"):
        _require_offset(False, tool_name="list_records")


def test_records_pagination_helpers_reject_out_of_range_bounds():
    with pytest.raises(ToolError, match="limit must be between 1 and 100"):
        _require_limit(500, tool_name="list_records", max_limit=100)

    with pytest.raises(ToolError, match="limit must be between 1 and 100"):
        _require_limit(0, tool_name="list_records", max_limit=100)

    with pytest.raises(ToolError, match="offset must be between 0 and 10000"):
        _require_offset(-5, tool_name="list_records")


def test_records_temporal_validation_normalizes_only_utc_suffix():
    assert (
        _validate_temporal_value(
            "2026-01-01T10:00:00z",
            "Renewal Date",
            field_type="datetime",
            tool_name="update_record_field",
        )
        == "2026-01-01T10:00:00z"
    )

    with pytest.raises(ToolError, match="must be an ISO datetime"):
        _validate_temporal_value(
            "2026-01-01T10:00:00zjunk",
            "Renewal Date",
            field_type="datetime",
            tool_name="update_record_field",
        )


def test_view_date_preset_dynamic_patterns_respect_prefix():
    assert _days_from_date_preset("last_14_days", prefix="last") == 14
    assert _days_from_date_preset("next_14_days", prefix="next") == 14
    assert _days_from_date_preset("next_14_days", prefix="last") is None
    assert _days_from_date_preset("last_14_days", prefix="next") is None


def test_only_records_crm_write_tools_require_approval():
    write_tools = [
        create_record,
        update_record,
        delete_record,
        update_record_field,
        update_account_owner,
        update_contact_account,
        batch_create_records,
        batch_update_records,
        batch_delete_records,
        create_custom_field,
    ]
    for tool_func in write_tools:
        assert tool_func._tool.requires_approval()

    read_tools = [
        search_records,
        list_records,
        get_record_fields,
        get_record,
        list_views,
        get_view,
        record_metric_drilldown,
        list_custom_object_schemas,
        search_custom_objects,
    ]
    for tool_func in read_tools:
        assert not tool_func._tool.requires_approval()


@pytest.mark.asyncio
async def test_automated_workflow_never_policy_executes_create_record():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [{"name": "accountName", "label": "Account Name", "type": "text"}],
            },
            {"createRecord": record_lifecycle_payload(record={"id": "acct-1", "accountName": "Acme"})},
        ]
    )

    with patch_graphql(mock_execute):
        events = [
            event
            async for event in create_record._tool.run(
                input=json.dumps({"object_type": "accounts", "fields": {"accountName": "Acme"}}),
                call_id="crm-create-record",
                runtime=build_tool_runtime_context(
                    call_id="crm-create-record",
                    request_context=RuntimeContext(
                        automated=True,
                        origin_type="workflow_chat",
                        tool_approval_policies={"never": ["create_record"]},
                    ),
                ),
            )
        ]

    assert not any(event.type == EventType.APPROVAL_REQUIRED for event in events)
    assert any(event.type == EventType.END for event in events)
    assert mock_execute.await_count == 2


@pytest.mark.asyncio
async def test_search_records_includes_object_type_when_results_are_unambiguous():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "searchSynclyAccounts": {
                    "data": [
                        {
                            "accountId": "acct-nvidia",
                            "accountName": "NVIDIA",
                            "website": "nvidia.com",
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 10, "total": 1},
                }
            },
            {
                "searchSynclyContacts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 10, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await search_records(query="nvidia", objects=["accounts", "contacts"], limit=10)

    assert result["object_type"] == "accounts"
    assert result["object_types"] == ["accounts", "contacts"]
    assert result["counts_by_object"] == {"accounts": 1}


@pytest.mark.asyncio
async def test_search_records_omits_object_type_for_mixed_results():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "searchSynclyAccounts": {
                    "data": [
                        {
                            "accountId": "acct-adams",
                            "accountName": "Adams Group",
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 10, "total": 1},
                }
            },
            {
                "searchSynclyOpportunities": {
                    "data": [
                        {
                            "opportunityId": "opp-adams",
                            "name": "Adams Renewal",
                            "accountId": "acct-adams",
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 10, "total": 1},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await search_records(query="adams", objects=["accounts", "opportunities"], limit=10)

    assert "object_type" not in result
    assert result["object_types"] == ["accounts", "opportunities"]
    assert result["counts_by_object"] == {"accounts": 1, "opportunities": 1}


@pytest.mark.asyncio
async def test_search_records_balances_mixed_object_results_before_truncating():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "searchSynclyAccounts": {
                    "data": [{"accountId": f"acct-{index}", "accountName": f"Acme {index}"} for index in range(1, 6)],
                    "pagination": {"offset": 0, "limit": 3, "total": 5},
                }
            },
            {
                "searchSynclyContacts": {
                    "data": [{"contactId": "contact-1", "firstName": "Ada", "lastName": "Acme"}],
                    "pagination": {"offset": 0, "limit": 3, "total": 1},
                }
            },
            {
                "searchSynclyOpportunities": {
                    "data": [{"opportunityId": "opp-1", "name": "Acme Renewal"}],
                    "pagination": {"offset": 0, "limit": 3, "total": 1},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await search_records(
            query="acme",
            objects=["accounts", "contacts", "opportunities"],
            limit=3,
        )

    assert [record["object_type"] for record in result["records"]] == [
        "accounts",
        "contacts",
        "opportunities",
    ]
    assert result["counts_by_object"] == {"accounts": 1, "contacts": 1, "opportunities": 1}
    assert result["totals_by_object"] == {"accounts": 5, "contacts": 1, "opportunities": 1}


@pytest.mark.asyncio
async def test_metadata_cache_reuses_metadata_within_request():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "industry",
                        "label": "Industry",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [
                    {
                        "name": "accountName",
                        "label": "Account Name",
                        "type": "text",
                    }
                ],
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await get_record_fields(object_type="accounts", field_names=None)
        result = await list_records(
            object_type="accounts",
            field_filters=[{"field": "industry", "operator": "is", "value": "Healthcare"}],
            sort_field="accountName",
            limit=25,
            offset=0,
        )

    assert result["records"] == []
    assert mock_execute.await_count == 2
    assert mock_execute.await_args_list[1].args[0] == "SearchSynclyAccounts"


@pytest.mark.asyncio
async def test_metadata_cache_singleflights_parallel_list_records_loads():
    calls: list[str] = []

    async def fake_execute(operation_name: str, *_args, **_kwargs):
        calls.append(operation_name)
        if operation_name == "GetRecordFields":
            await asyncio.sleep(0)
            return {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [],
            }
        if operation_name == "SearchSynclyAccounts":
            return {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    mock_execute = AsyncMock(side_effect=fake_execute)

    with patch_graphql(mock_execute):
        ensure_request_cache()
        await asyncio.gather(
            list_records(object_type="accounts", sort_field="updated_at", sort_order="desc"),
            list_records(
                object_type="accounts",
                field_filters=[{"field": "healthFlag", "operator": "in", "value": ["At Risk", "Red"]}],
            ),
        )

    assert calls.count("GetRecordFields") == 1
    assert calls.count("SearchSynclyAccounts") == 2


@pytest.mark.asyncio
async def test_list_records_passes_rep_ids_and_translated_filters():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "health_score",
                        "label": "Health Score",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [
                    {
                        "name": "accountName",
                        "label": "Account Name",
                        "type": "text",
                    },
                    {
                        "name": "renewalDate",
                        "label": "Renewal Date",
                        "type": "date",
                    },
                ],
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await list_records(
            object_type="accounts",
            query="Acme",
            rep_ids=["self"],
            field_filters=[
                {"field": "renewalDate", "operator": "gte", "value": "2026-01-01"},
                {
                    "field": "health_score",
                    "field_kind": "custom",
                    "operator": "eq",
                    "value": "green",
                },
            ],
            sort_field="accountName",
            limit=25,
            offset=0,
        )

    assert result["object_type"] == "accounts"
    assert result["records"] == []
    assert result["count"] == 0
    assert result["total"] == 0
    assert result["has_more"] is False
    assert "hasMore" not in result

    variables = mock_execute.await_args_list[1].args[2]
    assert variables["input"]["query"] == "Acme"
    assert variables["input"]["repIds"] == ["self"]
    assert variables["input"]["filters"] == [
        {"range": {"renewalDate": {"gte": "2026-01-01"}}},
        {"term": {"customFields.health_score.value.keyword": "green"}},
    ]
    assert variables["input"]["sorting"] == {
        "field": "accountName.keyword",
        "order": "asc",
    }


@pytest.mark.asyncio
async def test_list_records_uses_between_value2_for_date_range_in_one_call():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [
                    {
                        "name": "renewalDate",
                        "label": "Renewal Date",
                        "type": "date",
                    }
                ],
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await list_records(
            object_type="accounts",
            field_filters=[
                {
                    "field": "renewalDate",
                    "operator": "between",
                    "value": "2026-01-01",
                    "value2": "2026-03-31",
                }
            ],
        )

    variables = mock_execute.await_args_list[1].args[2]
    assert mock_execute.await_count == 2
    assert variables["input"]["filters"] == [{"range": {"renewalDate": {"gte": "2026-01-01", "lte": "2026-03-31"}}}]


@pytest.mark.asyncio
async def test_list_records_rejects_empty_eq_list_with_operator_specific_message():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "17",
                    "name": "industry",
                    "label": "Industry",
                    "type": "text",
                    "readonly": False,
                    "systemLocked": False,
                    "metadata": {},
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="eq/is filters"):
        await list_records(
            object_type="accounts",
            field_filters=[{"field": "industry", "operator": "eq", "value": []}],
        )

    assert mock_execute.await_count == 1


@pytest.mark.parametrize(
    "field_filter, message",
    [
        ({"field": "industry", "comparison": "eq", "value": "Healthcare"}, "Unsupported field filter key"),
        ({"field": "industry", "operator": "equals", "value": "Healthcare"}, "Unsupported filter operator"),
        (
            {"field": "industry", "operator": "eq", "value": "Healthcare", "second_value": "Enterprise"},
            "Unsupported field filter key",
        ),
    ],
)
@pytest.mark.asyncio
async def test_list_records_rejects_non_canonical_filter_shapes(field_filter, message):
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "industry",
                        "label": "Industry",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"searchSynclyAccounts": {"data": [], "pagination": {"offset": 0, "limit": 25, "total": 0}}},
        ]
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match=message):
        await list_records(object_type="accounts", field_filters=[field_filter])

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_list_records_unsupported_operator_error_lists_valid_operators():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await list_records(object_type="accounts", field_filters=[{"field": "industry", "operator": "like"}])

    message = str(exc_info.value)
    assert "Unsupported filter operator: like" in message
    assert f"Valid operators: {', '.join(sorted(FIELD_FILTER_OPERATORS))}" in message
    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_list_records_routes_category_metric_fields_to_metrics_paths():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "99",
                        "name": "activeAgenticDeployments",
                        "label": "Active Agentic Deployments",
                        "type": "number",
                        "category": "metric",
                        "readonly": True,
                        "systemLocked": False,
                        "aggregateChildren": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [
                    {
                        "name": "accountName",
                        "label": "Account Name",
                        "type": "text",
                    }
                ],
            },
            {
                "searchSynclyAccounts": {
                    "data": [
                        {
                            "accountId": "acct-1",
                            "accountName": "Acme",
                            "metrics": {
                                "activeAgenticDeployments": {
                                    "value": 3,
                                }
                            },
                            "metricsAggregated": {
                                "activeAgenticDeployments": {
                                    "value": 3,
                                }
                            },
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 10, "total": 1},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await list_records(
            object_type="accounts",
            field_filters=[{"field": {"id": "99"}, "operator": "gt", "value": 0}],
            sort_field="activeAgenticDeployments",
            sort_field_kind="metric",
            sort_order="desc",
            limit=10,
            offset=0,
        )

    variables = mock_execute.await_args_list[1].args[2]
    assert variables["input"]["filters"] == [
        {"range": {"metrics.activeAgenticDeployments.value": {"gt": 0}}},
    ]
    assert variables["input"]["sorting"] == {
        "field": "metrics.activeAgenticDeployments.value",
        "order": "desc",
    }
    assert result["records"][0]["metrics"]["activeAgenticDeployments"]["value"] == 3
    assert result["records"][0]["metrics_aggregated"]["activeAgenticDeployments"]["value"] == 3


@pytest.mark.asyncio
async def test_list_records_uses_type_aware_custom_sort_paths():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "100",
                        "name": "ordersSalesSum30d",
                        "label": "Order Sales 30d",
                        "type": "number",
                        "category": "metric",
                        "readonly": True,
                        "systemLocked": False,
                        "aggregateChildren": True,
                        "metadata": {},
                    },
                    {
                        "id": "101",
                        "name": "industry",
                        "label": "Industry",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    },
                    {
                        "id": "102",
                        "name": "deployment_count",
                        "label": "Deployment Count",
                        "type": "number",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    },
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await get_record_fields(object_type="accounts", field_names=None)
        await list_records(
            object_type="accounts",
            field_filters=[{"field": "ordersSalesSum30d", "operator": "gte", "value": 1}],
            sort_field="ordersSalesSum30d",
            sort_order="desc",
        )
        await list_records(
            object_type="accounts",
            sort_field="industry",
            sort_field_kind="custom",
            sort_order="asc",
        )
        await list_records(
            object_type="accounts",
            sort_field="deployment_count",
            sort_field_kind="custom",
            sort_order="desc",
        )

    aggregate_variables = mock_execute.await_args_list[1].args[2]
    assert aggregate_variables["input"]["filters"] == [
        {"range": {"metricsAggregated.ordersSalesSum30d.value": {"gte": 1}}},
    ]
    assert aggregate_variables["input"]["sorting"] == {
        "field": "metricsAggregated.ordersSalesSum30d.value",
        "fallbackField": "metrics.ordersSalesSum30d.value",
        "order": "desc",
    }

    custom_sort_variables = mock_execute.await_args_list[2].args[2]
    assert custom_sort_variables["input"]["sorting"] == {
        "field": "customFields.industry.value.keyword",
        "order": "asc",
    }

    numeric_custom_sort_variables = mock_execute.await_args_list[3].args[2]
    assert numeric_custom_sort_variables["input"]["sorting"] == {
        "field": "customFields.deployment_count.value",
        "order": "desc",
    }


@pytest.mark.asyncio
async def test_list_records_uses_builtin_search_paths_and_opportunity_name_alias():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [
                    {
                        "name": "opportunityName",
                        "label": "Opportunity Name",
                        "type": "text",
                        "mysqlColumnName": "name",
                        "snowflakeColumnName": "opportunity_name",
                    }
                ],
            },
            {
                "searchSynclyOpportunities": {
                    "data": [
                        {
                            "opportunityId": "opp-1",
                            "name": "Acme Renewal",
                            "accountId": "acct-1",
                            "accountName": "Acme",
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 25, "total": 1},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await list_records(
            object_type="opportunities",
            field_filters=[{"field": "opportunityName", "operator": "contains", "value": "renewal"}],
            sort_field="name",
            sort_order="desc",
        )

    variables = mock_execute.await_args_list[1].args[2]
    assert variables["input"]["filters"] == [
        {"wildcard": {"name": {"value": "*renewal*", "case_insensitive": True}}},
    ]
    assert variables["input"]["sorting"] == {
        "field": "name.keyword",
        "order": "desc",
    }
    assert result["records"][0]["display_name"] == "Acme Renewal"
    assert result["records"][0]["account_name"] == "Acme"


@pytest.mark.asyncio
async def test_list_records_resolves_common_account_sort_aliases():
    empty_page = {
        "searchSynclyAccounts": {
            "data": [],
            "pagination": {"offset": 0, "limit": 25, "total": 0},
        }
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"getFieldMappings": [], "getSynclyObjectDefinition": []},
            empty_page,
            empty_page,
            empty_page,
            empty_page,
        ]
    )

    with patch_graphql(mock_execute):
        await list_records(object_type="accounts", sort_field="name", sort_order="desc")
        await list_records(object_type="accounts", sort_field="updated_at", sort_order="asc")
        await list_records(object_type="accounts", sort_field="CreatedDate", sort_order="desc")
        await list_records(object_type="accounts", sort_field="LastModifiedDate", sort_order="asc")

    name_variables = mock_execute.await_args_list[1].args[2]
    updated_at_variables = mock_execute.await_args_list[2].args[2]
    created_date_variables = mock_execute.await_args_list[3].args[2]
    last_modified_variables = mock_execute.await_args_list[4].args[2]
    assert name_variables["input"]["sorting"] == {
        "field": "accountName.keyword",
        "order": "desc",
    }
    assert updated_at_variables["input"]["sorting"] == {
        "field": "updatedAt",
        "order": "asc",
    }
    assert created_date_variables["input"]["sorting"] == {
        "field": "createdAt",
        "order": "desc",
    }
    assert last_modified_variables["input"]["sorting"] == {
        "field": "updatedAt",
        "order": "asc",
    }


@pytest.mark.asyncio
async def test_list_records_uses_builtin_keyword_paths_for_exact_text_filters():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [
                    {
                        "name": "accountName",
                        "label": "Account Name",
                        "type": "text",
                        "mysqlColumnName": "accountName",
                        "snowflakeColumnName": "account_name",
                    },
                    {
                        "name": "website",
                        "label": "Website",
                        "type": "text",
                        "mysqlColumnName": "website",
                        "snowflakeColumnName": "website",
                    },
                ],
            },
            {
                "searchSynclyAccounts": {
                    "data": [],
                    "pagination": {"offset": 0, "limit": 25, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await list_records(
            object_type="accounts",
            field_filters=[
                {"field": "accountName", "operator": "is", "value": "Acme"},
                {"field": "website", "operator": "is", "value": "acme.example"},
            ],
            sort_field="website",
        )

    variables = mock_execute.await_args_list[1].args[2]
    assert variables["input"]["filters"] == [
        {"term": {"accountName.keyword": "Acme"}},
        {"term": {"website": "acme.example"}},
    ]
    assert variables["input"]["sorting"] == {"field": "website", "order": "asc"}


@pytest.mark.asyncio
async def test_list_records_rejects_case_repaired_filter_and_sort_enums_before_search():
    metadata_response = {"getFieldMappings": [], "getSynclyObjectDefinition": []}

    field_kind_execute = AsyncMock(return_value=metadata_response)
    with patch_graphql(field_kind_execute), pytest.raises(ToolError, match="field_kind must be one of"):
        await list_records(
            object_type="accounts",
            field_filters=[{"field": "industry", "field_kind": "Builtin", "operator": "eq", "value": "Healthcare"}],
        )

    field_kind_execute.assert_awaited_once()

    sort_order_execute = AsyncMock(return_value=metadata_response)
    with patch_graphql(sort_order_execute), pytest.raises(ToolError, match="sort_order must be 'asc' or 'desc'"):
        await list_records(object_type="accounts", sort_field="industry", sort_order="DESC")

    sort_order_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_metric_drilldown_resolves_field_id_before_querying():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "42",
                        "name": "meetings_last_30d",
                        "label": "Meetings Last 30d",
                        "readonly": True,
                        "systemLocked": True,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "metricDrilldown": {
                    "config": {
                        "uuid": "cfg-1",
                        "fieldId": 42,
                        "sourceDataType": "meetings",
                        "targetEntityType": "accounts",
                        "queryEngine": "es",
                        "timeField": "startDateTime",
                        "lookbackDays": 30,
                        "aggregationMethod": "count",
                        "filters": None,
                        "sidebarType": "meetings",
                        "lastSyncedAt": None,
                    },
                    "meetings": [{"uuid": "meeting-1", "name": "Acme QBR"}],
                    "emailThreads": None,
                    "total": 1,
                    "pagination": {
                        "total": 1,
                        "offset": 0,
                        "limit": 20,
                        "hasMore": False,
                    },
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await record_metric_drilldown(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="42",
        )

    assert result["field"] == {
        "id": "42",
        "name": "meetings_last_30d",
        "label": "Meetings Last 30d",
    }
    assert result["meetings"] == [{"uuid": "meeting-1", "name": "Acme QBR"}]
    assert result["total"] == 1

    drilldown_variables = mock_execute.await_args_list[1].args[2]
    assert drilldown_variables["input"]["fieldId"] == 42
    assert drilldown_variables["input"]["entityId"] == "001xx000003DHP0"
    assert drilldown_variables["input"]["entityType"] == "accounts"


@pytest.mark.asyncio
async def test_record_metric_drilldown_accepts_category_metric_and_passes_aggregate_children():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "100",
                        "name": "ordersSalesSum30d",
                        "label": "Order Sales 30d",
                        "type": "number",
                        "category": "metric",
                        "readonly": True,
                        "systemLocked": False,
                        "aggregateChildren": True,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "metricDrilldown": {
                    "config": {
                        "uuid": "cfg-1",
                        "fieldId": 100,
                        "sourceDataType": "meetings",
                        "targetEntityType": "accounts",
                        "queryEngine": "es",
                        "timeField": "startDateTime",
                        "lookbackDays": 30,
                        "aggregationMethod": "sum",
                        "filters": None,
                        "sidebarType": "meetings",
                        "lastSyncedAt": None,
                        "aggregateChildren": True,
                    },
                    "meetings": [],
                    "emailThreads": None,
                    "total": 0,
                    "pagination": {
                        "total": 0,
                        "offset": 0,
                        "limit": 20,
                        "hasMore": False,
                    },
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await record_metric_drilldown(
            object_type="accounts",
            record_id="acct-parent",
            field_id="100",
        )

    assert result["field"]["name"] == "ordersSalesSum30d"
    drilldown_variables = mock_execute.await_args_list[1].args[2]
    assert drilldown_variables["input"] == {
        "fieldId": 100,
        "entityId": "acct-parent",
        "entityType": "accounts",
        "limit": 20,
        "offset": 0,
        "aggregateChildren": True,
    }


@pytest.mark.asyncio
async def test_update_record_field_resolves_field_id_and_calls_upsert():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_status",
                        "label": "Renewal Status",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "aggregateChildren": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="17",
            value="At Risk",
        )

    assert result["success"] is True
    assert result["field"]["id"] == "17"
    assert result["value"] == "At Risk"
    assert result["writeback"] == {
        "status": "completed",
        "target_crms": [],
        "ids": [],
    }

    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"] == {
        "fieldUuid": "17",
        "objectType": "accounts",
        "objectUuid": "001xx000003DHP0",
        "value": "At Risk",
    }


@pytest.mark.asyncio
async def test_update_record_field_allows_mapped_builtin_and_canonicalizes_picklist_label():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "48",
                        "name": "healthFlag",
                        "label": "Health Flag",
                        "type": "picklist",
                        "readonly": False,
                        "systemLocked": True,
                        "crmApiFieldName": "Rating",
                        "sourceFieldPath": "Rating",
                        "metadata": {
                            "options": [
                                {"value": "green", "label": "Green"},
                                {"value": "yellow", "label": "Yellow"},
                            ]
                        },
                    }
                ],
                "getSynclyObjectDefinition": [
                    {
                        "name": "healthFlag",
                        "label": "Health Flag",
                        "type": "text",
                        "mysqlColumnName": "healthFlag",
                        "snowflakeColumnName": "health_flag",
                    }
                ],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="48",
            value="Green",
        )

    assert result["value"] == "green"
    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"]["fieldUuid"] == "48"
    assert mutation_variables["input"]["value"] == "green"


@pytest.mark.asyncio
async def test_update_record_field_rejects_field_id_that_is_a_field_name():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "48",
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": "text",
                    "readonly": False,
                    "systemLocked": True,
                    "metadata": {},
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="No field mapping found for field_id `healthFlag`",
        ),
    ):
        await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="healthFlag",
            value="green",
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_update_record_field_enforces_readonly_metadata():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "17",
                    "name": "renewal_status",
                    "label": "Renewal Status",
                    "type": "text",
                    "readonly": True,
                    "systemLocked": False,
                    "metadata": {},
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="readonly"):
        await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="17",
            value="At Risk",
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_update_record_field_supports_explicit_clear_with_none():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_status",
                        "label": "Renewal Status",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload(crm_writeback_success=None)},
        ]
    )

    with patch_graphql(mock_execute):
        result = await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="17",
            value=None,
        )

    assert result["value"] is None
    assert result["writeback"] == {"status": "skipped", "target_crms": [], "ids": []}
    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"]["value"] is None


@pytest.mark.asyncio
async def test_update_record_field_rejects_failed_connected_crm_writeback():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_status",
                        "label": "Renewal Status",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=False,
                    crm_writeback_error="Salesforce rejected the value",
                    crm_writeback_partial=False,
                )
            },
        ]
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(ToolError, match="Salesforce rejected the value"),
    ):
        await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="17",
            value="At Risk",
        )

    assert mock_execute.await_count == 2


@pytest.mark.asyncio
async def test_update_record_field_rejects_malformed_writeback_contract():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_status",
                        "label": "Renewal Status",
                        "type": "text",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=False,
                    crm_writeback_error=" Salesforce rejected the value ",
                    crm_writeback_partial=False,
                )
            },
        ]
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="upsertFieldObjectValue returned an invalid response",
        ),
    ):
        await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_id="17",
            value="At Risk",
        )


@pytest.mark.asyncio
async def test_create_record_coerces_fields_and_calls_generic_mutation():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [
                    {"name": "accountName", "label": "Account Name", "type": "text"},
                    {"name": "renewalDate", "label": "Renewal Date", "type": "date"},
                ],
            },
            {"createRecord": record_lifecycle_payload(record={"id": "acct-1", "accountName": "Acme"})},
        ]
    )

    with patch_graphql(mock_execute):
        result = await create_record(
            object_type="accounts",
            fields={"accountName": "Acme", "renewalDate": "2027-09-01"},
            runtime=record_runtime(),
        )

    assert result["success"] is True
    assert result["record_id"] == "acct-1"
    assert result["writeback"] == {
        "ids": [],
        "status": "completed",
        "target_crms": ["salesforce"],
        "error": None,
    }
    assert mock_execute.await_args_list[1].args[0] == "CreateRecord"
    create_input = mock_execute.await_args_list[1].args[2]["input"]
    UUID(create_input["requestKey"])
    assert create_input == {
        "requestKey": create_input["requestKey"],
        "objectType": "accounts",
        "fields": {"accountName": "Acme", "renewalDate": "2027-09-01"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_field_name", ["description", "source_notes"])
async def test_create_record_rejects_unknown_account_write_field_before_mutation(unknown_field_name):
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {"id": "field-account-type", "name": "account_type", "label": "Account Type", "type": "text"},
                {"id": "field-buyer-account", "name": "buyer_account", "label": "Buyer Account", "type": "boolean"},
            ],
            "getSynclyObjectDefinition": [
                {"name": "accountName", "label": "Account Name", "type": "text"},
                {"name": "website", "label": "Website", "type": "text"},
            ],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(ToolError, match=rf"`{unknown_field_name}` is not a canonical field on accounts"),
    ):
        await create_record(
            object_type="accounts",
            fields={
                "accountName": "Accountally",
                "website": "accountally.com",
                "account_type": "Prospect",
                unknown_field_name: "AI-enabled bookkeeping firm.",
                "buyer_account": False,
            },
            runtime=record_runtime(),
        )

    assert mock_execute.await_count == 1
    assert mock_execute.await_args.args[0] == "GetRecordFields"


@pytest.mark.asyncio
async def test_create_record_rejects_ambiguous_field_name_before_mutation():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {"id": "17", "name": "website", "label": "Website", "type": "text"},
                {"id": "18", "name": "website", "label": "Partner website", "type": "text"},
            ],
            "getSynclyObjectDefinition": [
                {"name": "website", "label": "Website", "type": "text"},
            ],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="`website` matches multiple field IDs",
        ),
    ):
        await create_record(
            object_type="accounts",
            fields={"website": "https://example.com"},
            runtime=record_runtime(),
        )

    assert mock_execute.await_count == 1
    assert mock_execute.await_args.args[2] == {
        "targetTableName": "accounts",
        "objectType": "accounts",
        "fieldNames": ["website"],
        "fieldIds": None,
    }


@pytest.mark.asyncio
async def test_create_record_uses_an_exact_field_id_when_names_overlap():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {"id": "17", "name": "website", "label": "Website", "type": "text"},
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "createRecord": record_lifecycle_payload(
                    record={"uuid": "acct-1", "customFields": {"17": ["https://example.com"]}}
                )
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await create_record(
            object_type="accounts",
            fields={"17": "https://example.com"},
            runtime=record_runtime(),
        )

    assert result["success"] is True
    assert mock_execute.await_args_list[0].args[2] == {
        "targetTableName": "accounts",
        "objectType": "accounts",
        "fieldNames": None,
        "fieldIds": ["17"],
    }
    assert mock_execute.await_args_list[1].args[2]["input"]["fields"] == {"17": "https://example.com"}


@pytest.mark.asyncio
async def test_delete_record_result_omits_record_payload():
    mock_execute = AsyncMock(return_value={"deleteRecord": record_lifecycle_payload(record=None)})

    with patch_graphql(mock_execute):
        result = await delete_record(object_type="accounts", record_id="acct-1")

    assert result == {
        "success": True,
        "syncly_persisted": True,
        "outcome_unknown": False,
        "object_type": "accounts",
        "record_id": "acct-1",
        "writeback": {
            "ids": [],
            "status": "completed",
            "target_crms": ["salesforce"],
            "error": None,
        },
        "search_index_success": True,
        "crm_writeback_partial": None,
    }


@pytest.mark.asyncio
async def test_update_record_rejects_unknown_and_bad_fields_before_graphql_mutation():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [
                {"name": "renewalDate", "label": "Renewal Date", "type": "date"},
            ],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await update_record(
            object_type="accounts",
            record_id="acct-1",
            fields={"missing": "x", "renewalDate": "soon"},
        )

    message = str(exc_info.value)
    assert "`missing` is not a canonical field on accounts" in message
    assert "`renewalDate`: Value for `renewalDate` must be YYYY-MM-DD" in message
    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_update_record_coerces_multi_picklist_values_from_reviewed_artifacts():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_tags",
                        "label": "Renewal Tags",
                        "type": "multi_picklist",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {
                            "options": [
                                {"value": "expansion", "label": "Expansion"},
                                {"value": "renewal", "label": "Renewal"},
                            ]
                        },
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload(crm_writeback_success=None)},
        ]
    )

    with patch_graphql(mock_execute):
        result = await update_record(
            object_type="accounts",
            record_id="acct-1",
            fields={"renewal_tags": ["expansion", "renewal"]},
        )

    assert result["success"] is True
    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"] == {
        "fieldUuid": "renewal_tags",
        "objectType": "accounts",
        "objectUuid": "acct-1",
        "value": '["expansion","renewal"]',
    }


@pytest.mark.asyncio
async def test_update_record_preserves_a_confirmed_syncly_write_with_crm_issues():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [{"id": "17", "name": "website", "label": "Website", "type": "text"}],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=False,
                    crm_writeback_error="Salesforce rejected the value",
                    crm_writeback_partial=False,
                )
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await update_record(
            object_type="accounts",
            record_id="acct-1",
            fields={"website": "https://example.com"},
        )

    assert result["success"] is False
    assert result["syncly_persisted"] is True
    assert result["outcome_unknown"] is False
    assert result["search_index_success"] is True
    assert result["crm_writeback_partial"] is False
    assert result["writeback"] == {
        "status": "failed",
        "target_crms": [],
        "ids": [],
        "error": "Salesforce rejected the value",
    }


def test_record_value_coercion_distinguishes_single_and_multi_picklists():
    options = [
        {"value": "expansion", "label": "Expansion"},
        {"value": "renewal", "label": "Renewal"},
    ]

    assert (
        _coerce_update_value(
            "Expansion",
            {"name": "renewal_status", "type": "array", "field_options": options},
            tool_name="update_record",
        )
        == "expansion"
    )
    assert (
        _coerce_update_value(
            ["Expansion", "renewal"],
            {"name": "renewal_tags", "type": "multi_picklist", "field_options": options},
            tool_name="update_record",
        )
        == '["expansion","renewal"]'
    )


@pytest.mark.asyncio
async def test_create_record_field_payload_error_uses_plain_tool_error_message():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for invalid field names"))

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await create_record(
            object_type="contacts",
            fields={" firstName ": "Codex"},
            runtime=record_runtime(),
        )

    assert "field name cannot contain surrounding whitespace" in exc_info.value.message
    assert "ToolError(" not in exc_info.value.message
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_write_tools_reject_padded_structured_ids_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for padded IDs"))

    with patch_graphql(mock_execute):
        with pytest.raises(ToolError, match="record_id cannot contain surrounding whitespace"):
            await update_record_field(
                object_type="accounts",
                record_id=" acct-1 ",
                field_id="field-1",
                value="Enterprise",
            )

        with pytest.raises(ToolError, match="account_id cannot contain surrounding whitespace"):
            await update_account_owner(account_id=" acct-1 ", owner_user_id="user-1")

        with pytest.raises(ToolError, match="owner_user_id cannot contain surrounding whitespace"):
            await update_account_owner(account_id="acct-1", owner_user_id=" user-1 ")

        with pytest.raises(ToolError, match="contact_id cannot contain surrounding whitespace"):
            await update_contact_account(contact_id=" contact-1 ", account_id="acct-1")

        with pytest.raises(ToolError, match="account_id cannot contain surrounding whitespace"):
            await update_contact_account(contact_id="contact-1", account_id=" acct-1 ")

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_generic_record_tools_reject_padded_ids_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for padded generic record inputs"))

    with patch_graphql(mock_execute):
        with pytest.raises(ToolError, match="record_id cannot contain surrounding whitespace"):
            await update_record(object_type="accounts", record_id=" acct-1 ", fields={"accountName": "Acme"})

        with pytest.raises(ToolError, match="record_id cannot contain surrounding whitespace"):
            await delete_record(object_type="accounts", record_id=" acct-1 ")

    mock_execute.assert_not_awaited()


def _reviewed_batch_update(
    record_id: str,
    fields: dict[str, object],
    *,
    record_name: str | None = None,
    field_ids: dict[str, str] | None = None,
    field_types: dict[str, str] | None = None,
) -> dict[str, object]:
    default_ids = {
        "stageName": "field-stage",
        "closeDate": "field-date",
        "accountName": "field-account-name",
    }
    default_types = {
        "closeDate": "date",
        "qualified": "boolean",
    }
    return {
        "record_id": record_id,
        "record_name": record_name or f"Reviewed {record_id}",
        "fields": fields,
        "field_ids": field_ids
        or {field_name: default_ids.get(field_name, f"field-{field_name}") for field_name in fields},
        "field_types": field_types or {field_name: default_types.get(field_name, "text") for field_name in fields},
    }


@pytest.mark.asyncio
async def test_batch_update_records_rejects_local_validation_failures_before_mutation():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [{"name": "stageName", "label": "Stage", "type": "text"}],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update(" opp-2 ", {"stageName": "Closed Won"}),
                _reviewed_batch_update("opp-3", {"stageName": "Closed Lost"}),
            ],
        )

    assert (
        "updates[1]: Value error, batch update metadata must not contain surrounding whitespace"
        in exc_info.value.message
    )
    assert "ToolError(" not in exc_info.value.message
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_update_records_rejects_more_than_200_field_writes_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for oversized batches"))
    updates = [
        {
            "record_id": f"acct-{record_index}",
            "record_name": f"Account {record_index}",
            "fields": {f"field_{record_index}_{field_index}": field_index for field_index in range(field_count)},
            "field_ids": {
                f"field_{record_index}_{field_index}": f"mapping-{record_index}-{field_index}"
                for field_index in range(field_count)
            },
            "field_types": {f"field_{record_index}_{field_index}": "number" for field_index in range(field_count)},
        }
        for record_index, field_count in enumerate((100, 101))
    ]

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="more than 200 total field writes"):
        await batch_update_records(object_type="accounts", updates=updates)

    mock_execute.assert_not_awaited()
    assert batch_update_records.timeout == 900


@pytest.mark.asyncio
async def test_batch_update_records_rejects_builtin_fields_without_writeback_mapping():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [{"name": "accountName", "label": "Account Name", "type": "text"}],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_update_records(
            object_type="accounts",
            updates=[
                _reviewed_batch_update("acct-1", {"accountName": "Acme"}, record_name="Acme"),
                _reviewed_batch_update("acct-2", {"accountName": "Beta"}, record_name="Beta"),
            ],
        )

    assert "no field mapping is available" in exc_info.value.message
    assert mock_execute.await_count == 1
    assert mock_execute.await_args.args[0] == "GetRecordFields"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_mappings",
    [
        [{"id": "field-stage", "name": " stageName ", "label": "Stage", "type": "text"}],
        [
            {"id": "field-stage", "name": "stageName", "label": "Stage", "type": "text"},
            {"id": "field-stage", "name": "stageName", "label": "Stage", "type": "text"},
        ],
        ["not-an-object"],
    ],
)
async def test_batch_update_records_rejects_malformed_mapping_contract_before_writes(field_mappings):
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": field_mappings,
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError):
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("object_type", "invalid_record", "valid_record", "field_names"),
    [
        (
            "contacts",
            {"FirstName": "Codex", "LastName": "Visual Proof", "Email": "codex@example.com"},
            {"firstName": "Ada", "lastName": "Lovelace", "email": "ada@example.com"},
            ["firstName", "lastName", "email"],
        ),
        (
            "accounts",
            {"Name": "Xplor Pharmaceuticals"},
            {"accountName": "Acme"},
            ["accountName"],
        ),
    ],
)
async def test_batch_create_records_rejects_provider_field_names_without_nested_errors(
    object_type, invalid_record, valid_record, field_names
):
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [
                {"name": field_name, "label": field_name, "type": "text"} for field_name in field_names
            ],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_create_records(
            object_type=object_type,
            records=[invalid_record, valid_record],
            runtime=record_runtime(),
        )

    assert "items[0]: Invalid record fields" in exc_info.value.message
    assert "is not a canonical field" in exc_info.value.message
    assert "call get_record_fields" in exc_info.value.message
    assert "ToolError(" not in exc_info.value.message
    assert mock_execute.await_count == 1
    assert mock_execute.await_args.args[0] == "GetRecordFields"


@pytest.mark.asyncio
async def test_batch_create_records_rejects_single_item_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for a single-item batch"))

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_create_records(
            object_type="accounts",
            records=[{"accountName": "Acme"}],
            runtime=record_runtime(),
        )

    assert "must include at least two items" in exc_info.value.message
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_create_records_sends_idempotency_keys_and_preserves_partial_results():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [{"name": "accountName", "label": "Account Name", "type": "text"}],
            },
            {
                "batchCreateRecords": {
                    "results": [
                        {
                            "index": 0,
                            "ok": True,
                            "id": "account-1",
                            "error": None,
                            "synclyPersisted": True,
                            "crmWritebackSuccess": True,
                            "crmWritebackPartial": None,
                            "outcomeUnknown": False,
                            "esIndexSuccess": True,
                        },
                        {
                            "index": 1,
                            "ok": False,
                            "id": "account-2",
                            "error": "Salesforce rejected the record",
                            "synclyPersisted": True,
                            "crmWritebackSuccess": False,
                            "crmWritebackPartial": False,
                            "outcomeUnknown": False,
                            "esIndexSuccess": True,
                        },
                    ],
                    "succeeded": 1,
                    "failed": 1,
                    "outcomeUnknown": 0,
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_create_records(
            object_type="accounts",
            records=[{"accountName": "One"}, {"accountName": "Two"}],
            runtime=record_runtime("batch-create-call"),
        )

    request_records = mock_execute.await_args_list[1].args[2]["input"]["records"]
    request_keys = [record["requestKey"] for record in request_records]
    assert len(set(request_keys)) == 2
    for request_key in request_keys:
        UUID(request_key)
    assert [record["fields"] for record in request_records] == [
        {"accountName": "One"},
        {"accountName": "Two"},
    ]
    assert result["success"] is False
    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 1,
        "failed": 0,
        "outcome_unknown": 0,
    }
    partial_result = result["results"][1]
    assert partial_result["syncly_persisted"] is True
    assert partial_result["fields"] == {"accountName": "Two"}
    assert partial_result["crm_writeback_partial"] is False


@pytest.mark.asyncio
async def test_batch_delete_records_validation_error_uses_plain_message():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for invalid record IDs"))

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_delete_records(object_type="contacts", record_ids=["contact-1", " contact-2 "])

    assert "record_ids[1]: record_ids[] cannot contain surrounding whitespace" in exc_info.value.message
    assert "ToolError(" not in exc_info.value.message
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_delete_records_preserves_server_lifecycle_outcomes():
    mock_execute = AsyncMock(
        return_value={
            "batchDeleteRecords": {
                "results": [
                    {
                        "index": 0,
                        "ok": True,
                        "id": "contact-1",
                        "error": None,
                        "synclyPersisted": True,
                        "crmWritebackSuccess": True,
                        "crmWritebackPartial": None,
                        "outcomeUnknown": False,
                        "esIndexSuccess": True,
                    },
                    {
                        "index": 1,
                        "ok": False,
                        "id": "contact-2",
                        "error": "HubSpot delete timed out",
                        "synclyPersisted": None,
                        "crmWritebackSuccess": None,
                        "crmWritebackPartial": None,
                        "outcomeUnknown": True,
                        "esIndexSuccess": True,
                    },
                ],
                "succeeded": 1,
                "failed": 0,
                "outcomeUnknown": 1,
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await batch_delete_records(
            object_type="contacts",
            record_ids=["contact-1", "contact-2"],
        )

    assert result["success"] is False
    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 1,
    }
    assert result["results"][1]["outcome_unknown"] is True
    assert result["results"][1]["syncly_persisted"] is None


@pytest.mark.asyncio
async def test_batch_update_records_uses_mapped_field_upserts_for_each_record():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}, record_name="Northstar"),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}, record_name="Acme"),
            ],
        )

    assert result["success"] is True
    assert result["summary"] == {
        "requested": 2,
        "succeeded": 2,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert [row["id"] for row in result["results"]] == ["opp-1", "opp-2"]
    assert [row["name"] for row in result["results"]] == ["Northstar", "Acme"]
    mutation_calls = [call for call in mock_execute.await_args_list if call.args[0] == "UpsertFieldObjectValue"]
    assert len(mutation_calls) == 2
    assert {call.args[2]["input"]["objectUuid"] for call in mutation_calls} == {"opp-1", "opp-2"}
    assert all(call.args[2]["input"]["fieldUuid"] == "field-stage" for call in mutation_calls)


@pytest.mark.asyncio
async def test_batch_update_records_uses_reviewed_id_when_field_names_overlap():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {"id": "193", "name": "website", "label": "Website", "type": "text"},
                    {"id": "294", "name": "website", "label": "Website", "type": "text"},
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    updates = [
        _reviewed_batch_update(
            "acct-1",
            {"website": "https://a.example.com"},
            field_ids={"website": "193"},
        ),
        _reviewed_batch_update(
            "acct-2",
            {"website": "https://b.example.com"},
            field_ids={"website": "193"},
        ),
    ]
    with patch_graphql(mock_execute):
        result = await batch_update_records(object_type="accounts", updates=updates)

    assert result["summary"]["succeeded"] == 2
    mutation_calls = [call for call in mock_execute.await_args_list if call.args[0] == "UpsertFieldObjectValue"]
    assert [call.args[2]["input"]["fieldUuid"] for call in mutation_calls] == ["193", "193"]


@pytest.mark.asyncio
async def test_batch_update_records_reports_reviewed_values_not_api_wire_encoding():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-qualified",
                        "name": "qualified",
                        "label": "Qualified",
                        "type": "boolean",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"qualified": True}),
                _reviewed_batch_update("opp-2", {"qualified": False}),
            ],
        )

    mutation_calls = [call for call in mock_execute.await_args_list if call.args[0] == "UpsertFieldObjectValue"]
    assert [call.args[2]["input"]["value"] for call in mutation_calls] == ["true", "false"]
    assert [row["fields"] for row in result["results"]] == [
        {"qualified": True},
        {"qualified": False},
    ]


@pytest.mark.asyncio
async def test_batch_update_records_rejects_non_native_reviewed_values_before_writes():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "field-qualified",
                    "name": "qualified",
                    "label": "Qualified",
                    "type": "boolean",
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="boolean new_value must be a native JSON boolean"):
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"qualified": "true"}),
                _reviewed_batch_update("opp-2", {"qualified": False}),
            ],
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_batch_update_records_does_not_stringify_unexpected_write_errors():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {"id": "field-stage", "name": "stageName", "label": "Stage", "type": "text"},
                ],
                "getSynclyObjectDefinition": [],
            },
            RuntimeError("unexpected transport contract"),
            RuntimeError("unexpected transport contract"),
        ]
    )

    with patch_graphql(mock_execute), pytest.raises(RuntimeError, match="unexpected transport contract"):
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )


@pytest.mark.asyncio
async def test_batch_update_records_rejects_field_mapping_changed_after_review_before_writes():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "field-stage-reviewed",
                    "name": "stageNameCurrent",
                    "label": "Stage",
                    "type": "text",
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="field mapping changed after review"):
        await batch_update_records(
            object_type="opportunities",
            updates=[
                {
                    "record_id": "opp-1",
                    "record_name": "Northstar",
                    "fields": {"stageName": "Proposal"},
                    "field_ids": {"stageName": "field-stage-reviewed"},
                    "field_types": {"stageName": "text"},
                },
                {
                    "record_id": "opp-2",
                    "record_name": "Acme",
                    "fields": {"stageName": "Closed Won"},
                    "field_ids": {"stageName": "field-stage-reviewed"},
                    "field_types": {"stageName": "text"},
                },
            ],
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_batch_update_records_rejects_field_type_changed_after_review_before_writes():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "field-stage",
                    "name": "stageName",
                    "label": "Stage",
                    "type": "picklist",
                    "metadata": {
                        "options": [
                            {"value": "Proposal", "label": "Proposal"},
                            {"value": "Closed Won", "label": "Closed Won"},
                        ]
                    },
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="field type changed after review"):
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update(
                    "opp-1",
                    {"stageName": "Proposal"},
                    field_types={"stageName": "text"},
                ),
                _reviewed_batch_update(
                    "opp-2",
                    {"stageName": "Closed Won"},
                    field_types={"stageName": "text"},
                ),
            ],
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_batch_update_records_waits_for_sibling_writes_and_reports_unknown_outcome():
    sibling_started = asyncio.Event()
    release_sibling = asyncio.Event()

    async def graphql_result(operation, _query, variables=None, **_kwargs):
        if operation == "GetRecordFields":
            return {
                "getFieldMappings": [
                    {"id": "field-stage", "name": "stageName", "label": "Stage", "type": "text"},
                ],
                "getSynclyObjectDefinition": [],
            }
        if variables["input"]["objectUuid"] == "opp-1":
            await sibling_started.wait()
            raise ToolError("GraphQL transport failed", tool_name="batch_update_records")
        sibling_started.set()
        await release_sibling.wait()
        return {"upsertFieldObjectValue": field_writeback_payload()}

    mock_execute = AsyncMock(side_effect=graphql_result)
    with patch_graphql(mock_execute):
        batch_task = asyncio.create_task(
            batch_update_records(
                object_type="opportunities",
                updates=[
                    _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                    _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
                ],
            )
        )
        await sibling_started.wait()
        await asyncio.sleep(0)
        assert batch_task.done() is False

        release_sibling.set()
        result = await batch_task

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 1,
    }
    assert result["results"][0]["outcome_unknown"] is True
    assert result["results"][0]["error"] == "GraphQL transport failed"


@pytest.mark.asyncio
async def test_batch_update_records_reports_explicit_crm_writeback_failure():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=False,
                    crm_writeback_error="Salesforce rejected the value",
                    crm_writeback_partial=False,
                )
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 1,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert result["success"] is False
    assert result["results"][1]["error"] == "Salesforce rejected the value"
    assert result["results"][1]["fields"] == {"stageName": "Closed Won"}


@pytest.mark.asyncio
async def test_batch_update_records_reports_confirmed_fields_when_one_record_is_partially_written():
    def graphql_result(operation, _query, variables, **_kwargs):
        if operation == "GetRecordFields":
            return {
                "getFieldMappings": [
                    {"id": "field-stage", "name": "stageName", "label": "Stage", "type": "text"},
                    {"id": "field-date", "name": "closeDate", "label": "Close date", "type": "date"},
                ],
                "getSynclyObjectDefinition": [],
            }
        mutation_input = variables["input"]
        if mutation_input["objectUuid"] == "opp-1" and mutation_input["fieldUuid"] == "field-date":
            return {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=False,
                    crm_writeback_error="Salesforce rejected the close date",
                    crm_writeback_partial=False,
                )
            }
        return {"upsertFieldObjectValue": field_writeback_payload()}

    mock_execute = AsyncMock(side_effect=graphql_result)
    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update(
                    "opp-1",
                    {"stageName": "Proposal", "closeDate": "2027-09-01"},
                ),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 1,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert result["results"][0] == {
        "index": 0,
        "ok": False,
        "syncly_persisted": True,
        "outcome_unknown": False,
        "id": "opp-1",
        "error": "Salesforce rejected the close date",
        "name": "Reviewed opp-1",
        "fields": {"stageName": "Proposal", "closeDate": "2027-09-01"},
        "search_index_success": True,
        "crm_writeback_partial": False,
    }
    assert result["results"][1]["fields"] == {"stageName": "Closed Won"}


@pytest.mark.asyncio
async def test_batch_update_records_accepts_confirmed_syncly_write_without_external_crm():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {"upsertFieldObjectValue": field_writeback_payload(crm_writeback_success=None)},
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 2,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert result["success"] is True
    assert result["results"][0]["outcome_unknown"] is False
    assert result["results"][0]["fields"] == {"stageName": "Proposal"}


@pytest.mark.asyncio
async def test_batch_update_records_reports_uncertain_api_failure_as_unknown():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    crm_writeback_success=None,
                    crm_writeback_error="Field update failed after mutation began",
                    outcome_unknown=True,
                    es_index_success=True,
                )
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 1,
    }
    assert result["results"][0]["outcome_unknown"] is True
    assert result["results"][0]["error"] == "Field update failed after mutation began"


@pytest.mark.asyncio
async def test_batch_update_records_reports_unconfirmed_index_as_persisted_issue():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    success=False,
                    es_index_success=False,
                )
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 1,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert result["results"][0]["syncly_persisted"] is True
    assert result["results"][0]["outcome_unknown"] is False
    assert result["results"][0]["search_index_success"] is False
    assert result["results"][0]["error"] == "Syncly search index update was not confirmed"


@pytest.mark.asyncio
async def test_batch_update_records_does_not_repair_malformed_crm_rejection():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "field-stage",
                        "name": "stageName",
                        "label": "Stage",
                        "type": "text",
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": field_writeback_payload(
                    crm_writeback_success=False,
                    crm_writeback_error="  Salesforce rejected the stage transition\n",
                    crm_writeback_partial=False,
                )
            },
            {"upsertFieldObjectValue": field_writeback_payload()},
        ]
    )

    with patch_graphql(mock_execute):
        result = await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert result["summary"] == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 0,
        "failed": 0,
        "outcome_unknown": 1,
    }
    assert result["results"][0]["outcome_unknown"] is True
    assert result["results"][0]["error"] == "upsertFieldObjectValue returned an invalid response"


@pytest.mark.asyncio
async def test_batch_delete_records_rejects_more_than_cap_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for oversized batch"))

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="record_ids cannot include more than 200"):
        await batch_delete_records(object_type="contacts", record_ids=[f"contact-{index}" for index in range(201)])

    mock_execute.assert_not_awaited()


def test_create_custom_field_mutation_selects_only_field_schema_keys():
    selection = _top_level_field_selection(CREATE_CUSTOM_FIELD_MUTATION, "createCustomField")

    assert "objectType" not in selection
    assert "targetTableName" in selection


@pytest.mark.asyncio
async def test_create_custom_field_sends_nested_options_payload_and_rejects_duplicate_label():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [],
            },
            {
                "createCustomField": {
                    "id": "field-1",
                    "name": "migration_tier",
                    "label": "Migration Tier",
                    "type": "array",
                    "targetTableName": "accounts",
                    "snowflakeColumnName": "cf_migration_tier",
                    "snowflakeSynced": False,
                    "fieldOptions": [
                        {"id": "1", "value": "Gold", "label": "Gold", "orderIndex": 0, "color": None, "icon": None}
                    ],
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        result = await create_custom_field(
            object_type="accounts",
            label="Migration Tier",
            field_type="picklist",
            options=["Gold"],
        )

    assert result["success"] is True
    assert result["field"]["options"][0]["value"] == "Gold"
    assert mock_execute.await_args_list[1].args[2] == {
        "input": {
            "name": "Migration Tier",
            "label": "Migration Tier",
            "type": "array",
            "targetTableName": "accounts",
            "options": {
                "fieldSource": {
                    "customFieldData": {
                        "options": [{"value": "Gold", "label": "Gold"}],
                    }
                }
            },
        }
    }


@pytest.mark.asyncio
async def test_create_custom_field_requires_returned_target_table_name():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [],
            },
            {
                "createCustomField": {
                    "id": "field-1",
                    "name": "migration_tier",
                    "label": "Migration Tier",
                    "type": "text",
                    "snowflakeColumnName": "cf_migration_tier",
                    "snowflakeSynced": False,
                    "fieldOptions": [],
                }
            },
        ]
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="response did not include targetTableName"):
        await create_custom_field(object_type="accounts", label="Migration Tier", field_type="text")


@pytest.mark.asyncio
async def test_create_custom_field_validation_rejects_options_contracts_before_mutation():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="require non-empty options"):
        await create_custom_field(object_type="accounts", label="Migration Tier", field_type="picklist")

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="options are only supported"):
        await create_custom_field(object_type="accounts", label="Migration Tier", field_type="text", options=["Gold"])

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"label": " Migration Tier "}, "label cannot contain surrounding whitespace"),
        (
            {"label": "Migration Tier", "options": [" Gold "]},
            r"options\[0\] cannot contain surrounding whitespace",
        ),
        (
            {"label": "Migration Tier", "description": " Help text "},
            "description cannot contain surrounding whitespace",
        ),
    ],
)
async def test_create_custom_field_rejects_padded_persisted_values(kwargs, message):
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for invalid field values"))

    with patch_graphql(mock_execute), pytest.raises(ToolError, match=message):
        create_kwargs = {"object_type": "accounts", "field_type": "picklist", "options": ["Gold"]}
        create_kwargs.update(kwargs)
        await create_custom_field(**create_kwargs)

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_record_fields_enriches_builtin_fields_with_matching_mapping_options():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "48",
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": "picklist",
                    "fieldStorage": "COLUMN",
                    "sourceSystem": "salesforce",
                    "sourceFieldPath": "Rating",
                    "crmApiFieldName": "Rating",
                    "snowflakeColumnName": "health_flag",
                    "isActive": True,
                    "readonly": False,
                    "systemLocked": False,
                    "metadata": {
                        "options": [
                            {"value": "green", "label": "Green"},
                            {"value": "yellow", "label": "Yellow"},
                        ]
                    },
                },
                {
                    "id": "49",
                    "name": "readonly_status",
                    "label": "Readonly Status",
                    "type": "text",
                    "readonly": True,
                },
            ],
            "getSynclyObjectDefinition": [
                {
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": "text",
                    "mysqlColumnName": "healthFlag",
                    "snowflakeColumnName": "health_flag",
                }
            ],
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record_fields(object_type="accounts", field_names=None)

    assert result["built_in_fields"] == [
        {
            "id": "48",
            "name": "healthFlag",
            "label": "Health Flag",
            "type": "picklist",
            "readonly": False,
            "writable": True,
            "options": [
                {"value": "green", "label": "Green"},
                {"value": "yellow", "label": "Yellow"},
            ],
        }
    ]
    assert {field["name"]: field["writable"] for field in result["fields"]} == {
        "healthFlag": True,
        "readonly_status": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("field_type", ["picklist", "multiselect"])
async def test_get_record_fields_rejects_option_field_mapping_without_options(field_type):
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "17",
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": field_type,
                    "readonly": False,
                }
            ],
            "getSynclyObjectDefinition": [
                {
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": "text",
                }
            ],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="Picklist field `healthFlag` is missing options in record metadata",
        ),
    ):
        await get_record_fields(object_type="accounts", field_names=None)


@pytest.mark.asyncio
async def test_get_record_fields_rejects_mapping_without_owner_id():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "name": "renewalDate",
                    "label": "Renewal Date",
                    "type": "date",
                    "readonly": False,
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="Record metadata returned an invalid field mapping id",
        ),
    ):
        await get_record_fields(object_type="accounts", field_names=None)


@pytest.mark.parametrize("field_type", ["picklist", "multi_picklist"])
def test_write_value_rejects_option_field_without_options(field_type):
    with pytest.raises(
        ToolError,
        match="Picklist field `healthFlag` is missing options in record metadata",
    ):
        _coerce_update_value(
            "green",
            {"name": "healthFlag", "type": field_type, "field_options": None},
            tool_name="update_record",
        )


@pytest.mark.asyncio
async def test_get_record_uses_custom_fields_only_for_detail_payload():
    mock_execute = AsyncMock(
        return_value={
            "synclyAccount": {
                "accountId": "001xx000003DHP0",
                "accountName": "Acme",
                "website": "acme.example",
                "revenue": 1200000,
                "healthFlag": "green",
                "customerStartDate": "2025-01-01",
                "renewalDate": "2026-01-01",
                "ownerUserIds": ["user-1"],
                "parentAccountId": None,
                "sourceRecord": {"accountName": "Acme", "renewal_status": "At Risk"},
                "customFields": {
                    "renewal_status": {
                        "fieldId": "204",
                        "value": "At Risk",
                        "valueMethod": "sync",
                    }
                },
                "customFieldsById": {
                    "204": {
                        "fieldId": "204",
                        "name": "renewal_status",
                        "value": "At Risk",
                        "valueMethod": "sync",
                    }
                },
                "metrics": None,
                "externalIds": {"salesforce": "001xx000003DHP0"},
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-02T00:00:00Z",
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record(
            object_type="accounts",
            record_id="001xx000003DHP0",
        )

    assert result["object_type"] == "accounts"
    assert result["record"]["id"] == "001xx000003DHP0"
    assert result["record"]["revenue"] == 1200000
    assert result["record"]["health_flag"] == "green"
    assert result["record"]["customer_start_date"] == "2025-01-01"
    assert result["record"]["renewal_date"] == "2026-01-01"
    assert result["record"]["source_record"] == {"accountName": "Acme", "renewal_status": "At Risk"}
    assert result["record"]["custom_fields"] == {
        "renewal_status": {
            "fieldId": "204",
            "value": "At Risk",
            "valueMethod": "sync",
        }
    }
    assert result["record"]["field_values"] == {
        "accountId": "001xx000003DHP0",
        "accountName": "Acme",
        "website": "acme.example",
        "revenue": 1200000,
        "healthFlag": "green",
        "customerStartDate": "2025-01-01",
        "renewalDate": "2026-01-01",
        "ownerUserIds": ["user-1"],
        "parentAccountId": None,
        "renewal_status": "At Risk",
    }
    assert result["record"]["field_values_by_id"] == {"204": "At Risk"}
    assert result["record"]["field_ids_by_name"] == {"renewal_status": ["204"]}
    assert "account_id" not in result["record"]
    assert "custom_syncly_fields" not in result["record"]

    detail_query = mock_execute.await_args.args[1]
    assert "customSynclyFields" not in detail_query


@pytest.mark.asyncio
async def test_get_record_keeps_overlapping_field_names_addressable_by_exact_id():
    mock_execute = AsyncMock(
        return_value={
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "website": "builtin.example",
                "customFields": {
                    "website": [
                        {"fieldId": "193", "value": "mapped.example"},
                        {"fieldId": "294", "value": "alternate.example"},
                    ]
                },
                "customFieldsById": {
                    "193": {"fieldId": "193", "name": "website", "value": "mapped.example"},
                    "294": {"fieldId": "294", "name": "website", "value": "alternate.example"},
                },
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record(object_type="accounts", record_id="acct-1")

    record = result["record"]
    assert record["field_values"]["website"] == "builtin.example"
    assert record["field_values_by_id"] == {
        "193": "mapped.example",
        "294": "alternate.example",
    }
    assert record["field_ids_by_name"] == {"website": ["193", "294"]}


@pytest.mark.asyncio
async def test_get_record_rejects_malformed_custom_field_id_contract():
    mock_execute = AsyncMock(
        return_value={
            "synclyAccount": {
                "accountId": "acct-1",
                "accountName": "Acme",
                "customFields": {"renewalRisk": {"value": "high"}},
                "customFieldsById": {"204": {"fieldId": "205", "name": "renewalRisk", "value": "high"}},
            }
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(ToolError, match="get_record received invalid custom field ID `204`"),
    ):
        await get_record(object_type="accounts", record_id="acct-1")


@pytest.mark.asyncio
async def test_get_record_uses_canonical_opportunity_field_names():
    mock_execute = AsyncMock(
        return_value={
            "synclyOpportunity": {
                "id": "opp-1",
                "name": "Renewal",
                "stageName": "Proposal",
                "customFields": {},
                "customFieldsById": {},
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await get_record(object_type="opportunities", record_id="opp-1")

    assert result["record"]["field_values"] == {
        "opportunityId": "opp-1",
        "opportunityName": "Renewal",
        "stageName": "Proposal",
    }
    assert "name" not in result["record"]["field_values"]


@pytest.mark.asyncio
async def test_account_revenue_fields_survive_search_to_get_record_chain():
    expected_detail_fields = {
        "revenue": 250000,
        "health_flag": "Green",
        "customer_start_date": "2025-01-15",
        "renewal_date": "2026-01-15",
    }
    account = {
        "accountId": "acct-acme",
        "accountName": "Acme",
        "website": "acme.example",
        "revenue": expected_detail_fields["revenue"],
        "healthFlag": expected_detail_fields["health_flag"],
        "customerStartDate": expected_detail_fields["customer_start_date"],
        "renewalDate": expected_detail_fields["renewal_date"],
        "customFieldsById": {},
    }
    mock_execute = AsyncMock(
        side_effect=[
            {
                "searchSynclyAccounts": {
                    "data": [account],
                    "pagination": {"offset": 0, "limit": 1, "total": 1},
                }
            },
            {"synclyAccount": account},
        ]
    )

    with patch_graphql(mock_execute):
        search_result = await search_records(query="Acme", objects=["accounts"], limit=1)
        result = await get_record(
            object_type="accounts",
            record_id=search_result["records"][0]["id"],
        )

    assert search_result["records"][0]["id"] == "acct-acme"
    assert result["record"]["id"] == "acct-acme"
    for field_name, expected_value in expected_detail_fields.items():
        assert search_result["records"][0][field_name] == expected_value
        assert result["record"][field_name] == expected_value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("object_type", "record_id", "payload_key", "detail"),
    [
        (
            "contacts",
            "contact-1",
            "synclyContact",
            {
                "contactId": "contact-1",
                "firstName": "Ada",
                "lastName": "Lovelace",
                "customFieldsById": {},
            },
        ),
        (
            "opportunities",
            "opp-1",
            "synclyOpportunity",
            {"opportunityId": "opp-1", "name": "Acme Renewal", "customFieldsById": {}},
        ),
    ],
)
async def test_get_record_uses_named_detail_id_when_id_field_is_absent(
    object_type: str,
    record_id: str,
    payload_key: str,
    detail: dict[str, str],
):
    mock_execute = AsyncMock(return_value={payload_key: detail})

    with patch_graphql(mock_execute):
        result = await get_record(object_type=object_type, record_id=record_id)

    assert result["object_type"] == object_type
    assert result["record"]["id"] == record_id


@pytest.mark.asyncio
async def test_get_record_rejects_padded_record_id_before_graphql():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for padded record_id"))

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="record_id cannot contain surrounding whitespace"):
        await get_record(object_type="accounts", record_id=" acct-1 ")

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_describe_picklist_returns_active_picklist_values():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "42",
                    "name": "healthFlag",
                    "label": "Health Flag",
                    "type": "picklist",
                    "metadata": {
                        "options": [{"value": "green", "label": "Green"}],
                    },
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute):
        result = await describe_picklist(field_name="healthFlag", object_type="accounts")

    assert result["object_type"] == "accounts"
    assert result["values"] == [{"value": "green", "label": "Green"}]
    assert mock_execute.await_args.args[2] == {
        "targetTableName": "accounts",
        "objectType": "accounts",
        "fieldNames": ["healthFlag"],
        "fieldIds": None,
    }


@pytest.mark.asyncio
async def test_describe_picklist_surfaces_same_name_field_ids():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {"id": "42", "name": "healthFlag"},
                {"id": "43", "name": "healthFlag"},
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="matches multiple field IDs: 42, 43",
        ),
    ):
        await describe_picklist(field_name="healthFlag", object_type="accounts")


@pytest.mark.asyncio
async def test_describe_picklist_rejects_invalid_object_type_before_graphql():
    mock_execute = AsyncMock()

    with (
        patch("tools.records.records_tools.execute_graphql", mock_execute),
        pytest.raises(ToolError, match="object_type must be one of"),
    ):
        await describe_picklist(field_name="healthFlag", object_type="meeting")

    assert mock_execute.await_count == 0


@pytest.mark.asyncio
async def test_list_views_filters_to_records_object_types():
    mock_execute = AsyncMock(
        return_value={
            "views": [
                {
                    "uuid": "view-1",
                    "name": "Renewals",
                    "type": "accounts",
                    "filters": {
                        "fields": [
                            {"id": "accountName", "order": 0},
                            {"id": "renewalDate", "order": 1},
                        ],
                        "filters": [
                            {
                                "uuid": "filter-1",
                                "field": {"id": "industry", "name": "industry", "label": "Industry"},
                                "comparison": "is",
                                "value": "Healthcare",
                            }
                        ],
                    },
                    "locked": False,
                    "accessType": "private",
                    "updatedAt": "2026-03-08T00:00:00Z",
                },
                {
                    "uuid": "view-2",
                    "name": "Meetings",
                    "type": "meetings",
                    "filters": {},
                    "locked": False,
                    "accessType": "private",
                    "updatedAt": "2026-03-08T00:00:00Z",
                },
            ]
        }
    )

    with patch_graphql(mock_execute):
        result = await list_views(object_type="accounts")

    assert result == {
        "views": [
            {
                "uuid": "view-1",
                "name": "Renewals",
                "object_type": "accounts",
                "access_type": "private",
                "column_count": 2,
                "filter_count": 1,
            }
        ],
        "count": 1,
    }


@pytest.mark.asyncio
async def test_get_view_returns_best_effort_list_records_input():
    mock_execute = AsyncMock(
        return_value={
            "view": {
                "uuid": "view-1",
                "name": "Renewals",
                "type": "accounts",
                "filters": {
                    "fields": [
                        {"id": "accountName", "order": 0},
                        {"id": "renewalDate", "order": 1},
                    ],
                    "filters": [
                        {
                            "uuid": "filter-1",
                            "field": {"id": "industry", "name": "industry", "label": "Industry"},
                            "comparison": "is",
                            "value": ["Healthcare", "Finance"],
                        },
                        {
                            "uuid": "filter-2",
                            "field": {
                                "id": "renewalDate",
                                "name": "renewalDate",
                                "label": "Renewal Date",
                            },
                            "comparison": "gte",
                            "value": "2026-01-01",
                        },
                        {
                            "uuid": "filter-3",
                            "field": {
                                "id": "customerStartDate",
                                "name": "customerStartDate",
                                "label": "Customer Start Date",
                            },
                            "comparison": "past",
                            "value": "last_30_days",
                        },
                        {
                            "uuid": "filter-4",
                            "field": {
                                "id": "website",
                                "name": "website",
                                "label": "Website",
                            },
                            "comparison": "any",
                        },
                    ],
                    "sorting": {"renewalDate": "desc", "viewType": "accounts"},
                },
                "locked": False,
                "accessType": "private",
                "createdAt": "2026-03-01T00:00:00Z",
                "updatedAt": "2026-03-08T00:00:00Z",
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await get_view(view_uuid="view-1")

    assert result == {
        "view": {
            "uuid": "view-1",
            "name": "Renewals",
            "object_type": "accounts",
            "access_type": "private",
            "locked": False,
            "created_at": "2026-03-01T00:00:00Z",
            "updated_at": "2026-03-08T00:00:00Z",
            "columns": ["accountName", "renewalDate"],
            "column_count": 2,
            "filter_count": 4,
            "filter_summaries": [
                "Industry is Healthcare, Finance",
                "Renewal Date gte 2026-01-01",
                "Customer Start Date past last_30_days",
                "Website any",
            ],
            "sorting": {"renewalDate": "desc", "viewType": "accounts"},
            "list_records_input": {
                "object_type": "accounts",
                "field_filters": [
                    {
                        "field": "industry",
                        "operator": "in",
                        "value": ["Healthcare", "Finance"],
                    },
                    {
                        "field": "renewalDate",
                        "operator": "gte",
                        "value": "2026-01-01",
                    },
                    {
                        "field": "customerStartDate",
                        "operator": "gte",
                        "value": "now-30d/d",
                    },
                    {
                        "field": "customerStartDate",
                        "operator": "lte",
                        "value": "now",
                    },
                    {
                        "field": "website",
                        "operator": "is_not_empty",
                    },
                ],
                "sort_field": "renewalDate",
                "sort_order": "desc",
            },
        }
    }


@pytest.mark.asyncio
async def test_get_view_preserves_grouped_or_filters_without_flattening_to_list_records_input():
    mock_execute = AsyncMock(
        return_value={
            "view": {
                "uuid": "view-1",
                "name": "Strategic Accounts",
                "type": "accounts",
                "filters": {
                    "filters": [
                        {
                            "joinMethod": "or",
                            "filters": [
                                {
                                    "uuid": "filter-1",
                                    "field": {"id": "industry", "name": "industry", "label": "Industry"},
                                    "comparison": "is",
                                    "value": "Healthcare",
                                },
                                {
                                    "uuid": "filter-2",
                                    "field": {"id": "industry", "name": "industry", "label": "Industry"},
                                    "comparison": "is",
                                    "value": "Finance",
                                },
                            ],
                        },
                        {
                            "uuid": "filter-3",
                            "field": {"id": "renewalDate", "name": "renewalDate", "label": "Renewal Date"},
                            "comparison": "gte",
                            "value": "2026-01-01",
                        },
                    ],
                    "sorting": {"field": "renewalDate", "order": "desc"},
                },
                "locked": False,
                "accessType": "private",
                "createdAt": "2026-03-01T00:00:00Z",
                "updatedAt": "2026-03-08T00:00:00Z",
            }
        }
    )

    with patch_graphql(mock_execute):
        result = await get_view(view_uuid="view-1")

    view = result["view"]
    assert view["list_records_input"] == {
        "object_type": "accounts",
        "sort_field": "renewalDate",
        "sort_order": "desc",
    }
    assert view["filter_logic"] == {
        "join": "and",
        "filters": [
            {
                "join": "or",
                "filters": [
                    {
                        "field": {"id": "industry", "name": "industry", "label": "Industry"},
                        "comparison": "is",
                        "value": "Healthcare",
                        "summary": "Industry is Healthcare",
                    },
                    {
                        "field": {"id": "industry", "name": "industry", "label": "Industry"},
                        "comparison": "is",
                        "value": "Finance",
                        "summary": "Industry is Finance",
                    },
                ],
            },
            {
                "field": {"id": "renewalDate", "name": "renewalDate", "label": "Renewal Date"},
                "comparison": "gte",
                "value": "2026-01-01",
                "summary": "Renewal Date gte 2026-01-01",
            },
        ],
    }
    assert view["unsupported_filters"] == [
        "Saved view contains grouped or OR filters; list_records_input omits filters to avoid changing semantics."
    ]


@pytest.mark.asyncio
async def test_list_custom_object_schemas_returns_queryable_fields():
    mock_execute = AsyncMock(
        return_value={
            "entitySchemas": [
                {
                    "uuid": "schema-1",
                    "name": "Intercom Conversations",
                    "slug": "intercom-conversations",
                    "uploadType": "zero-copy",
                    "parentSchema": None,
                    "hidden": False,
                    "settings": {
                        "fields": [
                            {"id": "subject", "name": "Subject", "columnSchema": {"value": "text"}},
                            {"id": "status", "name": "Status", "columnSchema": {"value": "select"}},
                        ]
                    },
                    "childSchemas": [],
                }
            ]
        }
    )

    with patch_graphql(mock_execute):
        result = await list_custom_object_schemas()

    assert result == {
        "schemas": [
            {
                "uuid": "schema-1",
                "name": "Intercom Conversations",
                "slug": "intercom-conversations",
                "upload_type": "zero-copy",
                "parent_schema": None,
                "hidden": False,
                "field_count": 2,
                "fields": [
                    {"id": "subject", "label": "Subject", "type": "text", "original_name": None},
                    {"id": "status", "label": "Status", "type": "select", "original_name": None},
                ],
            }
        ],
        "count": 1,
    }
    assert mock_execute.await_args.args[2] == {"input": {}}


@pytest.mark.asyncio
async def test_list_custom_object_schemas_rejects_non_boolean_include_fields():
    mock_execute = AsyncMock()

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="include_fields must be a boolean"):
        await list_custom_object_schemas(include_fields="false")  # type: ignore[arg-type]

    assert mock_execute.await_count == 0


@pytest.mark.asyncio
async def test_list_custom_object_schemas_rejects_padded_parent_schema_uuid():
    mock_execute = AsyncMock(side_effect=AssertionError("GraphQL should not run for an invalid schema UUID"))

    with (
        patch_graphql(mock_execute),
        pytest.raises(ToolError, match="parent_schema_uuid cannot contain surrounding whitespace"),
    ):
        await list_custom_object_schemas(parent_schema_uuid=" schema-1 ")

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_custom_objects_resolves_schema_slug_validates_and_projects_fields():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {
            "fields": [
                {"id": "subject", "name": "Subject", "columnSchema": {"value": "text"}},
                {"id": "status", "name": "Status", "columnSchema": {"value": "select"}},
            ]
        },
        "childSchemas": [],
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"entitySchemas": [schema_payload]},
            {
                "entityUploads": {
                    "status": "success",
                    "data": [
                        {
                            "uuid": "row-1",
                            "schemaUuid": "schema-1",
                            "primaryId": "conv-1",
                            "parentId": None,
                            "data": {
                                "subject": "Renewal question",
                                "status": "open",
                                "extra": "hidden by projection",
                            },
                        }
                    ],
                    "pagination": {"offset": 0, "limit": 5, "total": 1},
                }
            },
        ]
    )

    filters = {"join": "and", "filters": [{"field": "status", "operator": "eq", "value": "open"}]}
    sorting = {"field": "subject", "order": "asc"}
    with patch_graphql(mock_execute):
        result = await search_custom_objects(
            schema_slug="intercom-conversations",
            filters=filters,
            sorting=sorting,
            fields=["subject"],
            limit=5,
        )

    assert result == {
        "schema": {
            "uuid": "schema-1",
            "name": "Intercom Conversations",
            "slug": "intercom-conversations",
            "upload_type": "zero-copy",
        },
        "records": [
            {
                "uuid": "row-1",
                "schemaUuid": "schema-1",
                "primaryId": "conv-1",
                "data": {"subject": "Renewal question"},
            }
        ],
        "total": 1,
        "offset": 0,
        "limit": 5,
        "status": "success",
        "fields": ["subject"],
    }
    search_variables = mock_execute.await_args_list[1].args[2]
    assert search_variables["input"] == {
        "entityUuid": "schema-1",
        "offset": 0,
        "limit": 5,
        "filters": filters,
        "sorting": {"subject": "asc"},
    }


@pytest.mark.asyncio
async def test_search_custom_objects_requires_exact_schema_slug():
    mock_execute = AsyncMock(
        return_value={
            "entitySchemas": [
                {
                    "uuid": "schema-1",
                    "name": "Intercom Conversations",
                    "slug": "intercom-conversations",
                    "uploadType": "zero-copy",
                    "parentSchema": None,
                    "hidden": False,
                    "settings": {"fields": [{"id": "subject", "name": "Subject"}]},
                    "childSchemas": [],
                }
            ]
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="No custom object schema found for schema_slug"):
        await search_custom_objects(schema_slug="Intercom Conversations")

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_search_custom_objects_accepts_canonical_single_filter():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {"fields": [{"id": "status", "name": "Status"}]},
        "childSchemas": [],
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"entitySchema": schema_payload},
            {
                "entityUploads": {
                    "status": "success",
                    "data": [],
                    "pagination": {"offset": 0, "limit": 20, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={"field": "status", "operator": "eq", "value": "open"},
        )

    search_variables = mock_execute.await_args_list[1].args[2]
    assert search_variables["input"]["filters"] == {
        "join": "and",
        "filters": [{"field": "status", "operator": "eq", "value": "open"}],
    }


@pytest.mark.asyncio
async def test_search_custom_objects_accepts_canonical_group_filter_shape():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {"fields": [{"id": "subject", "name": "Subject"}, {"id": "status", "name": "Status"}]},
        "childSchemas": [],
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"entitySchema": schema_payload},
            {
                "entityUploads": {
                    "status": "success",
                    "data": [],
                    "pagination": {"offset": 0, "limit": 20, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={
                "join": "or",
                "filters": [
                    {"field": "status", "operator": "is", "value": "open"},
                    {"field": "subject", "operator": "starts_with", "value": "Renewal"},
                ],
            },
        )

    search_variables = mock_execute.await_args_list[1].args[2]
    assert search_variables["input"]["filters"] == {
        "join": "or",
        "filters": [
            {"field": "status", "operator": "is", "value": "open"},
            {"field": "subject", "operator": "starts_with", "value": "Renewal"},
        ],
    }


@pytest.mark.asyncio
async def test_search_custom_objects_uses_canonical_filter_operators_without_translation():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {"fields": [{"id": "subject", "name": "Subject"}, {"id": "status", "name": "Status"}]},
        "childSchemas": [],
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"entitySchema": schema_payload},
            {
                "entityUploads": {
                    "status": "success",
                    "data": [],
                    "pagination": {"offset": 0, "limit": 20, "total": 0},
                }
            },
        ]
    )

    with patch_graphql(mock_execute):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={
                "join": "and",
                "filters": [
                    {"field": "status", "operator": "eq", "value": "open"},
                    {"field": "subject", "operator": "starts_with", "value": "Renewal"},
                    {"field": "subject", "operator": "is_not_empty"},
                ],
            },
        )

    search_variables = mock_execute.await_args_list[1].args[2]
    assert search_variables["input"]["filters"] == {
        "join": "and",
        "filters": [
            {"field": "status", "operator": "eq", "value": "open"},
            {"field": "subject", "operator": "starts_with", "value": "Renewal"},
            {"field": "subject", "operator": "is_not_empty"},
        ],
    }


@pytest.mark.asyncio
async def test_search_custom_objects_rejects_noncanonical_filter_operators():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {"fields": [{"id": "status", "name": "Status"}]},
        "childSchemas": [],
    }
    mock_execute = AsyncMock(return_value={"entitySchema": schema_payload})

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="Unsupported custom object filter key"):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={"field": "status", "comparison": "is", "value": "open"},
        )


@pytest.mark.parametrize(
    "sorting, message",
    [
        ({"field": "subject", "direction": "desc"}, "Unsupported custom object sorting key"),
        ({"subject": "asc"}, "Unsupported custom object sorting key"),
        ({"field": "subject"}, "sorting.order must be 'asc' or 'desc'"),
        ({"field": "subject", "order": "ascending"}, "sorting.order must be 'asc' or 'desc'"),
    ],
)
@pytest.mark.asyncio
async def test_search_custom_objects_rejects_non_canonical_sorting(sorting, message):
    mock_execute = AsyncMock(
        return_value={
            "entitySchema": {
                "uuid": "schema-1",
                "name": "Intercom Conversations",
                "slug": "intercom-conversations",
                "uploadType": "zero-copy",
                "parentSchema": None,
                "hidden": False,
                "settings": {"fields": [{"id": "subject", "name": "Subject"}]},
                "childSchemas": [],
            }
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match=message):
        await search_custom_objects(entity_uuid="schema-1", sorting=sorting)

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_search_custom_objects_include_schema_returns_full_compact_schema():
    schema_payload = {
        "uuid": "schema-1",
        "name": "Intercom Conversations",
        "slug": "intercom-conversations",
        "uploadType": "zero-copy",
        "parentSchema": None,
        "hidden": False,
        "settings": {"fields": [{"id": "subject", "name": "Subject", "columnSchema": {"value": "text"}}]},
        "childSchemas": [],
    }
    mock_execute = AsyncMock(
        side_effect=[
            {"entitySchema": schema_payload},
            {"entityUploads": {"status": "success", "data": [], "pagination": {"offset": 0, "limit": 25, "total": 0}}},
        ]
    )

    with patch_graphql(mock_execute):
        result = await search_custom_objects(entity_uuid="schema-1", include_schema=True)

    assert result["schema"]["field_count"] == 1
    assert result["schema"]["fields"] == [{"id": "subject", "label": "Subject", "type": "text", "original_name": None}]


@pytest.mark.asyncio
async def test_search_custom_objects_rejects_unknown_projection_field():
    mock_execute = AsyncMock(
        return_value={
            "entitySchema": {
                "uuid": "schema-1",
                "name": "Intercom Conversations",
                "slug": "intercom-conversations",
                "uploadType": "zero-copy",
                "parentSchema": None,
                "hidden": False,
                "settings": {"fields": [{"id": "subject", "name": "Subject"}]},
                "childSchemas": [],
            }
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="Unknown custom object projection field"):
        await search_custom_objects(entity_uuid="schema-1", fields=["missing"])

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_search_custom_objects_rejects_malformed_upload_payload():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "entitySchema": {
                    "uuid": "schema-1",
                    "name": "Intercom Conversations",
                    "slug": "intercom-conversations",
                    "uploadType": "zero-copy",
                    "parentSchema": None,
                    "hidden": False,
                    "settings": {"fields": [{"id": "subject", "name": "Subject"}]},
                    "childSchemas": [],
                }
            },
            {"entityUploads": {"status": "success", "data": None, "pagination": {"offset": 0, "limit": 20}}},
        ]
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="Expected entityUploads.data to be a list"):
        await search_custom_objects(entity_uuid="schema-1")


@pytest.mark.parametrize(
    "filters, message",
    [
        ({"script": {"source": "return true"}}, "Unsupported custom object filter key"),
        ({"wildcard": {"data.subject": "*renewal*"}}, "Unsupported custom object filter key"),
        ({"field": "status", "operator": "regexp", "value": "open.*"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "matches", "value": "open"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "equals", "value": "open"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "notcontain", "value": "open"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "startswith", "value": "open"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "empty"}, "Unsupported custom object filter operator"),
        ({"field": "status", "operator": "in", "value": []}, "operator `in` requires a non-empty list value"),
        (
            {"field": "status", "operator": "not_in", "value": "open"},
            "operator `not_in` requires a non-empty list value",
        ),
        (
            {"field": "missing", "operator": "eq", "value": "open"},
            "Call list_custom_object_schemas\\(entity_uuid=\\.\\.\\.\\) for valid field ids",
        ),
        ({"operator": "eq", "value": "open"}, "must include a field"),
        ({"field": "status", "operator": "eq"}, "operator `eq` requires value"),
        ({"field": "status", "operator": "between", "value": "a"}, "operator `between` requires value2"),
        (
            {"field": "status", "operator": "eq", "value": "open", "value2": "closed"},
            "operator `eq` does not accept value2",
        ),
        (
            {"field": "status", "operator": "is_empty", "value": "open"},
            "operator `is_empty` does not accept value or value2",
        ),
    ],
)
@pytest.mark.asyncio
async def test_search_custom_objects_rejects_unsafe_or_unknown_filter_shapes(filters, message):
    mock_execute = AsyncMock(
        return_value={
            "entitySchema": {
                "uuid": "schema-1",
                "name": "Intercom Conversations",
                "slug": "intercom-conversations",
                "uploadType": "zero-copy",
                "parentSchema": None,
                "hidden": False,
                "settings": {"fields": [{"id": "subject", "name": "Subject"}, {"id": "status", "name": "Status"}]},
                "childSchemas": [],
            }
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match=message):
        await search_custom_objects(entity_uuid="schema-1", filters=filters)

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_search_custom_objects_rejects_filters_for_non_zero_copy_schemas():
    mock_execute = AsyncMock(
        return_value={
            "entitySchema": {
                "uuid": "schema-1",
                "name": "Uploaded CSV",
                "slug": "uploaded-csv",
                "uploadType": "csv",
                "parentSchema": None,
                "hidden": False,
                "settings": {"fields": [{"id": "status", "name": "Status"}]},
                "childSchemas": [],
            }
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="zero-copy or hotglue"):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={"field": "status", "operator": "eq", "value": "open"},
        )

    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_search_custom_objects_rejects_unknown_group_filter_keys():
    mock_execute = AsyncMock(
        return_value={
            "entitySchema": {
                "uuid": "schema-1",
                "name": "Intercom Conversations",
                "slug": "intercom-conversations",
                "uploadType": "zero-copy",
                "parentSchema": None,
                "hidden": False,
                "settings": {"fields": [{"id": "subject", "name": "Subject"}]},
                "childSchemas": [],
            }
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError, match="Unsupported custom object filter group key"):
        await search_custom_objects(
            entity_uuid="schema-1",
            filters={
                "join": "and",
                "minimum_should_match": 1,
                "filters": [{"field": "subject", "operator": "contains", "value": "renewal"}],
            },
        )

    assert mock_execute.await_count == 1


def test_search_custom_objects_filter_schema_is_structured():
    filters_schema = search_custom_objects._tool.input_schema_openai["properties"]["filters"]
    serialized = str(filters_schema)

    assert "field" in serialized
    assert "operator" in serialized
    assert "join" in serialized
    assert "equals" not in serialized
    assert "notcontain" not in serialized
    assert "startswith" not in serialized
    assert "field_id" not in serialized
    assert "values" not in serialized
    assert "Raw Elasticsearch DSL" in filters_schema["description"]

    operator_schema = filters_schema["anyOf"][0]["properties"]["operator"]["anyOf"][0]
    assert operator_schema["enum"] == sorted(CUSTOM_OBJECT_FILTER_OPERATORS)


def test_list_records_field_filter_schema_is_structured_and_complete():
    field_filters_schema = list_records._tool.input_schema_openai["properties"]["field_filters"]
    serialized = str(field_filters_schema)

    assert "field" in serialized
    assert "operator" in serialized
    assert "value2" in serialized
    assert "comparison" not in serialized
    assert "second_value" not in serialized

    items_schema = field_filters_schema["anyOf"][0]["items"]
    assert items_schema["properties"]["operator"]["enum"] == sorted(FIELD_FILTER_OPERATORS)
    assert "Upper-bound value required for between filters" in items_schema["properties"]["value2"]["description"]


def test_search_custom_objects_sorting_schema_is_structured():
    sorting_schema = search_custom_objects._tool.input_schema_openai["properties"]["sorting"]
    serialized = str(sorting_schema)

    assert "field" in serialized
    assert "order" in serialized
    assert "direction" not in serialized


def test_field_options_from_mapping_uses_exact_metadata_contract_only():
    mapping = {
        "name": "status",
        "metadata": {
            "options": [
                {"value": "open", "label": "Open"},
                {"value": "closed", "label": "Closed"},
            ]
        },
    }

    assert _field_options_from_mapping(mapping) == [
        {"value": "open", "label": "Open"},
        {"value": "closed", "label": "Closed"},
    ]


@pytest.mark.parametrize(
    "option",
    [
        {"value": 7, "label": "Seven"},
        {"value": "open", "label": None},
        {"value": " open", "label": "Open"},
    ],
)
def test_field_options_from_mapping_rejects_malformed_metadata(option):
    mapping = {"name": "status", "metadata": {"options": [option]}}

    with pytest.raises(ToolError):
        _field_options_from_mapping(mapping)


def test_field_options_from_mapping_rejects_unsupported_option_fields():
    mapping = {
        "name": "status",
        "metadata": {"options": [{"value": "open", "label": "Open", "enabled": True}]},
    }

    with pytest.raises(ToolError, match="unsupported option field `enabled`") as exc_info:
        _field_options_from_mapping(mapping)

    assert exc_info.value.error_type == "INVALID_RESULT"


def test_field_options_from_mapping_rejects_empty_options_contract():
    mapping = {"name": "status", "metadata": {"options": []}}

    with pytest.raises(ToolError, match="empty options contract") as exc_info:
        _field_options_from_mapping(mapping)

    assert exc_info.value.error_type == "INVALID_RESULT"


@pytest.mark.asyncio
async def test_batch_update_records_classifies_missing_mapping_type_before_mutation():
    mock_execute = AsyncMock(
        return_value={
            "getFieldMappings": [
                {
                    "id": "field-stage",
                    "name": "stageName",
                    "label": "Stage",
                }
            ],
            "getSynclyObjectDefinition": [],
        }
    )

    with patch_graphql(mock_execute), pytest.raises(ToolError) as exc_info:
        await batch_update_records(
            object_type="opportunities",
            updates=[
                _reviewed_batch_update("opp-1", {"stageName": "Proposal"}),
                _reviewed_batch_update("opp-2", {"stageName": "Closed Won"}),
            ],
        )

    assert exc_info.value.error_type == "PRE_MUTATION_INVALID_RESULT"
    assert exc_info.value.message == "Record metadata returned an invalid field mapping type"
    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_create_record_requires_server_record_id():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
                "getSynclyObjectDefinition": [{"name": "accountName", "label": "Account Name", "type": "text"}],
            },
            {
                "createRecord": {
                    key: value
                    for key, value in record_lifecycle_payload(record={"id": "acct-1", "accountName": "Acme"}).items()
                    if key != "recordId"
                }
            },
        ]
    )

    with (
        patch_graphql(mock_execute),
        pytest.raises(
            ToolError,
            match="invalid record lifecycle response",
        ),
    ):
        await create_record(
            object_type="accounts",
            fields={"accountName": "Acme"},
            runtime=record_runtime(),
        )
