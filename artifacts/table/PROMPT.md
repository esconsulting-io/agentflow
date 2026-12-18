# Table

Use a table for exact values and comparisons. Emit one JSON object inside the tag.

```xml
<table>{"rows": [{"name": "A", "count": 3}], "row_key": "name", "columns": [{"key": "name", "label": "Name"}, {"key": "count", "label": "Count"}]}</table>
```

Use one source. Pass ref with the exact cr_… ID returned in this conversation, or rows with up to 2,000 objects. Prefer the returned ID over copying preview rows. Preserve dates, units and missing values. For period totals, use data covering exactly the requested period. If validation fails, correct the field or source without inventing data.

For inline rows, supply 1–20 columns. Each column needs a source key and a label. Set row_key to a field with unique, nonempty string values (default id). For a cached dataset, columns and row_key are optional. The table paginates the complete dataset.

Optional fields are title, caption, sortable and searchable. Both switches default to true. Each column can set format to text (default), number, percent or currency. Use numbers or null for numeric cells. Supply an ISO currency code only for currency columns. Use a separately assigned record artifact for editable CRM rows.

For presentation edits, preserve the saved data. To replace it, supply new rows or a new ref. The server owns dataset and source.

In JSON inside XML, escape literal angle brackets in strings as \u003c and \u003e. Use ordinary strings in update_artifact.
