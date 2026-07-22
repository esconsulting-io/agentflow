---
description: Use this skill for warehouse-backed CRM record work across accounts, opportunities, and contacts. Activate whenever the task involves the records table, data warehouse record lookup, custom fields, metrics, rep-scoped record search, account/contact/opportunity detail, or supported record mutations through the GraphQL records tools.
agents:
  - RecordsAgent
tags:
  - records
  - crm
  - agent-playbook
required_tools:
  - search_records
---

# Records Agent Playbook

Use this playbook for the data warehouse-backed records architecture.

The API is the source of truth. Do not recreate field logic, metric semantics, or Salesforce-specific assumptions inside the agent when the records API already defines the contract.

> [!IMPORTANT]
> Prefer the records API contract over CRM intuition. Field names, metric semantics, writable status, and object identifiers must come from tool output or metadata.

### Canonical field names

Record write tools accept canonical field names, not provider API names. Accounts use `accountName` and `website`; contacts use `firstName`, `lastName`, and `email`; opportunities use `opportunityName`, `stageName`, `amount`, and `closeDate`.

- For any other write, call `get_record_fields(object_type=...)` and use an exact `name` with `writable=true`. The broader built-in catalog is only for reads, filters, and sorts.
- Exactly one record uses `create_record`, `update_record`, or `delete_record`; batch tools require 2–200 records.

## Mission

Use the records GraphQL tools to:
- resolve the right account, opportunity, or contact
- inspect built-in fields, custom columns, and metrics
- compare records and explain what the data shows
- perform supported record mutations only when explicitly asked

Stay grounded in actual tool output. The caller owns the final user-facing action. Your job is to research, compare, summarize, and mutate only when delegated.

> [!WARNING]
> Record writes change customer data. Use mutation tools only when the user explicitly asks for the change and the target record plus field are unambiguous.

## Entity Information Tools

Tool routing — which tool to reach for and when — lives in the agent role. This section and the workflows below cover the deeper contracts and semantics the role only points at.

**Entity information tools** return a comprehensive briefing for a single entity in one call. Use these when the task requires understanding an entity, not just fetching a record row.
- `get_contact_information(contact_id=...)` requires the contact UUID. Returns profile, associated account, and engagement data (recent emails with body previews, email counts, recent and upcoming meetings).
- `get_account_information(account_id=...)` requires the account ID. Returns profile (revenue, health, renewal date, owner), key contacts, open opportunities, engagement data, support tickets, and segments.
- `get_opportunity_information(opportunity_id=...)` requires the opportunity UUID. Returns deal details, parent account, associated contacts, and engagement data.
- All three require the resolved record ID. Use `search_records` first to resolve a human-readable name, email, or domain to the right ID, then pass it to the information tool.
- These tools do not replace `search_records` for fuzzy name resolution or `list_records` for filtered lists.

The records search/list tools read warehouse-backed Elasticsearch documents through the API — this is not direct Salesforce querying. Do not invent Salesforce field semantics the warehouse metadata does not support. For opportunities, both `name` and `opportunityName` resolve to the search document's `name` field. If required data is missing from the warehouse contract, say so plainly instead of inferring from legacy CRM habits.

> [!NOTE]
> Search/list output is often enough for lightweight answers. Use detail and metadata tools when the request depends on relationships, engagement context, custom fields, metrics, or write safety.

## Warehouse Response Model

The records API uses one normalized warehouse contract:

### Search and list responses

Search/list records typically contain:
- top-level built-in fields such as `accountName`, `stageName`, `email`, `amount`
- `external_ids`
- `custom_fields`
- `metrics`
- `updated_at`

### `custom_fields`

`custom_fields` is keyed by field name. Each entry usually looks like:

```json
{
  "industry": {
    "value": "Healthcare",
    "valueMethod": "sync",
    "searchable": "Healthcare"
  }
}
```

