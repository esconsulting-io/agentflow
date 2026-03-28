"""
CRM tools — search, detail, field metadata, and CRUD via GraphQL.

All operations route through the core API. Replaces direct Salesforce
access in tools/salesforce/core.py.
"""

from typing import Any, Literal

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger
from tools.graphql.queries.accounts import SEARCH_SYNCLY_ACCOUNTS, SYNCLY_ACCOUNT
from tools.graphql.queries.contacts import SEARCH_SYNCLY_CONTACTS, SYNCLY_CONTACT
from tools.graphql.queries.fields import FIELD_BY_NAME, GET_FIELD_MAPPINGS, UPSERT_FIELD_OBJECT_VALUE
from tools.graphql.queries.opportunities import SEARCH_SYNCLY_OPPORTUNITIES, SYNCLY_OPPORTUNITY
from tools.graphql.queries.entities import ENTITY_UPLOADS
from tools.graphql.queries.records import CREATE_INTEGRATION_RECORD, DELETE_INTEGRATION_RECORD
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

CrmObjectType = Literal["accounts", "contacts", "opportunities"]

_SEARCH_QUERIES: dict[str, tuple[str, str, str]] = {
    "accounts": ("SearchSynclyAccounts", SEARCH_SYNCLY_ACCOUNTS, "searchSynclyAccounts"),
    "contacts": ("SearchSynclyContacts", SEARCH_SYNCLY_CONTACTS, "searchSynclyContacts"),
    "opportunities": ("SearchSynclyOpportunities", SEARCH_SYNCLY_OPPORTUNITIES, "searchSynclyOpportunities"),
}

_DETAIL_QUERIES: dict[str, tuple[str, str, str, str]] = {
    "accounts": ("SynclyAccount", SYNCLY_ACCOUNT, "accountId", "synclyAccount"),
    "contacts": ("SynclyContact", SYNCLY_CONTACT, "contactId", "synclyContact"),
    "opportunities": ("SynclyOpportunity", SYNCLY_OPPORTUNITY, "opportunityId", "synclyOpportunity"),
}


