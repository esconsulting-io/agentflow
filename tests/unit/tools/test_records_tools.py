from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context
from tools.records.records_tools import (
    get_record,
    get_record_fields,
    get_view,
    list_records,
    list_views,
    record_metric_drilldown,
    search_records,
    update_record_field,
)


@pytest.fixture(autouse=True)
def clear_request_context():
    clear_context()
    yield
    clear_context()


def _tool_required_fields(tool_func) -> set[str]:
    schema_model = tool_func._tool.args_schema
    if hasattr(schema_model, "model_json_schema"):
        schema = schema_model.model_json_schema()
        return set(schema.get("required", []))
    return set(getattr(schema_model, "required", []))


@pytest.mark.asyncio
async def test_get_record_fields_accepts_singular_object_type_alias():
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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await get_record_fields(object_type="account")

    variables = mock_execute.await_args.args[2]
    assert variables == {"targetTableName": "accounts", "objectType": "accounts"}
    assert result["object_type"] == "accounts"
    assert result["counts"]["built_in_fields"] == 1


def test_search_records_schema_requires_objects():
    assert "objects" in _tool_required_fields(search_records)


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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await search_records(query="adams", objects=["accounts", "opportunities"], limit=10)

    assert "object_type" not in result
    assert result["object_types"] == ["accounts", "opportunities"]
    assert result["counts_by_object"] == {"accounts": 1, "opportunities": 1}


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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        await get_record_fields(object_type="accounts")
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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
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
async def test_record_metric_drilldown_resolves_field_name_before_querying():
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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await record_metric_drilldown(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_name="meetings_last_30d",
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
async def test_update_record_field_resolves_field_name_and_calls_upsert():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [
                    {
                        "id": "17",
                        "name": "renewal_status",
                        "label": "Renewal Status",
                        "readonly": False,
                        "systemLocked": False,
                        "metadata": {},
                    }
                ],
                "getSynclyObjectDefinition": [],
            },
            {
                "upsertFieldObjectValue": {
                    "success": True,
                    "crmWritebackSuccess": True,
                    "esIndexSuccess": True,
                }
            },
        ]
    )

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_name="renewal_status",
            value="At Risk",
        )

    assert result["success"] is True
    assert result["field"]["id"] == "17"
    assert result["value"] == "At Risk"

    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"] == {
        "fieldUuid": "17",
        "objectType": "accounts",
        "objectUuid": "001xx000003DHP0",
        "value": "At Risk",
    }


@pytest.mark.asyncio
async def test_update_record_field_accepts_builtin_field_name_without_mapping():
    mock_execute = AsyncMock(
        side_effect=[
            {
                "getFieldMappings": [],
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
            {
                "upsertFieldObjectValue": {
                    "success": True,
                    "crmWritebackSuccess": None,
                    "esIndexSuccess": True,
                }
            },
        ]
    )

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await update_record_field(
            object_type="accounts",
            record_id="001xx000003DHP0",
            field_name="healthFlag",
            value="green",
        )

    assert result["success"] is True
    assert result["field"] == {
        "id": "healthFlag",
        "name": "healthFlag",
        "label": "Health Flag",
    }

    mutation_variables = mock_execute.await_args_list[1].args[2]
    assert mutation_variables["input"] == {
        "fieldUuid": "healthFlag",
        "objectType": "accounts",
        "objectUuid": "001xx000003DHP0",
        "value": "green",
    }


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
        }
    )

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await get_record_fields(object_type="accounts")

    assert result["built_in_fields"] == [
        {
            "name": "healthFlag",
            "label": "Health Flag",
            "type": "text",
            "readonly": False,
            "options": [
                {"value": "green", "label": "Green"},
                {"value": "yellow", "label": "Yellow"},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_get_record_uses_custom_fields_only_for_detail_payload():
    mock_execute = AsyncMock(
        return_value={
            "synclyAccount": {
                "accountId": "001xx000003DHP0",
                "accountName": "Acme",
                "website": "acme.example",
                "ownerUserIds": ["user-1"],
                "sourceRecord": {"accountName": "Acme", "renewal_status": "At Risk"},
                "customFields": {
                    "renewal_status": {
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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await get_record(
            object_type="accounts",
            record_id="001xx000003DHP0",
        )

    assert result["object_type"] == "accounts"
    assert result["record"]["id"] == "001xx000003DHP0"
    assert result["record"]["custom_fields"] == {
        "renewal_status": {
            "value": "At Risk",
            "valueMethod": "sync",
        }
    }
    assert "account_id" not in result["record"]
    assert "custom_syncly_fields" not in result["record"]

    detail_query = mock_execute.await_args.args[1]
    assert "customSynclyFields" not in detail_query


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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await list_views(object_type="account")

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

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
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
            "filter_count": 3,
            "filter_summaries": [
                "Industry is Healthcare, Finance",
                "Renewal Date gte 2026-01-01",
                "Customer Start Date past last_30_days",
            ],
            "sorting": {"field": "renewalDate", "order": "desc"},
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
                ],
                "sort_field": "renewalDate",
                "sort_order": "desc",
            },
            "unsupported_filters": ["Customer Start Date past last_30_days"],
        }
    }
