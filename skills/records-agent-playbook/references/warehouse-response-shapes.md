# Warehouse Response Shapes

Use this reference when a records question depends on understanding the warehouse response contract in more detail.

## 1) Search/List Record Shape

Search/list tools such as `list_records(object_type=...)` return compact records built from the warehouse/ES document.

Common shape:

```json
{
  "object_type": "accounts",
  "id": "f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5",
  "display_name": "Adams Group",
  "account_name": "Adams Group",
  "website": "www.adams.example.com",
  "external_ids": {
    "salesforce": "001O200000Q4yJOIAZ"
  },
  "custom_fields": {
    "industry": {
      "value": "Healthcare",
      "valueMethod": "sync",
      "searchable": "Healthcare"
    }
  },
  "metrics": {
    "meetingsLast30d": {
      "value": 39,
      "updatedAt": "2026-03-09T03:18:49.212Z"
    }
  },
  "updated_at": "2026-03-09T03:18:49.212Z"
}
```

Interpretation:
- `id` is the record ID to feed into detail or mutation tools.
- `display_name` is the best compact label for the record.
- top-level fields are built-in warehouse fields for that object.
- `custom_fields` is the generic field-value map.
- `metrics` is the typed analytics map.

## 2) `custom_fields` Semantics

Typical shape:

```json
{
  "meetingsLast30d": {
    "value": "39",
    "valueMethod": "sync",
    "searchable": "39"
  },
  "lastMeeting": {
    "value": "{\"id\":\"799a3ad0-5333-4807-821c-890eb15d679f\",\"name\":\"Daily Stand Up\",\"datetime\":\"2026-03-06T13:30:00.000Z\"}",
    "valueMethod": "sync",
    "searchable": "{\"id\":\"799a3ad0-5333-4807-821c-890eb15d679f\",\"name\":\"Daily Stand Up\",\"datetime\":\"2026-03-06T13:30:00.000Z\"}"
  }
}
```

Interpretation:
- `value` is the generic stored/display value.
- `valueMethod` usually shows the sync path and is rarely user-facing.
- `searchable` is optimized for text search/filtering.
- `custom_fields` may contain stringified JSON for activity-like values. Prefer `metrics` when a typed metric version is available.

## 3) `metrics` Semantics

### Numeric metric

```json
{
  "meetingsLast30d": {
    "value": 39,
    "updatedAt": "2026-03-09T03:18:49.212Z"
  }
}
```

### Activity-reference metric

```json
{
  "lastEmail": {
    "id": "0a40b54e-1800-4c5e-ac03-e0b8554f7416",
    "name": "Realistic Attachment Smoke smoke.mp4 1772736110592",
    "datetime": "2026-03-05T23:42:00.000Z",
    "threadId": "19cbf4e85ddf9142",
    "value": "0a40b54e-1800-4c5e-ac03-e0b8554f7416",
    "type": "activityReference",
    "updatedAt": "2026-03-09T03:18:49.212Z"
  }
}
```

Interpretation:
- use `metrics[field].value` for counts/rollups
- use `id`, `name`, `datetime`, and optional `threadId` for activity references
- use `record_metric_drilldown(...)` when the user asks for supporting meetings or email threads

## 4) Field Metadata Shape

`get_record_fields(...)` returns:

```json
{
  "object_type": "accounts",
  "built_in_fields": [
    {
      "name": "accountName",
      "label": "Account Name",
      "type": "text",
      "mysql_column_name": "accountName",
      "snowflake_column_name": "account_name"
    }
  ],
  "fields": [
    {
      "id": "17",
      "name": "industry",
      "label": "Industry",
      "type": "text",
      "field_storage": "EAV",
      "readonly": false,
      "system_locked": false,
      "metadata": {}
    }
  ],
  "metric_fields": [
    {
      "id": "42",
      "name": "meetingsLast30d",
      "label": "Meetings Last 30d",
      "type": "number",
      "readonly": true,
      "system_locked": true,
      "metadata": {}
    }
  ]
}
```

Interpretation:
- `built_in_fields`: canonical object columns
- `fields`: writable or readable non-metric mapped fields
- `metric_fields`: system metric fields; do not write to them
- `field_storage`: storage detail, useful for debugging but usually not user-facing

## 5) Detail Record Shape

Detail tools such as `get_record(object_type=..., record_id=...)` return:

```json
{
  "record": {
    "object_type": "accounts",
    "id": "f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5",
    "name": "Adams Group",
    "domain": "www.adams.example.com",
    "owner_user_ids": ["google-oauth2|105167488969946505758"],
    "source_record": {
      "accountId": "f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5",
      "accountName": "Adams Group",
      "website": "www.adams.example.com"
    },
    "custom_fields": {},
    "metrics": {},
    "external_ids": {
      "salesforce": "001O200000Q4yJOIAZ"
    }
  }
}
```

Interpretation:
- prefer top-level fields first
- prefer `custom_fields` for custom values
- prefer `metrics` for analytical values
- treat `source_record` as supporting context, not the primary place to interpret warehouse metrics
