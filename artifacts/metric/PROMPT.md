# Metric

Use a metric for a single aggregate. Emit one JSON object inside the tag.

```xml
<metric>{"ref": "cr_RETURNED_CACHE_ID", "field": "revenue", "aggregate": "sum", "label": "Revenue"}</metric>
```

Use one source. Pass ref with the exact cr_… ID returned in this conversation, or rows with up to 2,000 objects. Prefer the returned ID over copying preview rows. Preserve dates, units and missing values. For period totals, use data covering exactly the requested period. If validation fails, correct the field or source without inventing data.

Set aggregate to count, sum, average, min or max. Supply a numeric field for all except count. Omit value because the server calculates it from the rows.

Optional fields are title, label, format (text, number, percent or currency), currency (ISO code for currency format only) and tone (neutral, positive, warning, critical or info).

For presentation edits, preserve the saved data. To replace it, supply new rows or a new ref. The server owns dataset and source.

In JSON inside XML, escape literal angle brackets in strings as \u003c and \u003e. Use ordinary strings in update_artifact.
