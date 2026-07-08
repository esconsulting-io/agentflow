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
  <target_crms>["salesforce"]</target_crms>
</crm_change>
```

Create example:

```xml
<crm_change>
  <operation>create</operation>
  <object_type>contacts</object_type>
  <record_name>Ada Lovelace</record_name>
  <changes>[{"field":"firstName","new_value":"Ada"},{"field":"lastName","new_value":"Lovelace"},{"field":"email","new_value":"ada@example.com"}]</changes>
  <target_crms>["salesforce"]</target_crms>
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
- Use canonical field names from the field registry, not display-only labels.
- For create/update, `changes` is required and every `changes[].field` becomes a write-tool field. It must be a known
  built-in or an exact `name` returned by `get_record_fields`.
- Omit `changes` for delete.
- Keep non-field prose out of `changes`.
- `changes` and `target_crms`, when present, are JSON arrays inside their tags. Omit `target_crms` when no connected CRM target is known.
- One artifact per record. For two or more similar changes, use the batch tools after one confirmation of the list.
- To revise an existing draft, re-emit the tag with `id="art_xxx"` so it supersedes the prior version.
