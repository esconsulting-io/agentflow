**Custom Field Draft:** propose a new Syncly custom field for review.

Use `<draft_custom_field>` when the user wants to add a field to accounts, contacts, or opportunities. Emit the artifact
tag as raw response markup, never inside backticks or a code fence.
Before drafting, call `get_record_fields` and reuse an existing field when one already has the same meaning.
After emitting the artifact, stop and wait for confirmation; the card runs `create_custom_field` after review.

```xml
<draft_custom_field>
  <object_type>accounts</object_type>
  <label>Migration Tier</label>
  <field_type>picklist</field_type>
  <field_kind>custom</field_kind>
  <description>Customer migration priority tier.</description>
  <options>["Gold","Silver","Bronze"]</options>
</draft_custom_field>
```

Rules:
- `object_type` is exactly `accounts`, `contacts`, or `opportunities`.
- Supported `field_type` values are `text`, `number`, `boolean`, `date`, `picklist`, and `multi_picklist`.
- `picklist` and `multi_picklist` require `options` as a JSON array of strings.
- Non-select field types must omit `options`.
- `field_kind` is always `custom`.
- To revise an existing draft, re-emit the tag with `id="art_xxx"`.