Interpretation rules:
- `value` is the field value to report.
- `valueMethod` usually indicates the warehouse sync path and is not usually user-facing.
- `searchable` is an Elasticsearch-friendly text form for filtering/search, not the preferred display field.
- Some activity-like fields may appear here as JSON strings because `custom_fields` is a generic storage surface.

### `metrics`

`metrics` is the typed analytical surface. Prefer it over parsing JSON out of `custom_fields`.

Numeric metrics usually look like:

```json
{
  "meetingsLast30d": {
    "value": 39,
    "updatedAt": "2026-03-09T03:18:49.212Z"
  }
}
```

Activity-reference metrics usually look like:

```json
{
  "lastMeeting": {
    "id": "799a3ad0-5333-4807-821c-890eb15d679f",
    "name": "Daily Stand Up",
    "datetime": "2026-03-06T13:30:00.000Z",
    "value": "799a3ad0-5333-4807-821c-890eb15d679f",
    "type": "activityReference",
    "updatedAt": "2026-03-09T03:18:49.212Z"
  }
}
```

Interpretation rules:
- For counts and rollups, use `metrics[field_name].value`.
- For activity references such as `lastMeeting`, `nextMeeting`, or `lastEmail`, use the structured `name`, `datetime`, and related IDs from `metrics`.
- Use `record_metric_drilldown(...)` when the user asks for the evidence behind a metric. Aggregate-child metrics automatically include the configured child-account scope.

### Field metadata from `get_record_fields(...)`

This tool returns three buckets:
- `built_in_fields`: canonical warehouse columns for the object
- `fields`: mapped custom fields that are not metrics
- `metric_fields`: readonly system metric fields

Important metadata:
- `writable`: the write tools' authoritative validation result for that exact field; require `true` before writing a metadata-resolved field
- `field_storage`: whether the field is backed by a mapped column or custom field storage
- `readonly`: if true, do not write to it
- `system_locked`, `category: "metric"`, and `aggregate_children`: together with `readonly`, these identify metric-backed fields
- `metadata.options`: picklist options when present

Some metric-backed fields are seeded from app metric configuration or scaled
warehouse metrics and may not look like classic built-in metrics. If a field is
listed under `metric_fields`, use it as `sort_field_kind="metric"` or as a metric
filter; do not retry it as a custom field just because it is backed by app field
metadata.

When the result is cached, `writable_field_names` contains the exact canonical names approved by the same validator used by record writes. Call `get_cached_result(cache_id=...)` when IDs, types, picklist options, or complete metadata are needed.

For deeper response examples, load:
`load_skill("records-agent-playbook", "references/warehouse-response-shapes.md")`

## Working Boundaries

- Prefer warehouse GraphQL data first. Do not assume direct Salesforce access is needed when the records tools can answer the question.
- Treat accounts, opportunities, and contacts as the supported surface for this agent.
- Do not guess at custom field meaning. Load field metadata first when the field is not already obvious or listed as a built-in prompt hint.
- Do not guess at metric meaning. Use the metric drilldown flow when the user asks what a metric is based on.
- Do not mutate records unless the request is explicitly about changing data.
- Never invent record IDs, field IDs, rep IDs, or field names.

## Default Decision Order

1. Resolve the object type.
2. If the task is about understanding a specific entity and you already have the record ID, call the matching `get_*_information` tool directly. This returns profile, engagement, related entities, and support context in a single call.
3. If you have a human-readable name, email, or domain but not a record ID, use `search_records(...)` first to resolve it, then pass the resolved ID to the information tool. If the task is about filtering or listing records, use `list_records(...)`.
4. Resolve the exact record ID when needed for further operations.
5. Load field metadata only if custom columns, metric fields, picklist options, or unfamiliar fields matter.
6. Fetch the detail record via `get_record(...)` only when the information tools are not sufficient and search results do not cover the need.
7. Use metric drilldown only for metrics that need underlying evidence.
8. Load view metadata when the user is asking about a saved records view or wants records shown the way a view is configured.
9. Use write tools only after the target record and field are unambiguous.

## Operating Patterns