def _strip_nulls(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_nulls(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_nulls(item) for item in obj]
    return obj


@tool(
    agent=MASTER_AGENT_NAME,
    name="crm_search_records",
    label="CRM Search Records",
    description="Search accounts, contacts, or opportunities with optional filters and pagination.",
    tags=["crm", "search", "records"],
    group="CRM",
    icon="magnifying-glass",
    icon_type="heroicon",
)
async def search_records(
    object_type: CrmObjectType,
    search: str | None = None,
    filters: dict[str, Any] | None = None,
    sorting: dict[str, Any] | None = None,
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Search CRM records (accounts, contacts, opportunities) with optional text search,
    ES filters, sorting, and pagination.

    Args:
        object_type: One of 'accounts', 'contacts', 'opportunities'
        search: Free-text search string
        filters: Elasticsearch filter JSON (e.g. {"terms": {"accountId.keyword": ["id1"]}})
        sorting: Sorting specification
        offset: Pagination offset
        limit: Max results (capped at 100)
    """
    entry = _SEARCH_QUERIES.get(object_type)
    if not entry:
        raise ValueError(f"Unsupported object_type: {object_type}")

    op_name, query, result_key = entry
    variables: dict[str, Any] = {"offset": offset, "limit": min(limit, 100)}
    if search:
        variables["query"] = search
    if filters:
        variables["filters"] = filters
    if sorting:
        variables["sorting"] = sorting

    data = await execute_graphql(op_name, query, variables=variables, tool_name="crm_search_records")
    payload = (data or {}).get(result_key, {})
    records = payload.get("data", [])
    pagination = payload.get("pagination", {})

    return {
        "records": [_strip_nulls(r) for r in records] if records else [],
        "total": pagination.get("total", 0),
        "offset": pagination.get("offset", offset),
        "limit": pagination.get("limit", limit),
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="crm_get_record",
    label="CRM Get Record",
    description="Get full detail for a single account, contact, or opportunity by ID.",
    tags=["crm", "record", "detail"],
    group="CRM",
    icon="document-text",
    icon_type="heroicon",
)
async def get_record(
    object_type: CrmObjectType,
    record_id: str,
) -> dict[str, Any]:
    """
    Get full record detail including sourceRecord, customFields, metrics, externalIds.

    Args:
        object_type: One of 'accounts', 'contacts', 'opportunities'
        record_id: The record ID (Syncly UUID, CRM ID, or sourceRecordId)
    """
    entry = _DETAIL_QUERIES.get(object_type)
    if not entry:
        raise ValueError(f"Unsupported object_type: {object_type}")

    op_name, query, var_name, result_key = entry

    data = await execute_graphql(op_name, query, variables={var_name: record_id}, tool_name="crm_get_record")
    record = (data or {}).get(result_key)
    if not record:
        return {"error": f"Record not found: {object_type}/{record_id}"}

    return _strip_nulls(record)


@tool(
    agent=MASTER_AGENT_NAME,
    name="get_object_fields",
    label="Get Object Fields",
    description="Get field definitions for a CRM object type (accounts, contacts, opportunities, meetings).",
    tags=["crm", "fields", "schema"],
    group="CRM",
    icon="list-bullet",
    icon_type="heroicon",
)
async def get_object_fields(
    object_type: str,
    filter_text: str | None = None,
) -> dict[str, Any]:
    """
    Get field definitions including metadata, picklist options.

    Args:
        object_type: Target table name (e.g. 'accounts', 'contacts', 'opportunities', 'meetings')
        filter_text: Optional substring to filter field names/labels
    """
    data = await execute_graphql(
        "GetFieldMappings", GET_FIELD_MAPPINGS,
        variables={"targetTableName": object_type},
        tool_name="get_object_fields",
    )
    fields = (data or {}).get("getFieldMappings", [])

    if filter_text:
        lower_filter = filter_text.lower()
        fields = [
            f for f in fields
            if lower_filter in (f.get("name", "").lower()) or lower_filter in (f.get("label", "").lower())
        ]

    return {"fields": fields, "count": len(fields)}


@tool(
    agent=MASTER_AGENT_NAME,
    name="describe_picklist",
    label="Describe Picklist",
    description="Get picklist/dropdown values for a specific field.",
    tags=["crm", "fields", "picklist"],
    group="CRM",
    icon="list-bullet",
    icon_type="heroicon",
)
async def describe_picklist(
    field_name: str,
    object_type: str,
) -> dict[str, Any]:
    """
    Get active picklist values for a field.

    Args:
        field_name: The field name
        object_type: The object type (e.g. 'accounts', 'contacts', 'opportunities')
    """
    data = await execute_graphql(
        "FieldByName", FIELD_BY_NAME,
        variables={"name": field_name, "objectType": object_type},
        tool_name="describe_picklist",
    )
    field = (data or {}).get("fieldByName")
    if not field:
        return {"error": f"Field '{field_name}' not found on {object_type}"}

    metadata = field.get("metadata") or {}
    options = metadata.get("fieldOptions") or field.get("fieldOptions") or []
    return {
        "field": field.get("name"),
        "label": field.get("label"),
        "type": field.get("type"),
        "values": [{"label": o.get("label") or o.get("name"), "value": o.get("name") or o.get("id")} for o in options],
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="crm_update_record_field",
    label="Update Record Field",
    description=(
        "Update a field value on a CRM record. Writes to Syncly, reindexes search, "
        "and pushes changes back to the source CRM when the field is mapped."
    ),
    tags=["crm", "update", "write"],
    group="CRM",
    icon="pencil-square",
    icon_type="heroicon",
    require_approval=True,
    show_in_panel=True,
)
async def update_record_field(
    object_type: str,
    record_id: str,
    field_name: str,
    value: str,
) -> dict[str, Any]:
    """
    Update a single field on a record (account, contact, opportunity, meeting).

    Args:
        object_type: The object type (e.g. 'accounts', 'contacts', 'opportunities', 'meetings')
        record_id: The record ID (Syncly UUID, sourceRecordId, or CRM ID — API normalizes)
        field_name: Field name or integer PK (API normalizes)
        value: New value as a string
    """
    data = await execute_graphql(
        "UpsertFieldObjectValue", UPSERT_FIELD_OBJECT_VALUE,
        variables={
            "fieldUuid": field_name,
            "objectType": object_type,
            "objectUuid": record_id,
            "value": value,
        },
        tool_name="crm_update_record_field",
    )
    result = (data or {}).get("upsertFieldObjectValue", {})
    return {
        "success": result.get("success", False),
        "crm_writeback": result.get("crmWritebackSuccess"),
        "es_reindex": result.get("esIndexSuccess"),
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="crm_create_record",
    label="CRM Create Record",
    description="Create a new record in the CRM (account, contact, or opportunity).",
    tags=["crm", "create", "write"],
    group="CRM",
    icon="plus-circle",
    icon_type="heroicon",
    require_approval=True,
)
async def create_record(
    object_type: CrmObjectType,
    fields: dict[str, Any],
) -> dict[str, Any]:
    """
    Create a new CRM record.

    Args:
        object_type: One of 'accounts', 'contacts', 'opportunities'
        fields: Field name-value pairs for the new record
    """
    data = await execute_graphql(
        "CreateIntegrationRecord", CREATE_INTEGRATION_RECORD,
        variables={"objectType": object_type, "fields": fields},
        tool_name="crm_create_record",
    )
    result = (data or {}).get("createIntegrationRecord", {})
    if not result.get("success"):
        return {"error": result.get("error", "Record creation failed")}
    return {
        "success": True,
        "record_id": result.get("recordId"),
        "crm_writeback": result.get("crmWritebackSuccess"),
        "es_reindex": result.get("esIndexSuccess"),
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="crm_delete_record",
    label="CRM Delete Record",
    description="Delete a CRM record by ID.",
    tags=["crm", "delete", "write"],
    group="CRM",
    icon="trash",
    icon_type="heroicon",
    require_approval=True,
)
async def delete_record(
    object_type: CrmObjectType,
    record_id: str,
) -> dict[str, Any]:
    """
    Delete a CRM record.

    Args:
        object_type: One of 'accounts', 'contacts', 'opportunities'
        record_id: The CRM record ID to delete
    """
    data = await execute_graphql(
        "DeleteIntegrationRecord", DELETE_INTEGRATION_RECORD,
        variables={"objectType": object_type, "recordId": record_id},
        tool_name="crm_delete_record",
    )
    result = (data or {}).get("deleteIntegrationRecord", {})
    if not result.get("success"):
        return {"error": result.get("error", "Record deletion failed")}
    return {
        "success": True,
        "record_id": result.get("recordId"),
        "crm_writeback": result.get("crmWritebackSuccess"),
        "es_reindex": result.get("esIndexSuccess"),
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="search_custom_objects",
    label="Search Custom Objects",
    description=(
        "Search custom entity data such as Intercom conversations, Hotglue objects, "
        "or any zero-copy entity uploads. Requires the entity schema UUID."
    ),
    tags=["crm", "entities", "custom", "zero-copy"],
    group="CRM",
    icon="table-cells",
    icon_type="heroicon",
)
async def search_custom_objects(
    entity_uuid: str,
    account_uuid: str | None = None,
    parent_id: str | None = None,
    filters: dict[str, Any] | None = None,
    sorting: dict[str, Any] | None = None,
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Query custom/zero-copy entity data (Intercom conversations, Hotglue objects, etc.).

    Args:
        entity_uuid: The entity schema UUID (identifies which custom object type to query)
        account_uuid: Optional account UUID to scope results to a specific account
        parent_id: Optional parent record ID for child entity lookups
        filters: Optional filter JSON
        sorting: Optional sorting specification
        offset: Pagination offset
        limit: Max results (capped at 100)
    """
    variables: dict[str, Any] = {
        "entityUuid": entity_uuid,
        "offset": offset,
        "limit": min(limit, 100),
    }
    if account_uuid:
        variables["accountUuid"] = account_uuid
    if parent_id:
        variables["parentId"] = parent_id
    if filters:
        variables["filters"] = filters
    if sorting:
        variables["sorting"] = sorting

    data = await execute_graphql(
        "EntityUploads", ENTITY_UPLOADS,
        variables=variables, tool_name="search_custom_objects",
    )
    payload = (data or {}).get("entityUploads", {})
    records = payload.get("data", [])
    pagination = payload.get("pagination", {})

    return {
        "records": records or [],
        "total": pagination.get("total", 0),
        "offset": pagination.get("offset", offset),
        "limit": pagination.get("limit", limit),
        "status": payload.get("status"),
    }
