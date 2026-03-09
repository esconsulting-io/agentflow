from unittest.mock import AsyncMock, patch

import pytest

from tools.records.records_tools import (
    list_accounts,
    record_metric_drilldown,
    update_record_field,
)


@pytest.mark.asyncio
async def test_list_accounts_passes_rep_ids_and_translated_filters():
    mock_execute = AsyncMock(
        return_value={
            "searchSynclyAccounts": {
                "data": [],
                "pagination": {"offset": 0, "limit": 25, "total": 0},
            }
        }
    )

    with patch("tools.records.records_tools.execute_graphql", mock_execute):
        result = await list_accounts(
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

    assert result["accounts"] == []
    assert result["count"] == 0

    variables = mock_execute.await_args.args[2]
    assert variables["input"]["query"] == "Acme"
    assert variables["input"]["repIds"] == ["self"]
    assert variables["input"]["filters"] == [
        {"range": {"renewalDate": {"gte": "2026-01-01"}}},
        {"term": {"customFields.health_score.value": "green"}},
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
                "metricFieldConfig": {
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
                }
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

    drilldown_variables = mock_execute.await_args_list[2].args[2]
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