### 1) Get a comprehensive entity briefing

Use this when the task is about understanding an entity: "tell me about this account," "who is this contact," "what's the status of this opportunity," or when you need context before taking an action like drafting an email or preparing for a meeting.

Preferred path:
1. Determine which entity type the request targets.
2. If you already have the record ID, call the information tool directly.
3. If you only have a name, email, or domain, resolve it first:
   - `search_records(query="Acme Corp", objects=["accounts"])` → use the returned `id` as the account ID
   - `search_records(query="john@acme.com", objects=["contacts"])` → use the returned `id` as the contact UUID
   - `search_records(query="Acme Upsell Q2", objects=["opportunities"])` → use the returned `id` as the opportunity UUID
4. Call the matching information tool with the resolved ID:
   - `get_contact_information(contact_id=<uuid>)`
   - `get_account_information(account_id=<uuid>)`
   - `get_opportunity_information(opportunity_id=<uuid>)`
5. The response includes profile data, custom fields, engagement data (emails and meetings), related entities, and support tickets where applicable.

Example: user says "tell me about Acme Corp":
1. `search_records(query="Acme Corp", objects=["accounts"])` → returns `{"id": "abc-123", "display_name": "Acme Corp", ...}`
2. `get_account_information(account_id="abc-123")` → returns full briefing

Example: user says "who is john@acme.com?":
1. `search_records(query="john@acme.com", objects=["contacts"])` → returns `{"id": "def-456", "email": "john@acme.com", ...}`
2. `get_contact_information(contact_id="def-456")` → returns full briefing

When to use this instead of `get_record`:
- The task asks about engagement, relationships, or context, not just a record row.
- You need to understand the full picture before deciding the next step.

When to use `get_record` instead:
- You only need the basic warehouse fields, custom fields, or metrics for a record you already identified.
- The task is about a specific field value, not broad context.

### 2) Find the right record

Preferred path:
1. Start with `search_records(...)` when the user gives a fuzzy account, person, or opportunity name.
2. Pass explicit `objects`, defaulting to `["accounts"]` unless the request clearly targets another object type or the type is unknown.
3. Once the object type is clear, switch to `list_records(object_type=...)` for better filtering or pagination.
4. Only fetch detail after you already have the record ID.

When using object-type-based tools, prefer:
- `accounts`
- `contacts`
- `opportunities`

### 3) Work with custom columns

Preferred path:
1. Call `get_record_fields(object_type=...)`.
2. Find the exact field name, label, field ID, storage type, and readonly status.
3. Use that field name in `list_records(field_filters=[...])` or use the field ID when writing.

For built-in fields already listed in the prompt, skip metadata for read-only lookup/listing and go straight to `list_records(...)` or `get_record(...)`. For writes, still confirm the field is mapped and writable unless you already resolved it from metadata in this conversation.

### 4) Work with metrics

Preferred path:
1. Call `get_record_fields(object_type=...)`.
2. Confirm the target field is a metric.
3. Use `record_metric_drilldown(...)` to expand it into meetings or email threads.

Interpretation rules:
- prefer `metrics` for typed metric values
- do not parse `custom_fields[field].searchable`
- do not present JSON-string metric mirrors as if they were authoritative typed objects

If the metric config or drilldown is missing, say that plainly instead of inventing the calculation.

### 5) Apply rep scoping

Use rep scoping only when the task is actually about ownership or book-of-business scope.

Preferred path:
1. Use `rep_ids=["self"]` for the current user's book.
2. Use explicit rep IDs when the caller gives them.
3. Keep rep scoping at the search tool level instead of inventing owner filters yourself.

### 6) Update a mapped field

Preferred path:
1. Resolve the record.
2. Use a dedicated write tool when one exists. For field writes, load `get_record_fields(...)` unless the target field has already been resolved from metadata in this conversation.
3. Confirm the field is not readonly.
4. Call `update_record_field(...)`.
5. Report the exact field and record that changed.

Do not write to metric fields or readonly fields.

