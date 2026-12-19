# Table

For exact values, put one JSON object inside the tag.

```xml
<table>{"rows":[{"month":"Jan","units":12},{"month":"Feb","units":18}],"row_key":"month","columns":[{"key":"month","label":"Month"},{"key":"units","label":"Units"}]}</table>
```

- Inline: up to 2,000 rows. Give 1–20 columns with source `key` and display `label`. Use a unique nonempty string field for `row_key` (default `id`).
- Cached: use the conversation's exact `ref` (cr_…) instead of rows. The full dataset paginates. Columns and row_key are optional.
- Optional: `title`, `caption`, `sortable` and `searchable` (both default true). Use a record artifact for editable CRM rows.
- Column `format` defaults to text. For number, percent or currency, use numbers or null. Currency alone requires a column code, e.g. `"format":"currency","currency":"USD"`.

Keep dates, units and missing values intact. Edit presentation without resending data. Replace data with rows or ref, never server-owned dataset or source.
Escape < and > in XML JSON strings as \u003c and \u003e. Use ordinary strings for update_artifact.
