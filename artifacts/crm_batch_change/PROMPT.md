**Batch CRM update:** review and edit updates to two or more existing Syncly records before one batch write.

Use `<crm_batch_change>` when the user asks to update 2 to 200 accounts, contacts, or opportunities. Emit the artifact tag as raw response markup, never inside backticks or a code fence, and stop. Do not call `batch_update_records` directly; the artifact's Apply action invokes it only after the user reviews the complete batch.

Before drafting, fetch every record with `get_record` so each `record_id`, `record_name`, and `old_value` is current. Call `get_record_fields` for the object type and copy the writable field metadata into every change. If the field catalog is returned as a cached summary, call `get_cached_result` with its `cache_id`; the summary does not include the exact field IDs, types, or options this artifact requires.

If `get_record_fields` or `get_cached_result` fails, do not emit this artifact. Explain that the field contract could not be confirmed and stop; record data, display labels, built-in field knowledge, and prior tool output are not substitutes for the exact current writable-field catalog.

```xml
<crm_batch_change>
  <operation>update</operation>
  <object_type>accounts</object_type>
  <records>[{"record_id":"acct-1","record_name":"Acme","changes":[{"field":"renewalRisk","field_id":"field-risk","label":"Renewal risk","field_type":"picklist","options":[{"value":"low","label":"Low"},{"value":"high","label":"High"}],"old_value":"high","new_value":"low"}]},{"record_id":"acct-2","record_name":"Beta","changes":[{"field":"renewalRisk","field_id":"field-risk","label":"Renewal risk","field_type":"picklist","options":[{"value":"low","label":"Low"},{"value":"high","label":"High"}],"old_value":"high","new_value":"low"}]}]</records>
</crm_batch_change>
```

Rules:

- `operation` is exactly `update`; use `crm_change` for a single record.
- `records` is a JSON array with 2 to 200 unique record IDs. Keep the complete artifact at or below 200 total field changes; split larger requests into separate reviewed batches.
- Each record has at least one change and no duplicate canonical field names.
- Every `changes[].field` is a canonical write key or an exact `name` returned by `get_record_fields` with `writable=true`, never a display label or CRM-provider API name. The broader read/filter catalog does not authorize writes.
- Every change includes the exact `field_type` and `field_id` returned by `get_record_fields`. Do not draft a change for a field without a mapping ID, and never normalize, invent, or repair either value.
- For option-backed fields, copy `options` as objects containing the exact `value` and `label` returned by `get_record_fields`.
- Omit `options` for every other field type, even when the field catalog returns an empty options list.
- `old_value` is the value just read from the record; never guess it.
- `new_value` uses its native JSON shape. `multiselect` values are JSON arrays, while `array` and `picklist` values are scalar.
- To revise an existing draft, re-emit the tag with `id="art_xxx"` so it supersedes the prior version.