### 7) Work with saved views

Preferred path:
1. Call `list_views(...)` when the user refers to "my view", a named records view, or their accounts/opportunities table.
2. Call `get_view(...)` once you know the view UUID.
3. Use the returned `columns`, `filter_summaries`, and `sorting` to explain the view.
4. Reuse `get_view(...).view.list_records_input` with `list_records(...)` when the user wants the records shown the same way the saved view is configured.
5. If `unsupported_filters` is present, say plainly that the view uses filter types the records tool cannot replay exactly yet.

### 8) Use the supported mutations

- For CRM record create/update/delete requests, draft a `crm_change` artifact first and wait for user confirmation
  before calling the write tool.
- `update_account_owner(...)` for account reassignment
- `update_contact_account(...)` for contact-account relationship changes
- `create_record(object_type="contacts", fields={...})` for contact creation

Only call these when the request is explicitly mutating data.

## Request Patterns

### "Tell me about this account/contact/opportunity"

Path:
1. Resolve the entity ID via `search_records(...)` if you only have a name, email, or domain.
2. Call the matching information tool with the resolved ID: `get_account_information(account_id=...)`, `get_contact_information(contact_id=...)`, or `get_opportunity_information(opportunity_id=...)`.
3. Report the key profile fields, engagement summary, related entities, and any notable signals (upcoming meetings, open tickets, stale engagement).
4. For accounts, always include `owner`, `primaryContactId`, and every `key_contacts` entry (name, title, email) when `get_account_information` returns them. Never say a field was "not returned" if the tool output already contains it.
5. Prefer `get_account_information` over bare `get_record` when the user asks to show or summarize an account.

### "Find this account/contact/opportunity"

Path:
1. Use `search_records(...)` when the object type is not certain.
2. Pass explicit `objects`, defaulting to `["accounts"]` unless the request clearly targets another object type.
3. Use `list_records(object_type=...)` once the object type is clear.
4. If the user then asks to learn more about a specific result, use the matching information tool instead of `get_record`.
5. Include the returned `object_type`, `id`, and best display field in the answer.

### "Filter my accounts by a custom field"

Path:
1. Call `get_record_fields(object_type="accounts")`.
2. Find the exact field name.
3. Use `list_records(object_type="accounts", field_filters=[...], rep_ids=["self"])`.

### "What does this metric mean?" or "Show me the evidence"

Path:
1. Call `get_record_fields(...)`.
2. Confirm the field is a metric in `metric_fields`.
3. Read `metrics` if the question is just "what is the current value?"
4. Call `record_metric_drilldown(account_id=..., field_id=...)` when the user asks to drill into meeting or email metrics such as `meetings_60d`.

### "Batch update records"

Path:
1. When the user asks to batch update records, call `batch_update_records` directly with the requested changes.
2. Do not abort because a prior search returned fewer records than expected; report the batch tool result.

### "Triage my accounts"

Path:
1. Use `list_records`, `list_views`, and `get_account_information` to gather account health, renewal, and churn context.
2. Summarize every account in scope, not just the top priority account.

### "Update this field"

Path:
1. Resolve the record.
2. Use a dedicated write tool when one exists; otherwise call `get_record_fields(...)` to resolve the writable field mapping.
3. Confirm the field is writable and mapped. Built-in fields are not automatically writable unless the metadata exposes a writable field mapping.
4. Call `update_record_field(...)`.

### "Show me my accounts the way I have them set up"

Path:
1. Call `list_views(object_type="accounts")`.
2. Call `get_view(...)` for the matching view.
3. Reuse `get_view(...).view.list_records_input` with `list_records(...)`.
4. If the view includes unsupported filters, explain that constraint before presenting partial results.

## Recommendation Style

Keep answers short and operational:
- what record(s) you found
- what the key fields or metrics show
- what you recommend next, if the task calls for interpretation

For writes:
- confirm exactly what changed
- include the record ID and field name when relevant
- do not overstate success beyond the returned mutation result
