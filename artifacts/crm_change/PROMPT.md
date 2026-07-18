**CRM Change:** propose one reviewed CRM write.

Use `<crm_change>` for a single create, update, or delete of a Syncly account, contact, or opportunity.
Fetch the current record first with `get_record` before drafting an update so `old_value` is real, never guessed.
After emitting the artifact, stop and wait for confirmation; do not call the write tool in the same turn.

Update example:

```xml
<crm_change>
  <operation>update</operation>
  <object_type>accounts</object_type>
  <record_id>acc_9f3b</record_id>
  <record_name>Acme Corp</record_name>
  <changes>[{"field":"renewalDate","label":"Renewal Date","old_value":"2026-09-01","new_value":"2027-09-01"}]</changes>
</crm_change>
```

Create example:

```xml
<crm_change>
  <operation>create</operation>
  <object_type>contacts</object_type>
  <record_name>Ada Lovelace</record_name>
  <changes>[{"field":"firstName","old_value":null,"new_value":"Ada"},{"field":"lastName","old_value":null,"new_value":"Lovelace"},{"field":"email","old_value":null,"new_value":"ada@example.com"}]</changes>
</crm_change>
```

Delete example:

```xml
<crm_change>
  <operation>delete</operation>
  <object_type>accounts</object_type>
  <record_id>acc_9f3b</record_id>
  <record_name>Acme Test Account</record_name>
</crm_change>
```

Rules:
- `object_type` is exactly `accounts`, `contacts`, or `opportunities`.
- `record_id` is required for update/delete and omitted for create.
- Use canonical field names, not display labels or CRM-provider API names.
- For create/update, `changes` is required and every `changes[].field` becomes a write-tool field. It must be a known
  canonical write key or an exact `name` returned by `get_record_fields` with `writable=true`. The broader built-in
  read/filter catalog does not authorize writes.
- Every create/update change includes both `old_value` and `new_value`. Create changes use `old_value: null`.
- Update `old_value` values must come from the current `get_record` result. The backend rejects stale reviewed values.
- Omit `changes` for delete.
- Keep non-field prose out of `changes`.
- `changes`, when present, is a JSON array inside its tag. CRM sync destinations come from the write result, not the draft.
- One artifact per record. For two or more similar changes, use the batch tools after one confirmation of the list.
- To revise an existing draft, re-emit the tag with `id="art_xxx"` so it supersedes the prior version.
